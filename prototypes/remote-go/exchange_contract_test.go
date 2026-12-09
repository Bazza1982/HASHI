package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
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

type exchangeCall func(string, map[string]any, any)

func startExchangeContract(t *testing.T, ctx context.Context) exchangeCall {
	t.Helper()
	py := os.Getenv("HASHI_EXCHANGE_TEST_PYTHON")
	if py == "" {
		t.Skip("set HASHI_EXCHANGE_TEST_PYTHON to exercise the real Python inbox/outbox")
	}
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
	t.Cleanup(func() {
		input.Close()
		if err := command.Wait(); err != nil && !t.Failed() {
			t.Errorf("Exchange fixture: %v: %s", err, stderr.String())
		}
	})
	encoder, decoder := json.NewEncoder(input), json.NewDecoder(output)
	return func(op string, fields map[string]any, output any) {
		t.Helper()
		request := map[string]any{"op": op}
		for key, value := range fields {
			request[key] = value
		}
		if err := encoder.Encode(request); err != nil {
			t.Fatal(err)
		}
		if err := decoder.Decode(output); err != nil {
			t.Fatalf("fixture operation %s: %v", op, err)
		}
	}
}

func exchangeFixture(t *testing.T, receive func(*websocket.Conn)) *httptest.Server {
	t.Helper()
	upgrader := websocket.Upgrader{Subprotocols: []string{exchangeSubprotocol}}
	peer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer synthetic-wss-token" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		peer, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		defer peer.Close()
		_ = peer.SetReadDeadline(time.Now().Add(10 * time.Second))
		_ = peer.SetWriteDeadline(time.Now().Add(10 * time.Second))
		receive(peer)
	}))
	t.Cleanup(peer.Close)
	return peer
}

func dialContractPeer(t *testing.T, ctx context.Context, peer *httptest.Server) *websocket.Conn {
	t.Helper()
	roots := x509.NewCertPool()
	roots.AddCert(peer.Certificate())
	trust := &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12}
	endpoint := "wss" + strings.TrimPrefix(peer.URL, "https")
	ws, err := dialExchangeFixture(ctx, endpoint, "synthetic-wss-token", trust)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ws.Close() })
	_ = ws.SetReadDeadline(time.Now().Add(12 * time.Second))
	_ = ws.SetWriteDeadline(time.Now().Add(12 * time.Second))
	return ws
}

func readContractFrame(t *testing.T, ws *websocket.Conn) json.RawMessage {
	t.Helper()
	kind, frame, err := ws.ReadMessage()
	if err != nil || kind != websocket.TextMessage {
		t.Fatalf("expected text frame, got opcode %d: %v", kind, err)
	}
	return frame
}

type outboxSnapshot struct {
	State     string
	UpdatedAt float64 `json:"updated_at"`
}

type wireResult struct {
	Queued    int
	Code      string
	CloseCode int `json:"close_code"`
}

type outboundReceipt struct {
	MessageID string `json:"message_id"`
	Status    string
}

var outboxReceipts = []outboundReceipt{
	{"unrelated", "delivered"},
	{"outbox_2", "delivered"},
	{"outbox_2", "accepted"},
	{"outbox_2", "delivered"},
	{"outbox_1", "accepted"},
	{"outbox_1", "delivered"},
	{"outbox_1", "accepted"},
	{"outbox_1", "delivered"},
}

