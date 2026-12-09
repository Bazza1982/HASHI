package main

import (
	"encoding/json"
	"net/http/httptest"
	"reflect"
	"strconv"
	"testing"
	"time"
)

func TestC03HealthMatchesPythonProjection(t *testing.T) {
	cases, err := readHealthCases()
	if err != nil || len(cases) != 3 {
		t.Fatalf("could not load Python health cases: %v", err)
	}
	clock := func() time.Time { return time.Unix(fixtureUnix, 0) }
	current := cases[0].Snapshot.value()
	samples := 0
	handler := healthHandler(func() healthSnapshot { samples++; return current }, newVerifier(""), clock)
	for _, scenario := range cases {
		current = scenario.Snapshot.value()
		for _, view := range []struct {
			name, address string
			want          map[string]any
		}{
			{"public", "192.0.2.1:9000", scenario.Public},
			{"trusted", "127.0.0.1:9000", scenario.Trusted},
		} {
			t.Run(scenario.Name+"/"+view.name, func(t *testing.T) {
				request := httptest.NewRequest("GET", "/health", nil)
				request.RemoteAddr = view.address
				response := httptest.NewRecorder()
				handler.ServeHTTP(response, request)
				var got map[string]any
				if err := json.Unmarshal(response.Body.Bytes(), &got); response.Code != 200 || err != nil {
					t.Fatalf("status %d, decode error %v", response.Code, err)
				}
				if got["ts"] != float64(fixtureUnix) {
					t.Fatalf("unexpected clock %v", got["ts"])
				}
				delete(got, "ts")
				if !reflect.DeepEqual(got, view.want) {
					t.Fatalf("got  %v\nwant %v", got, view.want)
				}
			})
		}
	}
	if samples != 6 {
		t.Fatalf("read %d snapshots for six requests", samples)
	}
}

func TestC03ReplayedCredentialReturnsPublicProjection(t *testing.T) {
	cases, err := readHealthCases()
	if err != nil || len(cases) == 0 {
		t.Fatalf("could not load Python health cases: %v", err)
	}
	handler := healthHandler(func() healthSnapshot { return cases[0].Snapshot.value() }, newVerifier(fixtureToken), func() time.Time {
		return time.Unix(fixtureUnix, 0)
	})
	request := httptest.NewRequest("GET", "/health", nil)
	request.RemoteAddr = "192.0.2.1:9000"
	request.Header.Set("X-Hashi-Auth-Scheme", requestScheme)
	request.Header.Set("X-Hashi-Timestamp", strconv.Itoa(fixtureUnix))
	request.Header.Set("X-Hashi-Nonce", fixtureNonce)
	request.Header.Set("X-Hashi-From-Instance", "FIXTURE-A")
	request.Header.Set("X-Hashi-Digest", requestDigest(fixtureToken, "GET", "/health", "FIXTURE-A", fixtureUnix, fixtureNonce, nil))
	for _, trusted := range []bool{true, false} {
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, request)
		var body map[string]any
		if err := json.Unmarshal(response.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
		if body["trusted_view"] != trusted {
			t.Fatalf("trusted = %v, want %v", body["trusted_view"], trusted)
		}
		_, profile := body["local_network_profile"]
		if profile != trusted {
			t.Fatalf("profile disclosure = %v, want %v", profile, trusted)
		}
	}
}
