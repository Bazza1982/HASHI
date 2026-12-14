# Remote LAN connectivity and repair verification

Remote can check both directions between two known LAN instances on demand.
The check uses discovery's current route candidates and the existing Remote
shared credential. Each connection uses a new signed request. The local
controller accepts a successful return direction only after receiving the
peer's matching inbound request on its own Remote listener.

## Local diagnosis and repair

Run this on either device with its actual Remote port. Add `--tls` when the
local Remote listens over HTTPS.

```powershell
python -m remote.peer_check OTHER_INSTANCE --port 8767
python -m remote.peer_check OTHER_INSTANCE --port 8767 --repair 'D:\Path\To\InstanceHome'
```

The second command is Windows-only. It applies the existing local doctor
repair, then performs a fresh two-way check. Only `repair_verified` returns
exit 0. A repair that changed local rules but lacks peer verification returns
`repair_applied_unverified` with exit 2. An unsuccessful local repair returns
exit 4. The underlying doctor continues to report its local observations.

The `forward` and `reverse` observations name the source and destination
instance and report a reason code. For example, `one_way` with a reachable
forward direction and `loopback_only_bind` on the return direction identifies
the return destination as the affected device. A timeout alone cannot identify
which network component dropped traffic. The result leaves `fault_instance`
empty when a fresh destination-owned listener or firewall observation does
not support attribution.

If the first device cannot reach the second, it cannot ask the second to
initiate the return check. In that case, run the command from the other
device. A missing route, missing credential or older peer leaves the return
direction unverified.

## Remote and repair integration

- `POST /lan-readiness/verify-peer/{peer_id}` is an explicit loopback call.
  Automatic local rule repair can call it after applying a change. Require
  `status == connected` and `peer_verified == true` for the repaired
  instance and selected peer before publishing a success receipt. Zero from
  the local rule writer or a green `/health` supplies only local evidence.
- `/protocol/lan-connectivity` exchanges authenticated, bounded diagnostics.
  A reverse request goes only to the authenticated caller's known LAN address
  and registered port. The initiating Remote observes the peer's matching
  echo on its listener before returning `peer_verified`.
- Health, readiness projection, discovery polling, firewall policy and
  listeners retain their existing ownership. This diagnostic does not change
  firewall rules on the peer or introduce periodic probes.

Lane 1 can consume the loopback verification endpoint from its policy-driven
repair. The Windows command above is the full repair-and-verify entry point in
this change.