func TestC04ExchangeDurableAcceptAckAndExactOutboxRetry(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	t.Cleanup(cancel)
	call := startExchangeContract(t, ctx)

	var deliveries [2]json.RawMessage
	for i := range deliveries {
		call("delivery", map[string]any{"attempt": i + 1}, &deliveries[i])
	}
	prepare := func(id string) json.RawMessage {
		var frame json.RawMessage
		call("prepare", map[string]any{"message_id": id}, &frame)
		return frame
	}
	frame := prepare("outbox_1")
	original := append([]byte(nil), frame...)

	var streams atomic.Int32
	persisted := make(chan struct{}, 2)
	seenACK := make(chan json.RawMessage, 1)
	wireSends := make(chan []byte, 2)
	peer := exchangeFixture(t, func(ws *websocket.Conn) {
		i := int(streams.Add(1)) - 1
		if i >= len(deliveries) {
			t.Error("unexpected reconnect")
			return
		}
		outbound := map[string]bool{}
		for j := 0; j <= i; j++ {
			_, payload, err := ws.ReadMessage()
			var sent struct {
				MessageID string `json:"message_id"`
				Type      string
			}
			if err != nil || json.Unmarshal(payload, &sent) != nil ||
				sent.Type != "send" || sent.MessageID != fmt.Sprintf("outbox_%d", j+1) {
				t.Errorf("unexpected outbound frame: %s (%v)", payload, err)
				return
			}
			outbound[sent.MessageID] = true
			if j == 0 {
				wireSends <- payload
			}
		}
		if err := ws.WriteMessage(websocket.TextMessage, deliveries[i]); err != nil {
			t.Error(err)
			return
		}
		select {
		case <-persisted:
		case <-ctx.Done():
			return
		}
		if i == 0 {
			return
		}
		_, ack, err := ws.ReadMessage()
		if err != nil {
			t.Error(err)
			return
		}
		seenACK <- ack
		for j, receipt := range outboxReceipts {
			if j > 0 && !outbound[receipt.MessageID] {
				t.Errorf("cannot acknowledge an outgoing frame that never arrived: %s", receipt.MessageID)
				return
			}
			if err := ws.WriteJSON(map[string]any{
				"v": 1, "type": "receipt", "message_id": receipt.MessageID, "status": receipt.Status,
			}); err != nil {
				t.Error(err)
				return
			}
		}
	})

	var inboxKey string
	for i := range deliveries {
		ws := dialContractPeer(t, ctx, peer)
		if err := ws.WriteMessage(websocket.TextMessage, frame); err != nil {
			t.Fatal(err)
		}
		if i == 1 {
			if err := ws.WriteMessage(websocket.TextMessage, prepare("outbox_2")); err != nil {
				t.Fatal(err)
			}
		}
		incoming := readContractFrame(t, ws)
		var result struct {
			Key      string
			Replayed bool
			Runs     int
			Ack      json.RawMessage
		}
		call("accept", map[string]any{"delivery": incoming}, &result)
		if result.Runs != 0 || result.Replayed != (i == 1) {
			t.Fatalf("accept must persist before scheduling and flag replay, got %+v", result)
		}
		persisted <- struct{}{}
		if i == 0 {
			inboxKey = result.Key
			if _, _, err := ws.ReadMessage(); err == nil {
				t.Fatal("expected disconnect before ACK")
			}
			var state string
			call("mark_attempt_lost", map[string]any{"message_id": "outbox_1"}, &state)
			var pending []json.RawMessage
			call("pending", nil, &pending)
			if state != "delivery_unknown" || len(pending) != 1 || !bytes.Equal(pending[0], original) {
				t.Fatal("outbox did not preserve the unconfirmed outgoing frame for retry")
			}
			frame = pending[0]
			continue
		}

		if inboxKey == "" || result.Key != inboxKey {
			t.Fatal("resumed delivery created a second durable inbox record")
		}
		if err := ws.WriteMessage(websocket.TextMessage, result.Ack); err != nil {
			t.Fatal(err)
		}
		select {
		case raw := <-seenACK:
			var ack map[string]any
			if err := json.Unmarshal(raw, &ack); err != nil ||
				!reflect.DeepEqual(ack, map[string]any{
					"v": float64(1), "type": "ack", "delivery_id": "delivery_2",
					"message_id": "message_1", "status": "delivered",
				}) {
				t.Fatalf("inbox ACK did not confirm the persisted inbound message: %s", raw)
			}
		case <-ctx.Done():
			t.Fatal("peer did not receive inbound ACK")
		}
		var scheduled struct{ Runs int }
		for range 2 {
			call("schedule", map[string]any{"delivery": incoming}, &scheduled)
			if scheduled.Runs != 1 {
				t.Fatalf("durable delivery scheduled %d times", scheduled.Runs)
			}
		}
		assertOutboxWireReceipts(t, ws, call, original)
	}
	if !bytes.Equal(<-wireSends, <-wireSends) {
		t.Fatal("the frame changed across real WSS connections")
	}
}

