package main

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"
)

func newShadowProxy(origin string, relayClientIP bool) (http.Handler, error) {
	target, err := url.Parse(origin)
	if err != nil || target.Scheme != "http" || target.User != nil ||
		target.Port() == "" || !net.ParseIP(target.Hostname()).IsLoopback() ||
		target.Path != "" || target.RawQuery != "" || target.ForceQuery || target.Fragment != "" {
		return nil, errors.New("shadow upstream must be an isolated loopback HTTP origin with an explicit port")
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	transport.DisableCompression = true
	return &httputil.ReverseProxy{
		Transport: transport,
		Rewrite: func(p *httputil.ProxyRequest) {
			p.SetURL(target)
			p.Out.Host = p.In.Host
			p.Out.URL.RawQuery = p.In.URL.RawQuery
			// Rewrite receives no caller-supplied forwarding headers.
			if relayClientIP {
				p.SetXForwarded()
			}
		},
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, _ error) {
			w.Header().Set("Cache-Control", "no-store")
			writeFailure(w, http.StatusBadGateway, "shadow_upstream_unavailable")
		},
	}, nil
}

func runShadow(origin, address, certFile, keyFile string) error {
	host, _, err := net.SplitHostPort(address)
	ip := net.ParseIP(host)
	if err != nil || ip == nil || (!ip.IsLoopback() && !ip.IsPrivate() && !ip.IsLinkLocalUnicast()) {
		return errors.New("shadow listen address must be an explicit loopback or LAN IP")
	}
	lan := !ip.IsLoopback()
	if (certFile == "") != (keyFile == "") || (lan && certFile == "") {
		return errors.New("LAN shadow mode requires a TLS certificate and key")
	}
	handler, err := newShadowProxy(origin, lan)
	if err != nil {
		return err
	}
	if lan {
		if err := verifyShadowOwner(origin); err != nil {
			return err
		}
	}
	var tlsConfig *tls.Config
	if certFile != "" {
		pair, err := tls.LoadX509KeyPair(certFile, keyFile)
		if err != nil {
			return err
		}
		tlsConfig = &tls.Config{Certificates: []tls.Certificate{pair}, MinVersion: tls.VersionTLS12}
	}
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return err
	}
	defer listener.Close()
	scheme := "http"
	if tlsConfig != nil {
		listener = tls.NewListener(listener, tlsConfig)
		scheme = "https"
	}
	stopping, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	fmt.Printf("Remote shadow endpoint: %s://%s\n", scheme, listener.Addr())
	return serveShadow(stopping, listener, handler, 4*time.Second)
}

func verifyShadowOwner(origin string) error {
	// A Python Remote that sees every forwarded caller as loopback would
	// grant its local HTTP authority to LAN clients. Verify both projections
	// before opening any LAN socket, with LAN bypass disabled on the owner.
	client := &http.Client{
		Timeout:       2 * time.Second,
		Transport:     &http.Transport{},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	defer client.CloseIdleConnections()
	for _, trusted := range []bool{true, false} {
		req, err := http.NewRequest(http.MethodGet, origin+"/health", nil)
		if err != nil {
			return err
		}
		if !trusted {
			req.Header.Set("X-Forwarded-For", "192.0.2.1")
		}
		response, err := client.Do(req)
		if err != nil {
			return fmt.Errorf("probe shadow owner: %w", err)
		}
		var view struct {
			Trusted     *bool `json:"trusted_view"`
			LANMode     *bool `json:"lan_mode"`
			AutoApprove *bool `json:"pairing_auto_approve"`
		}
		err = json.NewDecoder(io.LimitReader(response.Body, 64<<10)).Decode(&view)
		response.Body.Close()
		if err != nil || response.StatusCode != 200 || view.Trusted == nil || *view.Trusted != trusted ||
			view.LANMode == nil || *view.LANMode || view.AutoApprove == nil || *view.AutoApprove {
			return errors.New("LAN shadow owner must preserve source authority and disable LAN bypass and auto pairing")
		}
	}
	return nil
}

type shadowConnKey struct{}

func serveShadow(stopping context.Context, listener net.Listener, handler http.Handler, grace time.Duration) error {
	requests, cancelRequests := context.WithCancel(context.Background())
	defer cancelRequests()
	// http.Server.Shutdown does not wait for hijacked WebSocket connections.
	// Track handlers so a stopped process closes both sides of every upgrade.
	var active sync.WaitGroup
	var admission sync.Mutex
	draining := false
	server := &http.Server{
		ReadHeaderTimeout: 3 * time.Second,
		BaseContext:       func(net.Listener) context.Context { return requests },
		ConnContext: func(ctx context.Context, conn net.Conn) context.Context {
			return context.WithValue(ctx, shadowConnKey{}, conn)
		},
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			admission.Lock()
			if draining {
				admission.Unlock()
				writeFailure(w, http.StatusServiceUnavailable, "shadow_draining")
				return
			}
			active.Add(1)
			admission.Unlock()
			defer active.Done()
			if r.Header.Get("Upgrade") != "" {
				conn := r.Context().Value(shadowConnKey{}).(net.Conn)
				stopClose := context.AfterFunc(requests, func() { _ = conn.Close() })
				defer stopClose()
			}
			handler.ServeHTTP(w, r)
		}),
	}
	served := make(chan error, 1)
	go func() { served <- server.Serve(listener) }()
	select {
	case err := <-served:
		return err
	case <-stopping.Done():
		admission.Lock()
		draining = true
		admission.Unlock()
	}

	deadline, cancelDeadline := context.WithTimeout(context.Background(), grace)
	defer cancelDeadline()
	shutdownErr := server.Shutdown(deadline)
	cancelRequests()
	if shutdownErr != nil {
		_ = server.Close()
	}
	active.Wait()
	if err := <-served; !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}
