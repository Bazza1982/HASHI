package main

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"math"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const (
	requestScheme   = "hashi-shared-hmac-v1"
	responseScheme  = "hashi-shared-response-v1"
	timestampWindow = 300
	nonceTTL        = 600
)

type queryPair struct{ key, value string }

func decodeQueryPart(text string) (string, bool) {
	decoded, err := url.QueryUnescape(text)
	return decoded, err == nil && utf8.ValidString(decoded)
}

func canonicalTarget(path, rawQuery string) (string, bool) {
	var pairs []queryPair
	for _, field := range strings.Split(rawQuery, "&") {
		if field == "" {
			continue
		}
		key, value, _ := strings.Cut(field, "=")
		k, keyOK := decodeQueryPart(key)
		v, valueOK := decodeQueryPart(value)
		if !keyOK || !valueOK {
			return "", false
		}
		pairs = append(pairs, queryPair{k, v})
	}
	if len(pairs) == 0 {
		return path, true
	}
	sort.Slice(pairs, func(i, j int) bool {
		if pairs[i].key == pairs[j].key {
			return pairs[i].value < pairs[j].value
		}
		return pairs[i].key < pairs[j].key
	})
	fields := make([]string, len(pairs))
	for i, pair := range pairs {
		fields[i] = url.QueryEscape(pair.key) + "=" + url.QueryEscape(pair.value)
	}
	return path + "?" + strings.Join(fields, "&"), true
}

func hmacHex(token string, input []byte) string {
	mac := hmac.New(sha256.New, []byte(token))
	mac.Write(input)
	return hex.EncodeToString(mac.Sum(nil))
}

func requestDigest(token, method, target, from string, timestamp int64, nonce string, body []byte) string {
	bodyHash := sha256.Sum256(body)
	input := strings.Join([]string{
		strings.ToUpper(method),
		target,
		strings.ToUpper(from),
		strconv.FormatInt(timestamp, 10),
		nonce,
		hex.EncodeToString(bodyHash[:]),
	}, "\n")
	return hmacHex(token, []byte(input))
}

type nonceKey struct{ sender, value string }

type verifier struct {
	secret  string
	mu      sync.Mutex
	expires map[nonceKey]float64
}

func newVerifier(secret string) *verifier {
	return &verifier{secret: secret, expires: make(map[nonceKey]float64)}
}

func (v *verifier) remember(sender, nonce string, now float64) bool {
	v.mu.Lock()
	defer v.mu.Unlock()
	for key, deadline := range v.expires {
		if deadline <= now {
			delete(v.expires, key)
		}
	}
	key := nonceKey{sender, nonce}
	if _, exists := v.expires[key]; exists {
		return false
	}
	v.expires[key] = now + nonceTTL
	return true
}

type authResult struct{ code, sender string }

func (v *verifier) verify(request *http.Request, body []byte, expectedFrom string, now time.Time) authResult {
	scheme := strings.TrimSpace(request.Header.Get("X-Hashi-Auth-Scheme"))
	rawTimestamp := strings.TrimSpace(request.Header.Get("X-Hashi-Timestamp"))
	nonce := strings.TrimSpace(request.Header.Get("X-Hashi-Nonce"))
	digest := strings.ToLower(strings.TrimSpace(request.Header.Get("X-Hashi-Digest")))
	from := strings.ToUpper(strings.TrimSpace(request.Header.Get("X-Hashi-From-Instance")))
	if v.secret == "" || scheme == "" || rawTimestamp == "" || nonce == "" || digest == "" || from == "" {
		return authResult{code: "auth_required"}
	}
	if scheme != requestScheme || (expectedFrom != "" && from != strings.ToUpper(strings.TrimSpace(expectedFrom))) {
		return authResult{code: "auth_failed"}
	}
	stamp, err := strconv.ParseInt(rawTimestamp, 10, 64)
	if err != nil {
		return authResult{code: "auth_failed"}
	}
	failed := authResult{code: "auth_failed", sender: from}
	unix := float64(now.Unix()) + float64(now.Nanosecond())/1e9
	if math.Abs(unix-float64(stamp)) > timestampWindow {
		return failed
	}
	target, valid := canonicalTarget(request.URL.Path, request.URL.RawQuery)
	if !valid {
		return failed
	}
	expected := requestDigest(v.secret, request.Method, target, from, stamp, nonce, body)
	if !hmac.Equal([]byte(expected), []byte(digest)) || !v.remember(from, nonce, unix) {
		return failed
	}
	return authResult{code: "ok", sender: from}
}

type responseAuth struct {
	Scheme string
	Nonce  string
	Digest string
}

// encodeResponse signs the JSON field types exercised by the current golden fixtures.
func encodeResponse(token, nonce string, payload map[string]any) (responseAuth, error) {
	var out bytes.Buffer
	encoder := json.NewEncoder(&out)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(payload); err != nil {
		return responseAuth{}, err
	}
	canonical := bytes.TrimSuffix(out.Bytes(), []byte{'\n'})
	input := append([]byte(nonce+"\n"), canonical...)
	return responseAuth{responseScheme, nonce, hmacHex(token, input)}, nil
}

func checkResponse(token, nonce string, payload map[string]any, receipt responseAuth) bool {
	if receipt.Scheme != responseScheme || receipt.Nonce != nonce {
		return false
	}
	expected, err := encodeResponse(token, nonce, payload)
	return err == nil && hmac.Equal([]byte(expected.Digest), []byte(receipt.Digest))
}
