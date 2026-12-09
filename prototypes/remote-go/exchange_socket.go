package main

import (
	"context"
	"crypto/tls"
	"errors"
	"net"
	"net/http"
	"net/url"
	"time"

	"github.com/gorilla/websocket"
)

const exchangeSubprotocol = "hashi-exchange.v1"
const maxExchangeFrameBytes = 65536

// dialExchangeFixture proves the local WSS transport boundary. Publishing,
// durable accept/schedule and retry processing still belong to the Python service.
func dialExchangeFixture(ctx context.Context, endpoint, token string, trust *tls.Config) (*websocket.Conn, error) {
	url, err := url.Parse(endpoint)
	if err != nil || url.Scheme != "wss" || url.User != nil ||
		!net.ParseIP(url.Hostname()).IsLoopback() || trust == nil || trust.InsecureSkipVerify {
		return nil, errors.New("fixture requires WSS to loopback with certificate verification")
	}
	dialer := websocket.Dialer{
		HandshakeTimeout: 5 * time.Second,
		TLSClientConfig:  trust.Clone(),
		Subprotocols:     []string{exchangeSubprotocol},
	}
	headers := http.Header{"Authorization": {"Bearer " + token}}
	connection, response, err := dialer.DialContext(ctx, endpoint, headers)
	if err != nil {
		if response != nil {
			response.Body.Close()
		}
		return nil, err
	}
	if connection.Subprotocol() != exchangeSubprotocol {
		connection.Close()
		return nil, errors.New("SUBPROTOCOL_REJECTED")
	}
	connection.SetReadLimit(maxExchangeFrameBytes)
	return connection, nil
}
