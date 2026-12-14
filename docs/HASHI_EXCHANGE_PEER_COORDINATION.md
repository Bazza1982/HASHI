# HASHI Exchange peer coordination

Phase 2-A runs in Remote. Exchange negotiates `connectivity_coordination_v1`
and enforces its own credential scope and directional instance grants. HASHI
also pins each permitted peer to the Exchange actor, Exchange registered
instance and the existing Remote instance ID. Configure the pins in the local
instance's Exchange configuration alongside its existing credential reference.

```json
{ "connectivity_peers": [
  {"registered_instance_id":"instance_b","actor_id":"actor_b","remote_instance_id":"HASHI-B"}
] }
```

An empty pin list leaves coordination disabled. A server can negotiate only
coordination. In that case HASHI skips HChat publication and HChat delivery
on that connection. The HChat freshness requirement still applies whenever
HChat is used.

## Direct route and repair

An authenticated endpoint event supplies short-lived RFC 1918 addresses,
the Remote port, TLS selection, and reported health. Candidate addresses
are used only by the signed LAN probe until the expected Remote instance
confirms its identity. Normal Remote routing can then use the verified
address while the advertisement is current. An expired advertisement or
Exchange disconnect retires its route. Reported health never proves direct
reachability.

On a transport failure HASHI can send one rate-limited diagnostic hint to
the paired instance. The receiving Remote checks the local link and
reconciles the existing Windows policy through its guarded maintenance
entry. The local policy still decides the mode, scope and cooldown. The
Exchange frame cannot supply a rule, profile, command or target address.
A diagnosis result correlates to the original request and triggers another
real two-way probe. Only the locally observed return connection can mark
recovery verified.

## Workbench projection

Local Workbench components can read `GET /exchange/connectivity/status`
through the local Remote listener with the local instance's existing signed
request proof. The endpoint is read-only and accepts literal loopback
callers. Its JSON contains `schema_version`, `available`, and a `peers` list.
Each peer includes its Remote ID, verified link `status`, current `recovery`
stage, directional probe evidence, and separate local and peer-reported
recovery fields. The status does not trigger probes or repair.
