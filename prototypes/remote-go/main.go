package main

import (
	_ "embed"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"time"
)

//go:embed testdata/python_health.json
var healthFixture []byte

var fixtureRelease = "development"

type goldenHealthCase struct {
	Name     string
	Snapshot fixtureSnapshot
	Public   map[string]any
	Trusted  map[string]any
}

// The fixture's JSON keys intentionally match the Python input vocabulary.
type fixtureSnapshot struct {
	Instance               map[string]any
	Discovery              map[string]any
	Credential             map[string]any
	Peers                  []map[string]any
	Profile                map[string]any
	HashiStatus            string `json:"hashi_status"`
	CanStartHashi          bool   `json:"can_start_hashi"`
	Capabilities           []string
	Hostname               string
	Platform               string
	PairingTokenTTLSeconds int `json:"pairing_token_ttl_seconds"`
}

func (f fixtureSnapshot) value() healthSnapshot {
	return healthSnapshot{
		Instance: f.Instance, Discovery: f.Discovery, Credential: f.Credential,
		Peers: f.Peers, Profile: f.Profile, HashiStatus: f.HashiStatus,
		CanStartHashi: f.CanStartHashi, Capabilities: f.Capabilities,
		Hostname: f.Hostname, Platform: f.Platform, PairingTokenTTLSeconds: &f.PairingTokenTTLSeconds,
	}
}

func readHealthCases() ([]goldenHealthCase, error) {
	var cases []goldenHealthCase
	err := json.Unmarshal(healthFixture, &cases)
	return cases, err
}

func main() {
	selected := flag.String("fixture", "", "synthetic profile: ready, degraded, or disabled")
	shadow := flag.String("shadow-upstream", "", "isolated loopback Python Remote origin")
	listen := flag.String("shadow-listen", "127.0.0.1:0", "isolated IP address and port for shadow traffic")
	cert := flag.String("shadow-tls-cert", "", "PEM certificate for the shadow listener")
	key := flag.String("shadow-tls-key", "", "PEM private key for the shadow listener")
	flag.Parse()
	if *shadow != "" {
		if *selected != "" {
			log.Fatal("choose either -shadow-upstream or -fixture")
		}
		if err := runShadow(*shadow, *listen, *cert, *key); err != nil {
			log.Fatal(err)
		}
		return
	}
	if *selected == "" {
		fmt.Fprintln(os.Stderr, "Remote protocol prototype: select -fixture or -shadow-upstream to run an isolated listener")
		os.Exit(2)
	}
	cases, err := readHealthCases()
	if err != nil {
		log.Fatal(err)
	}
	for _, scenario := range cases {
		if scenario.Name != *selected {
			continue
		}
		listener, err := net.Listen("tcp4", "127.0.0.1:0")
		if err != nil {
			log.Fatal(err)
		}
		snapshot := scenario.Snapshot.value()
		handler := healthHandler(func() healthSnapshot { return snapshot }, newVerifier(""), time.Now)
		server := http.Server{
			Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("X-Hashi-Fixture-Release", fixtureRelease)
				handler.ServeHTTP(w, r)
			}),
			ReadHeaderTimeout: 3 * time.Second,
			WriteTimeout:      5 * time.Second,
		}
		fmt.Printf("Remote fixture endpoint: http://%s/health\n", listener.Addr())
		log.Fatal(server.Serve(listener))
	}
	log.Fatalf("unknown synthetic fixture %q", *selected)
}
