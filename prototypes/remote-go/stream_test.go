package main

import (
	"bufio"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"sync/atomic"
	"testing"
	"time"
)

func TestC04SSEFlushCancelAndReconnectFixture(t *testing.T) {

	disconnected := make(chan struct{}, 1)
	var calls atomic.Int32
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, request *http.Request) {
		calls.Add(1)
		if request.URL.Path != streamUpstreamRoute || request.URL.Query().Get("session") != "fixture" ||
			request.Header.Get("Accept") != "text/event-stream" ||
			request.Header.Get("X-Hashi-Digest") != "" {
			t.Errorf("unexpected upstream path, query, or credential forwarding")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		if request.Header.Get("Last-Event-ID") == "1" {
			fmt.Fprint(w, "id: 2\ndata: second\n\n")
			return
		}
		fmt.Fprint(w, "id: 1\ndata: first\n\n")
		w.(http.Flusher).Flush()

		<-request.Context().Done()
		disconnected <- struct{}{}
	}))
	defer origin.Close()
	gateway, err := streamGateway(origin.URL, newVerifier(fixtureToken))
	if err != nil {
		t.Fatal(err)
	}
	proxy := httptest.NewServer(gateway)
	defer proxy.Close()

	client := proxy.Client()
	client.Timeout = 3 * time.Second
	url := proxy.URL + streamGatewayRoute + "?session=fixture"
	request, _ := http.NewRequest("GET", url, nil)
	denied, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	denied.Body.Close()
	if denied.StatusCode != http.StatusUnauthorized || calls.Load() != 0 {
		t.Fatalf("unsigned probe status = %d, forwarded = %d", denied.StatusCode, calls.Load())
	}

	for i := 1; i <= 2; i++ {
		request, _ := http.NewRequest("GET", url, nil)
		if i == 2 {
			request.Header.Set("Last-Event-ID", "1")
		}
		timestamp := time.Now().Unix()
		nonce := fmt.Sprintf("stream-%d", i)
		request.Header.Set("X-Hashi-Auth-Scheme", requestScheme)
		request.Header.Set("X-Hashi-Timestamp", strconv.FormatInt(timestamp, 10))
		request.Header.Set("X-Hashi-Nonce", nonce)
		request.Header.Set("X-Hashi-From-Instance", "FIXTURE-A")
		request.Header.Set("X-Hashi-Digest", requestDigest(fixtureToken, "GET", streamGatewayRoute+"?session=fixture", "FIXTURE-A", timestamp, nonce, nil))
		response, err := client.Do(request)
		if err != nil {
			t.Fatal(err)
		}
		line, readErr := bufio.NewReader(response.Body).ReadString('\n')
		response.Body.Close()
		if response.StatusCode != 200 || response.Header.Get("X-Accel-Buffering") != "no" ||
			readErr != nil || line != fmt.Sprintf("id: %d\n", i) {
			t.Fatalf("event %d: status %d, line %q, error %v", i, response.StatusCode, line, readErr)
		}
		if i == 1 {
			select {
			case <-disconnected:
			case <-time.After(2 * time.Second):
				t.Fatal("closing client stream did not cancel upstream")
			}
		}
	}
	if calls.Load() != 2 {
		t.Fatalf("forwarded requests = %d", calls.Load())
	}
}
