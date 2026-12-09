package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestC04VerifiedWSSTransportRejectsRedirectAndReconnects(t *testing.T) {
	var first atomic.Int32
	upgrader := websocket.Upgrader{Subprotocols: []string{exchangeSubprotocol}}
	peer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/redirect" {
			http.Redirect(w, r, "/forbidden", http.StatusTemporaryRedirect)
			return
		}
		if r.URL.Path == "/forbidden" {
			t.Error("WSS client followed a credentialed redirect")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if r.Header.Get("Authorization") != "Bearer synthetic-wss-token" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		socket, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		defer socket.Close()
		if first.Add(1) == 1 {
			return // Abrupt transport loss before an application receipt.
		}
		_ = socket.WriteJSON(map[string]any{"v": 1, "type": "welcome", "epoch": "fixture-2"})
	}))
	defer peer.Close()
	pool := x509.NewCertPool()
	pool.AddCert(peer.Certificate())
	trust := &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}
	url := "wss" + strings.TrimPrefix(peer.URL, "https")
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()

	if socket, err := dialExchangeFixture(ctx, url+"/redirect", "synthetic-wss-token", trust); err == nil {
		socket.Close()
		t.Fatal("credentialed websocket redirect accepted")
	}
	session, err := dialExchangeFixture(ctx, url, "synthetic-wss-token", trust)
	if err != nil {
		t.Fatal(err)
	}
	defer session.Close()
	_ = session.SetReadDeadline(time.Now().Add(2 * time.Second))
	if _, _, err := session.ReadMessage(); err == nil {
		t.Fatal("disconnect produced an application frame")
	}
	next, err := dialExchangeFixture(ctx, url, "synthetic-wss-token", trust)
	if err != nil {
		t.Fatal(err)
	}
	defer next.Close()
	_ = next.SetReadDeadline(time.Now().Add(2 * time.Second))
	_, payload, err := next.ReadMessage()
	if err != nil {
		t.Fatal(err)
	}
	var welcome struct{ Type, Epoch string }
	if err := json.Unmarshal(payload, &welcome); err != nil || welcome.Type != "welcome" || welcome.Epoch != "fixture-2" {
		t.Fatalf("unexpected frame on fresh connection: %+v (%v)", welcome, err)
	}
}
