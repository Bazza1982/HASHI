package main

import (
	"context"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestShadowUsesFixedOriginAndPreservesSignedWireTarget(t *testing.T) {
	received := make(chan string, 1)
	owner := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		received <- strings.Join([]string{r.Method, r.RequestURI, r.Header.Get("Authorization"),
			r.Header.Get("X-Forwarded-For"), string(body)}, "|")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusAccepted)
		_, _ = io.WriteString(w, "response")
	}))
	defer owner.Close()
	for _, invalid := range []string{"http://192.0.2.1:7073", owner.URL + "/path", owner.URL + "?x=1"} {
		if _, err := newShadowProxy(invalid, false); err == nil {
			t.Fatalf("allowed non-fixture origin %q", invalid)
		}
	}
	handler, err := newShadowProxy(owner.URL, false)
	if err != nil {
		t.Fatal(err)
	}
	shadow := httptest.NewServer(handler)
	defer shadow.Close()
	target := "/workbench/v1/proxy/api/v2/test%2Fchild?z=%2F&a=1&a=+"
	request, err := http.NewRequest(http.MethodPatch, shadow.URL+target, strings.NewReader("payload"))
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Authorization", "Bearer synthetic-client")
	request.Header.Set("X-Forwarded-For", "192.0.2.10")
	response, err := shadow.Client().Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	body, err := io.ReadAll(response.Body)
	if err != nil || response.StatusCode != http.StatusAccepted || string(body) != "response" {
		t.Fatalf("wrong response: status=%d body=%q error=%v", response.StatusCode, body, err)
	}
	if got, want := <-received, "PATCH|"+target+"|Bearer synthetic-client||payload"; got != want {
		t.Fatalf("wire request = %q; want %q", got, want)
	}
}

func TestShadowDrainsHTTPAndClosesWebSocket(t *testing.T) {
	httpStarted := make(chan struct{})
	replyHTTP := make(chan struct{})
	websocketClosed := make(chan struct{})
	upgrader := websocket.Upgrader{Subprotocols: []string{"fixture.v1"}}
	owner := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/hold":
			close(httpStarted)
			select {
			case <-replyHTTP:
				_, _ = io.WriteString(w, "completed")
			case <-r.Context().Done():
			}
		case "/ws":
			conn, err := upgrader.Upgrade(w, r, nil)
			if err != nil {
				return
			}
			defer conn.Close()
			defer close(websocketClosed)
			kind, body, err := conn.ReadMessage()
			if err == nil {
				_ = conn.WriteMessage(kind, body)
				_, _, _ = conn.ReadMessage()
			}
		}
	}))
	defer owner.Close()
	handler, err := newShadowProxy(owner.URL, false)
	if err != nil {
		t.Fatal(err)
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	stopping, stop := context.WithCancel(context.Background())
	defer stop()
	done := make(chan error, 1)
	go func() { done <- serveShadow(stopping, listener, handler, 2*time.Second) }()

	dialer := websocket.Dialer{Subprotocols: []string{"fixture.v1"}, HandshakeTimeout: time.Second}
	ws, _, err := dialer.Dial("ws://"+listener.Addr().String()+"/ws", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer ws.Close()
	if err := ws.SetReadDeadline(time.Now().Add(4 * time.Second)); err != nil {
		t.Fatal(err)
	}
	if ws.Subprotocol() != "fixture.v1" {
		t.Fatalf("subprotocol = %q", ws.Subprotocol())
	}
	if err := ws.WriteMessage(websocket.BinaryMessage, []byte{1, 2, 3}); err != nil {
		t.Fatal(err)
	}
	kind, body, err := ws.ReadMessage()
	if err != nil || kind != websocket.BinaryMessage || string(body) != "\x01\x02\x03" {
		t.Fatalf("echo = %d %x %v", kind, body, err)
	}

	httpBody := make(chan string, 1)
	go func() {
		client := &http.Client{Timeout: time.Second}
		resp, err := client.Get("http://" + listener.Addr().String() + "/hold")
		if err != nil {
			httpBody <- err.Error()
			return
		}
		defer resp.Body.Close()
		body, _ := io.ReadAll(resp.Body)
		httpBody <- string(body)
	}()
	select {
	case <-httpStarted:
	case <-time.After(time.Second):
		t.Fatal("HTTP request never reached upstream")
	}
	stop()
	close(replyHTTP)
	if body := <-httpBody; body != "completed" {
		t.Fatalf("shutdown cut off an admitted HTTP request: %q", body)
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("shutdown hung on upgraded connection")
	}
	if _, _, err = ws.ReadMessage(); err == nil {
		t.Fatal("downstream WebSocket stayed open")
	}
	select {
	case <-websocketClosed:
	case <-time.After(time.Second):
		t.Fatal("upstream WebSocket stayed open")
	}
}

// A client can leave an SSE subscription open indefinitely. Drain waits for
// an admitted ordinary request, but must cancel any stream at the deadline.
func TestShadowShutdownCancelsAnOpenEventStream(t *testing.T) {
	cancelled := make(chan struct{})
	owner := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: open\n\n")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
		close(cancelled)
	}))
	defer owner.Close()
	handler, err := newShadowProxy(owner.URL, false)
	if err != nil {
		t.Fatal(err)
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	stopping, stop := context.WithCancel(context.Background())
	defer stop()
	done := make(chan error, 1)
	go func() { done <- serveShadow(stopping, listener, handler, 60*time.Millisecond) }()

	client := http.Client{Timeout: 2 * time.Second}
	response, err := client.Get("http://" + listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	line := make([]byte, len("data: open\n\n"))
	if _, err := io.ReadFull(response.Body, line); err != nil || string(line) != "data: open\n\n" {
		t.Fatalf("event stream did not open: %q, %v", line, err)
	}
	stop()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("open stream delayed shutdown past deadline")
	}
	select {
	case <-cancelled:
	case <-time.After(time.Second):
		t.Fatal("upstream stream outlived shutdown")
	}
}
