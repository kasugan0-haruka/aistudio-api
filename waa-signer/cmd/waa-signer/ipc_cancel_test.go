package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"testing"
	"time"
)

func TestServeIPCImmediateSendCancel(t *testing.T) {
	for _, method := range []string{"rpc.send", "proof.mint"} {
		t.Run(method, func(t *testing.T) { testCancelQueuedRequest(t, method) })
	}
}

func testCancelQueuedRequest(t *testing.T, method string) {
	pool, _ := newOfflinePool()
	// Both responses must arrive while the original lease is still held.
	lease := acquireOffline(t, pool, offlineCookies)
	client, server := net.Pipe()
	defer client.Close()
	if err := client.SetDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		defer server.Close()
		done <- serveIPC(context.Background(), server, server, pool)
	}()

	decoder := json.NewDecoder(client)
	read := func() ipcResponse {
		t.Helper()
		var resp ipcResponse
		if err := decoder.Decode(&resp); err != nil {
			t.Fatal(err)
		}
		return resp
	}
	if resp := read(); resp.Event != "ready" {
		t.Fatalf("unexpected banner: %+v", resp)
	}
	if _, err := fmt.Fprintf(client, `{"id":1,"method":%q,"params":{"cookies":%q,"authUser":0,"url":"https://example.test"}}
{"id":2,"method":"rpc.cancel","params":{"targetId":1}}
`, method, offlineCookies); err != nil {
		t.Fatal(err)
	}
	result, ack := read(), read()
	if result.ID == 2 {
		result, ack = ack, result
	}
	if ack.ID != 2 || !ack.OK || result.ID != 1 || result.OK || result.Error != context.Canceled.Error() {
		t.Fatalf("request was not canceled: result=%+v ack=%+v", result, ack)
	}
	lease.Release()
	client.Close()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}