func assertOutboxWireReceipts(t *testing.T, ws *websocket.Conn, call exchangeCall, original []byte) {
	t.Helper()
	snapshot := func(id string) *outboxSnapshot {
		var state *outboxSnapshot
		call("state", map[string]any{"message_id": id}, &state)
		return state
	}
	state1, state2 := snapshot("outbox_1"), snapshot("outbox_2")
	for i, step := range outboxReceipts {
		raw := readContractFrame(t, ws)
		var wire outboundReceipt
		if err := json.Unmarshal(raw, &wire); err != nil || wire != step {
			t.Fatalf("receipt %d: %s (%v)", i, raw, err)
		}
		var result wireResult
		call("wire", map[string]any{"frame": string(raw)}, &result)
		if result.Code != "" || result.Queued != 0 {
			t.Fatalf("unexpected receipt dispatch outcome: %+v", result)
		}
		next1, next2 := snapshot("outbox_1"), snapshot("outbox_2")
		if next1 == nil || next2 == nil || snapshot("unrelated") != nil {
			t.Fatal("receipt unexpectedly created or removed an outbox record")
		}
		switch i {
		case 1:
			if next2.State != "delivered" || next2.UpdatedAt == state2.UpdatedAt {
				t.Fatal("out-of-order receipt did not complete outbox_2")
			}
		default:
			if *next2 != *state2 {
				t.Fatal("unrelated, late or duplicate receipt mutated outbox_2")
			}
		}
		switch i {
		case 4:
			if next1.State != "accepted" {
				t.Fatal("nonterminal receipt did not preserve accepted state")
			}
		case 5:
			if next1.State != "delivered" || next1.UpdatedAt == state1.UpdatedAt {
				t.Fatal("matching delivered receipt did not complete outbox_1")
			}
		default:
			if *next1 != *state1 {
				t.Fatal("unrelated, late or duplicate receipt mutated outbox_1")
			}
		}
		// Verify the targeted record remains retryable until its own delivered receipt.
		var pending []json.RawMessage
		call("pending", nil, &pending)
		if i < 1 {
			if len(pending) != 2 || !bytes.Equal(pending[0], original) {
				t.Fatal("unrelated receipt removed or rewrote a pending message")
			}
		} else if i < 5 {
			if len(pending) != 1 || !bytes.Equal(pending[0], original) {
				t.Fatal("outbox_1 ceased retrying before its own delivered receipt")
			}
		} else if len(pending) != 0 {
			t.Fatal("late or duplicate receipt made a terminal message retryable")
		}
		state1, state2 = next1, next2
	}
}

func TestC04ExchangeSlowConsumerBoundsReorderedDeliveryQueue(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	t.Cleanup(cancel)
	call := startExchangeContract(t, ctx)
	var burst []json.RawMessage
	call("burst", nil, &burst)
	if len(burst) != 101 {
		t.Fatalf("fixture needs one more frame than capacity: %d", len(burst))
	}
	closed := make(chan int, 1)
	peer := exchangeFixture(t, func(ws *websocket.Conn) {
		for _, frame := range burst {
			if err := ws.WriteMessage(websocket.TextMessage, frame); err != nil {
				t.Error(err)
				return
			}
		}
		_, payload, err := ws.ReadMessage()
		if e, ok := err.(*websocket.CloseError); ok {
			closed <- e.Code
		} else {
			t.Errorf("expected only a backpressure close, got %q (%v)", payload, err)
		}
	})
	ws := dialContractPeer(t, ctx, peer)
	for i := range burst {
		raw := readContractFrame(t, ws)
		var result wireResult
		call("wire", map[string]any{"frame": string(raw)}, &result)
		if i < 100 {
			if result.Queued != i+1 || result.Code != "" || result.CloseCode != 0 {
				t.Fatalf("queue admission %d: %+v", i, result)
			}
			continue
		}
		if result.Queued != 100 || result.Code != "LOCAL_BACKPRESSURE" || result.CloseCode != websocket.CloseTryAgainLater {
			t.Fatalf("queue accepted overflow or failed unclearly: %+v", result)
		}
		err := ws.WriteControl(websocket.CloseMessage, websocket.FormatCloseMessage(result.CloseCode, ""), time.Now().Add(time.Second))
		if err != nil {
			t.Fatal(err)
		}
	}
	select {
	case code := <-closed:
		if code != websocket.CloseTryAgainLater {
			t.Fatalf("peer observed close code %d, want 1013", code)
		}
	case <-ctx.Done():
		t.Fatal("peer did not observe backpressure")
	}
	var messages []string
	call("drain", nil, &messages)
	if len(messages) != 100 {
		t.Fatalf("drained %d frames, expected 100 admitted arrivals", len(messages))
	}
	for i, id := range messages {
		if want := fmt.Sprintf("message_%d", 100-i); id != want {
			t.Fatalf("arrival %d = %s, want %s", i, id, want)
		}
	}
}
