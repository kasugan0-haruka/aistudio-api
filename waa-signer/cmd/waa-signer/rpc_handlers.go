package main

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/url"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/Mag1cFall/AIStudio2API/internal/aistudio"
	"github.com/Mag1cFall/AIStudio2API/internal/camoufoxnative"
)

type MintRequest struct {
	Cookies       string          `json:"cookies"`
	AuthUser      any             `json:"authUser"`
	G1Tier        string          `json:"g1Tier"`
	Model         string          `json:"model"`
	Prompt        string          `json:"prompt"`
	PagePrompt    *string         `json:"pagePrompt"`
	Digest        string          `json:"digest"`
	WireContents  json.RawMessage `json:"wireContents"`
	Proxy         string          `json:"proxy"`
	ForceRecreate bool            `json:"forceRecreate,omitempty"`
}

type SendRequest struct {
	Cookies        string            `json:"cookies"`
	AuthUser       any               `json:"authUser"`
	G1Tier         string            `json:"g1Tier"`
	Model          string            `json:"model"`
	URL            string            `json:"url"`
	Headers        map[string]string `json:"headers,omitempty"`
	Body           string            `json:"body"`
	ProofField     int               `json:"proofField"`
	Prompt         string            `json:"prompt"`
	PagePrompt     *string           `json:"pagePrompt"`
	Digest         string            `json:"digest"`
	WireContents   json.RawMessage   `json:"wireContents"`
	Proof          string            `json:"proof,omitempty"`
	FunctionResult string            `json:"functionResult,omitempty"`
	SubmitRounds   int               `json:"submitRounds,omitempty"`
	Rerun          bool              `json:"rerun,omitempty"`
	RerunRounds    int               `json:"rerunRounds,omitempty"`
	Stream         bool              `json:"stream"`
	Proxy          string            `json:"proxy,omitempty"`
	ForceRecreate  bool              `json:"forceRecreate,omitempty"`
	TimeoutMs      int               `json:"timeoutMs,omitempty"`
}

type CancelRequest struct {
	TargetID uint64 `json:"targetId"`
}

// 仅标记排队、初始化和签名的本地超时。冷启动期间也可能发生真实 HTTP/代理错误。
func preparationFailure(err error) ipcResponse {
	var httpErr *url.Error
	var networkErr *net.OpError
	local := errors.Is(err, context.DeadlineExceeded) && !errors.As(err, &httpErr) && !errors.As(err, &networkErr)
	return ipcResponse{Error: err.Error(), LocalWAA: local}
}

func handleMintProof(ctx context.Context, pool *WorkerPool, req MintRequest) ipcResponse {
	if strings.TrimSpace(req.Cookies) == "" {
		return ipcResponse{OK: false, Error: "cookies are required"}
	}

	authUser := parseAuthUser(req.AuthUser)
	bindingPrompt, pagePrompt := resolveBindingAndPagePrompts(req.WireContents, req.Prompt, req.PagePrompt)

	digest := strings.TrimSpace(req.Digest)
	if digest == "" {
		sum := sha256.Sum256([]byte(bindingPrompt))
		digest = hex.EncodeToString(sum[:])
	}

	reqCtx, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()

	lease, err := pool.AcquireWorker(reqCtx, req.Cookies, authUser, req.Model, req.Proxy)
	if err != nil {
		slog.Warn("获取 WAA Worker 失败", "auth_user", authUser, "error", err)
		return preparationFailure(err)
	}
	defer lease.Release()

	worker, poolState := lease.worker, lease.poolState
	if req.ForceRecreate && poolState == "hot" {
		slog.Warn("收到 forceRecreate 请求，强制销毁热 Worker 并冷重建", "auth_user", authUser, "pool_state", poolState)
		if recreateErr := lease.Recreate(reqCtx); recreateErr != nil {
			slog.Warn("强制重建 WAA Worker 失败", "auth_user", authUser, "error", recreateErr)
			return preparationFailure(recreateErr)
		}
		worker, poolState = lease.worker, lease.poolState
	}

	t0 := time.Now()
	proof, protoHeaders, err := worker.ProofByDigest(reqCtx, digest, pagePrompt)
	if err != nil && reqCtx.Err() == nil && poolState == "hot" {
		slog.Warn("热 Worker 签名失败，正在重建 Worker 重试", "auth_user", authUser, "error", err)
		if err = lease.Recreate(reqCtx); err == nil {
			worker, poolState = lease.worker, lease.poolState
			proof, protoHeaders, err = worker.ProofByDigest(reqCtx, digest, pagePrompt)
		}
	}
	if err != nil {
		slog.Warn("生成 WAA Proof 失败", "auth_user", authUser, "error", err)
		return preparationFailure(err)
	}

	headers := buildSessionHeaders(reqCtx, worker, protoHeaders, req.G1Tier)
	lease.Release()
	slog.Info(
		"生成 WAA Proof 成功",
		"auth_user", authUser,
		"pool_state", poolState,
		"digest", digest[:min(8, len(digest))],
		"page_prompt_len", len(pagePrompt),
		"proof_len", len(proof),
		"elapsed_ms", time.Since(t0).Milliseconds(),
	)

	return ipcResponse{
		OK:        true,
		Proof:     proof,
		Digest:    digest,
		PoolState: poolState,
		Headers:   headers,
	}
}

