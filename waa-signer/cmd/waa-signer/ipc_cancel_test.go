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
	pool, _ := newOfflinePool()
	// Hold this account until the cancel reply so send cannot finish first.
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
	if _, err := fmt.Fprintf(client, `{"id":1,"method":"rpc.send","params":{"cookies":%q,"authUser":0,"url":"https://example.test"}}
{"id":2,"method":"rpc.cancel","params":{"targetId":1}}
`, offlineCookies); err != nil {
		t.Fatal(err)
	}
	if resp := read(); resp.ID != 2 || !resp.OK {
		t.Fatalf("cancel missed pending send: %+v", resp)
	}
	lease.Release()
	if resp := read(); resp.ID != 1 || resp.OK || resp.Error != context.Canceled.Error() {
		t.Fatalf("send was not canceled: %+v", resp)
	}
	client.Close()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}
