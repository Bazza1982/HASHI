package main

import (
	"encoding/json"
	"maps"
	"net"
	"net/http"
	"time"
)

// healthSnapshot contains the inputs to the original Python wire projection.
// The prototype receives these from a fixture. Runtime owners are not wired.
type healthSnapshot struct {
	Instance               map[string]any
	Discovery              map[string]any
	Credential             map[string]any
	Peers                  []map[string]any
	Profile                map[string]any
	HashiStatus            string
	HashiRunning           bool
	CanStartHashi          bool
	Capabilities           []string
	Hostname               string
	Platform               string
	LANMode                bool
	PairingAutoApprove     bool
	PairingTokenTTLSeconds *int
	LANReadiness           map[string]any
}

var publicInstanceFields = [...]string{
	"instance_id", "display_name", "workbench_port", "platform", "hashi_version", "remote_port",
}

func (s healthSnapshot) project(trusted, tokenConfigured bool, now time.Time) map[string]any {
	status := "ready"
	if len(s.Discovery) > 0 && s.Discovery["readiness"] != "ready" && s.Discovery["readiness"] != "disabled" {
		status = "degraded"
	}
	authMode := "discovery-only"
	if tokenConfigured {
		authMode = "shared-token"
	}
	instance := make(map[string]any)
	view := map[string]any{
		"ok":                        true,
		"status":                    status,
		"remote_status":             status,
		"hashi_status":              s.HashiStatus,
		"hashi_running":             s.HashiRunning,
		"can_start_hashi":           s.CanStartHashi,
		"instance":                  instance,
		"hostname":                  s.Hostname,
		"platform":                  s.Platform,
		"ts":                        float64(now.Unix()) + float64(now.Nanosecond())/1e9,
		"protocol_auth_mode":        authMode,
		"lan_mode":                  s.LANMode,
		"pairing_auto_approve":      s.PairingAutoApprove,
		"pairing_token_ttl_seconds": s.PairingTokenTTLSeconds,
		"trusted_view":              trusted,
		"discovery":                 s.Discovery,
		"lan_readiness":             s.LANReadiness,
	}
	if trusted {
		maps.Copy(instance, s.Instance)
		view["local_network_profile"] = s.Profile
		view["peers"] = s.Peers
		view["credential"] = s.Credential
	} else {
		for _, key := range publicInstanceFields {
			instance[key] = s.Instance[key]
		}
		instance["capabilities"] = s.Capabilities
		view["peer_count"] = len(s.Peers)
		view["shared_token_configured"] = tokenConfigured
	}
	instance["hashi_status"] = s.HashiStatus
	instance["hashi_running"] = s.HashiRunning
	instance["can_start_hashi"] = s.CanStartHashi
	return view
}

func healthHandler(snapshot func() healthSnapshot, authenticator *verifier, clock func() time.Time) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, request *http.Request) {
		address, _, _ := net.SplitHostPort(request.RemoteAddr)
		now := clock()
		trusted := net.ParseIP(address).IsLoopback()
		if !trusted {
			trusted = authenticator.verify(request, nil, "", now).code == "ok"
		}
		view := snapshot().project(trusted, authenticator.secret != "", now)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(view)
	})
	return mux
}