func handleSendRPC(
	reqCtx context.Context,
	reqID uint64,
	pool *WorkerPool,
	req SendRequest,
	writeLine func(ipcResponse) error,
) {
	fail := func(resp ipcResponse) {
		resp.ID = reqID
		if req.Stream {
			resp.Event = "error"
		}
		if err := writeLine(resp); err != nil {
			slog.Warn("IPC 错误响应写入失败", "id", reqID, "error", err)
		}
	}

	if strings.TrimSpace(req.Cookies) == "" {
		fail(ipcResponse{Error: "cookies are required"})
		return
	}
	if strings.TrimSpace(req.URL) == "" {
		fail(ipcResponse{Error: "url is required"})
		return
	}

	authUser := parseAuthUser(req.AuthUser)
	bindingPrompt, pagePrompt := resolveBindingAndPagePrompts(req.WireContents, req.Prompt, req.PagePrompt)
	timeout := 15 * time.Minute
	if !req.Stream {
		timeout = 5 * time.Minute
	}
	if req.TimeoutMs > 0 {
		timeout = time.Duration(req.TimeoutMs) * time.Millisecond
	}

	timeoutCtx, timeoutCancel := context.WithTimeout(reqCtx, timeout)
	defer timeoutCancel()

	prepCtx, prepCancel := context.WithTimeout(timeoutCtx, 90*time.Second)
	lease, err := pool.AcquireWorker(prepCtx, req.Cookies, authUser, req.Model, req.Proxy)
	if err != nil {
		prepCancel()
		fail(preparationFailure(err))
		return
	}
	defer lease.Release()

	worker, poolState := lease.worker, lease.poolState
	if req.ForceRecreate && poolState == "hot" {
		if recreateErr := lease.Recreate(prepCtx); recreateErr != nil {
			prepCancel()
			fail(preparationFailure(recreateErr))
			return
		}
		worker, poolState = lease.worker, lease.poolState
	}

	protReq := aistudio.ProtectedRequest{
		URL:            req.URL,
		Body:           []byte(req.Body),
		Prompt:         bindingPrompt,
		PagePrompt:     pagePrompt,
		ProofField:     req.ProofField,
		Proof:          req.Proof,
		Model:          req.Model,
		FunctionResult: req.FunctionResult,
		SubmitRounds:   req.SubmitRounds,
		Rerun:          req.Rerun,
		RerunRounds:    req.RerunRounds,
	}

	prepared, err := worker.Prepare(prepCtx, protReq)
	if err != nil && prepCtx.Err() == nil && poolState == "hot" && req.Proof == "" {
		slog.Warn("热 Worker 准备 rpc.send 失败，正在重建重试", "auth_user", authUser, "error", err)
		if recreateErr := lease.Recreate(prepCtx); recreateErr == nil {
			worker, poolState = lease.worker, lease.poolState
			prepared, err = worker.Prepare(prepCtx, protReq)
		} else {
			err = recreateErr
		}
	}
	prepCancel()
	if err != nil {
		fail(preparationFailure(err))
		return
	}

	sendReq := aistudio.ProtectedRequest{
		URL:        req.URL,
		Headers:    mergeSendHeaders(timeoutCtx, worker, prepared.Headers, req.Headers, req.G1Tier),
		Body:       prepared.Body,
		Prompt:     bindingPrompt,
		PagePrompt: prepared.PagePrompt,
		ProofField: req.ProofField,
		Proof:      prepared.Proof,
		Model:      req.Model,
	}

	resp, err := worker.SendProtected(camoufoxnative.WithProtectedSent(timeoutCtx, lease.Release), sendReq)
	if err != nil {
		fail(ipcResponse{Error: err.Error()})
		return
	}
	lease.Release()
	defer resp.Body.Close()

	flatHeaders, setCookies := flattenResponseHeaders(resp.Header)
	if !req.Stream {
		bodyBytes, readErr := io.ReadAll(io.LimitReader(resp.Body, maxUnaryBodyBytes+1))
		if readErr != nil {
			fail(ipcResponse{Error: readErr.Error()})
			return
		}
		if len(bodyBytes) > maxUnaryBodyBytes {
			fail(ipcResponse{Error: "unary response exceeded maxUnaryBodyBytes"})
			return
		}
		if writeErr := writeLine(ipcResponse{
			ID:        reqID,
			OK:        true,
			Status:    resp.StatusCode,
			Headers:   flatHeaders,
			SetCookie: setCookies,
			Body:      base64.StdEncoding.EncodeToString(bodyBytes),
			Proof:     resp.Proof,
			PoolState: poolState,
		}); writeErr != nil {
			slog.Warn("IPC 单次响应写入失败", "id", reqID, "error", writeErr)
		}
		return
	}

	if err := writeLine(ipcResponse{
		ID:        reqID,
		Event:     "response",
		OK:        true,
		Status:    resp.StatusCode,
		Headers:   flatHeaders,
		SetCookie: setCookies,
		Proof:     resp.Proof,
		PoolState: poolState,
	}); err != nil {
		return
	}

	buf := make([]byte, streamReadBufBytes)
	for {
		n, readErr := resp.Body.Read(buf)
		if n > 0 {
			chunk := buf[:n]
			respChunk := ipcResponse{
				ID:    reqID,
				Event: "chunk",
				OK:    true,
			}
			if utf8.Valid(chunk) {
				respChunk.Data = string(chunk)
				respChunk.Encoding = "utf8"
			} else {
				respChunk.Data = base64.StdEncoding.EncodeToString(chunk)
				respChunk.Encoding = "base64"
			}
			if writeErr := writeLine(respChunk); writeErr != nil {
				return
			}
		}
		if readErr != nil {
			var endErr error
			if errors.Is(readErr, io.EOF) {
				endErr = writeLine(ipcResponse{ID: reqID, Event: "done", OK: true})
			} else {
				endErr = writeLine(ipcResponse{ID: reqID, Event: "error", OK: false, Error: readErr.Error()})
			}
			if endErr != nil {
				slog.Warn("IPC 流结束事件写入失败", "id", reqID, "error", endErr)
			}
			return
		}
	}
}
