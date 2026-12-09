package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestC04ExchangeDurableAcceptAckAndExactOutboxRetry(t *testing.T) {
	py := os.Getenv("HASHI_EXCHANGE_TEST_PYTHON")
	if py == "" {
		t.Skip("set HASHI_EXCHANGE_TEST_PYTHON to exercise the real Python inbox/outbox")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	command := exec.CommandContext(ctx, py, "-B", filepath.Join("testdata", "exchange_contract.py"), t.TempDir())
	input, err := command.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	output, err := command.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	var stderr bytes.Buffer
	command.Stderr = &stderr
	if err := command.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() {
		input.Close()
		if err := command.Wait(); err != nil && !t.Failed() {
			t.Errorf("Exchange fixture: %v: %s", err, stderr.String())
		}
	}()
	encoder, decoder := json.NewEncoder(input), json.NewDecoder(output)
	call := func(op string, fields map[string]any, output any) {
		t.Helper()
		if fields == nil {
			fields = map[string]any{}
		}
		fields["op"] = op
		if err := encoder.Encode(fields); err != nil {
			t.Fatal(err)
		}
		if err := decoder.Decode(output); err != nil {
			t.Fatalf("fixture operation %s: %v", op, err)
		}
	}
	var deliveries [2]json.RawMessage
	for i := range deliveries {
		call("delivery", map[string]any{"attempt": i + 1}, &deliveries[i])
	}
	var frame json.RawMessage
	call("prepare", nil, &frame)
	var streams atomic.Int32
	accepted := make(chan struct{}, 2)
	wireSends := make(chan []byte, 2)
	acks := make(chan []byte, 1)
	upgrader := websocket.Upgrader{Subprotocols: []string{exchangeSubprotocol}}
	peer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer synthetic-wss-token" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		ws, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer ws.Close()
		_ = ws.SetReadDeadline(time.Now().Add(5 * time.Second))
		i := int(streams.Add(1)) - 1
		if i >= len(deliveries) {
			return
		}
		_, payload, err := ws.ReadMessage()
		if err != nil {
			return
		}
		wireSends <- payload
		if err := ws.WriteMessage(websocket.TextMessage, deliveries[i]); err != nil {
			return
		}
		select {
		case <-accepted:
		case <-ctx.Done():
			return
		}
		if i == 0 {
			return // Inbound commit succeeded, then the cable dropped before ACK.
		}
		if _, ack, err := ws.ReadMessage(); err == nil {
			acks <- ack
		}
	}))
	defer peer.Close()
	roots := x509.NewCertPool()
	roots.AddCert(peer.Certificate())
	trust := &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12}
	endpoint := "wss" + strings.TrimPrefix(peer.URL, "https")
	var initialKey string

	for i := range deliveries {
		ws, err := dialExchangeFixture(ctx, endpoint, "synthetic-wss-token", trust)
		if err != nil {
			t.Fatal(err)
		}
		defer ws.Close()
		_ = ws.SetReadDeadline(time.Now().Add(5 * time.Second))
		if err := ws.WriteMessage(websocket.TextMessage, frame); err != nil {
			t.Fatal(err)
		}
		_, raw, err := ws.ReadMessage()
		if err != nil {
			t.Fatal(err)
		}
		var result struct {
			Key      string
			Replayed bool
			Runs     int
			Ack      json.RawMessage
		}
		call("accept", map[string]any{"delivery": json.RawMessage(raw)}, &result)
		if result.Runs != 0 || result.Replayed != (i == 1) {
			t.Fatalf("accept must persist before scheduling and flag replay, got %+v", result)
		}
		accepted <- struct{}{}
		if i == 0 {
			initialKey = result.Key
			if _, _, err := ws.ReadMessage(); err == nil {
				t.Fatal("expected disconnect before ACK")
			}
			var state string
			call("update_outbox", map[string]any{"state": "delivery_unknown"}, &state)
			var pending []json.RawMessage
			call("pending", nil, &pending)
			if state != "delivery_unknown" || len(pending) != 1 || !bytes.Equal(pending[0], frame) {
				t.Fatal("outbox did not retain exact frame on reconnect")
			}
			frame = pending[0]
			continue
		}
		if initialKey == "" || result.Key != initialKey {
			t.Fatal("resumed delivery created a second durable inbox record")
		}
		if err := ws.WriteMessage(websocket.TextMessage, result.Ack); err != nil {
			t.Fatal(err)
		}
		select {
		case raw := <-acks:
			var ack map[string]any
			if err := json.Unmarshal(raw, &ack); err != nil ||
				!reflect.DeepEqual(ack, map[string]any{
					"v": float64(1), "type": "ack", "delivery_id": "delivery_2",
					"message_id": "message_1", "status": "delivered",
				}) {
				t.Fatalf("wire ACK was not bound to the persisted delivery: %s", raw)
			}
		case <-ctx.Done():
			t.Fatal("peer did not receive ACK")
		}
		var scheduled struct {
			Runs int
		}
		for range 2 {
			call("schedule", map[string]any{"delivery": json.RawMessage(raw)}, &scheduled)
			if scheduled.Runs != 1 {
				t.Fatalf("durable delivery scheduled %d times", scheduled.Runs)
			}
		}
		var state string
		call("update_outbox", map[string]any{"state": "delivered"}, &state)
		var pending []json.RawMessage
		call("pending", nil, &pending)
		if state != "delivered" || len(pending) != 0 {
			t.Fatal("terminal outbox entry became eligible for retry")
		}
	}

	next := func() []byte {
		t.Helper()
		select {
		case raw := <-wireSends:
			return raw
		case <-ctx.Done():
			t.Fatal("peer did not receive outbound message")
			return nil
		}
	}
	if !bytes.Equal(next(), next()) {
		t.Fatal("the frame changed across real WSS connections")
	}
}
