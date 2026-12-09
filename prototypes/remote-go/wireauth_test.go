package main

import (
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const fixtureToken = "public-fixture-key"
const fixtureNonce = "fixture-nonce"
const fixtureUnix = 1700000000
const fixtureTarget = "/protocol/status?tag=&tag=a%2Bb&tag=%E5%BF%AB&z=a+b"
const fixtureRawURL = "/protocol/status?z=a%20b&tag=&tag=%E5%BF%AB&tag=a%2Bb"
const fixtureDigest = "31cac8ea1db45f757ec8ac88915a5c0a6e98edc8e3dd765df55b9d907e677a00"
const fixtureResponseDigest = "374361e813868fb7d179a6e0a22a85829b465b7550788141dfea1d1a30536df6"
const fixtureBody = "{\"ok\":true}"

func TestC01PythonGoldenSignsRequestAndResponse(t *testing.T) {
	request := httptest.NewRequest("POST", fixtureRawURL, nil)
	target, valid := canonicalTarget(request.URL.Path, request.URL.RawQuery)
	if !valid || target != fixtureTarget {
		t.Fatalf("canonical target = %q", target)
	}
	signed := requestDigest(fixtureToken, request.Method, target, "fixture-a", fixtureUnix, fixtureNonce, []byte(fixtureBody))
	if signed != fixtureDigest {
		t.Fatalf("request digest = %q", signed)
	}
	payload := map[string]any{"ok": true, "label": "快"}
	receipt, err := encodeResponse(fixtureToken, fixtureNonce, payload)
	if err != nil || receipt.Digest != fixtureResponseDigest {
		t.Fatalf("response receipt = %+v, %v", receipt, err)
	}
	if !checkResponse(fixtureToken, fixtureNonce, payload, receipt) || checkResponse(fixtureToken, "new-nonce", payload, receipt) {
		t.Fatal("response nonce binding differs")
	}
}

func TestC02RejectsBeforeRecordingNonce(t *testing.T) {
	request := httptest.NewRequest("POST", fixtureRawURL, nil)
	request.Header.Set("X-Hashi-Auth-Scheme", requestScheme)
	request.Header.Set("X-Hashi-Timestamp", "1700000000")
	request.Header.Set("X-Hashi-Nonce", fixtureNonce)
	request.Header.Set("X-Hashi-Digest", fixtureDigest)
	request.Header.Set("X-Hashi-From-Instance", "FIXTURE-A")
	clock := time.Unix(fixtureUnix, 0)
	v := newVerifier(fixtureToken)
	for _, sample := range []struct {
		name, body, sender, want string
		now                      time.Time
	}{
		{"expired", fixtureBody, "fixture-a", "auth_failed", clock.Add(301 * time.Second)},
		{"bad body", "{}", "fixture-a", "auth_failed", clock},
		{"bad sender", fixtureBody, "fixture-b", "auth_failed", clock},
		{"valid after rejected requests", fixtureBody, "fixture-a", "ok", clock},
		{"duplicate nonce", fixtureBody, "fixture-a", "auth_failed", clock},
	} {
		t.Run(sample.name, func(t *testing.T) {
			if got := v.verify(request, []byte(sample.body), sample.sender, sample.now); got.code != sample.want {
				t.Fatalf("auth result = %s, want %s", got.code, sample.want)
			}
		})
	}
}

func TestC02ConcurrentReplayAcceptsExactlyOnce(t *testing.T) {
	request := httptest.NewRequest("POST", fixtureRawURL, nil)
	request.Header.Set("X-Hashi-Auth-Scheme", requestScheme)
	request.Header.Set("X-Hashi-Timestamp", "1700000000")
	request.Header.Set("X-Hashi-Nonce", fixtureNonce)
	request.Header.Set("X-Hashi-Digest", fixtureDigest)
	request.Header.Set("X-Hashi-From-Instance", "FIXTURE-A")
	v := newVerifier(fixtureToken)
	var accepted atomic.Int32
	var calls sync.WaitGroup
	for range 16 {
		calls.Go(func() {
			if got := v.verify(request, []byte(fixtureBody), "", time.Unix(fixtureUnix, 0)); got.code == "ok" {
				accepted.Add(1)
			}
		})
	}
	calls.Wait()
	if accepted.Load() != 1 {
		t.Fatalf("accepted %d callers for one nonce", accepted.Load())
	}
}
