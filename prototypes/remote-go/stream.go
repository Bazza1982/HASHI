package main

import (
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"time"
)

const streamGatewayRoute = "/workbench/v1/proxy/api/v2/frontend/events/stream"
const streamUpstreamRoute = "/api/v2/frontend/events/stream"

// streamGateway is restricted to one fixture route and a local test upstream.
func streamGateway(origin string, verifier *verifier) (http.Handler, error) {
	target, err := url.Parse(origin)
	if err != nil || target.Scheme != "http" || target.User != nil ||
		target.Path != "" || target.RawQuery != "" || target.Fragment != "" ||
		target.Port() == "" || !net.ParseIP(target.Hostname()).IsLoopback() {
		return nil, errors.New("SSE fixture needs a loopback HTTP origin with an explicit port")
	}
	proxy := &httputil.ReverseProxy{
		Rewrite: func(p *httputil.ProxyRequest) {
			p.SetURL(target)
			p.Out.URL.Path = streamUpstreamRoute
			p.Out.URL.RawPath = ""
			p.Out.Header = make(http.Header)
			p.Out.Header.Set("Accept", "text/event-stream")
			if last := p.In.Header.Get("Last-Event-ID"); last != "" {
				p.Out.Header.Set("Last-Event-ID", last)
			}
		},
		ModifyResponse: func(response *http.Response) error {
			if response.StatusCode == http.StatusOK {
				response.Header.Set("Content-Type", "text/event-stream; charset=utf-8")
				response.Header.Set("Cache-Control", "no-cache")
				response.Header.Set("X-Accel-Buffering", "no")
			}
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, _ error) {
			w.Header().Set("Cache-Control", "no-store")
			writeFailure(w, http.StatusServiceUnavailable, "fixture_upstream_unavailable")
		},
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET "+streamGatewayRoute, func(w http.ResponseWriter, request *http.Request) {
		auth := verifier.verify(request, nil, "", time.Now())
		if auth.code != "ok" {
			writeFailure(w, http.StatusUnauthorized, auth.code)
			return
		}
		proxy.ServeHTTP(w, request)
	})
	return mux, nil
}

func writeFailure(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"ok": false, "error_code": code})
}
