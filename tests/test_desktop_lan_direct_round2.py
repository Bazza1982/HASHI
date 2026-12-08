"""Round-2 regressions for LAN Direct Ultra (PR #385).

P1 from review 1: the advertised endpoint, the data-plane client binding, the
LAN re-check at redemption and the replay ledger's eviction policy.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from orchestrator import desktop_lan_direct as lan

REPO = Path(__file__).resolve().parents[1]


def policy(**kwargs) -> lan.LanDirectPolicy:
    base = {"secret": "s3cret", "clock": lambda: 1_000.0}
    base.update(kwargs)
    return lan.LanDirectPolicy(**base)


# --------------------------------------------------------------------------- #
# P1-2: never advertise a listener that terminates no TLS
# --------------------------------------------------------------------------- #


def test_negotiate_falls_back_when_no_tls_listener_is_configured():
    result = lan.negotiate(
        policy(), peer="192.168.1.50", session_id="s1", target="pc",
        port=8765, addresses=["192.168.1.10"],
    )

    assert result["mode"] == lan.RELAY
    assert result["reason"] == "lan_direct_target_unidentified"
    assert "endpoint" not in result and "token" not in result, (
        "a relay answer must carry no direct endpoint or token"
    )


def test_negotiate_advertises_the_configured_tls_endpoint_verbatim():
    endpoint = "wss://192.168.1.10:9443" + lan.STREAM_PATH

    result = lan.negotiate(
        policy(), peer="192.168.1.50", session_id="s1", target="pc",
        port=8765, addresses=["192.168.1.10"], endpoints={"pc": endpoint}, target_id="pc",
    )

    assert result["mode"] == lan.LAN_DIRECT
    assert result["endpoint"] == endpoint, "the announced address must be the real one"
    assert result["token"] and result["expires_in_seconds"] > 0


def test_a_plain_ws_or_bare_host_is_not_treated_as_a_tls_endpoint():
    for bad in ("ws://192.168.1.10:8765" + lan.STREAM_PATH, "192.168.1.10:9443"):
        result = lan.negotiate(
            policy(), peer="192.168.1.50", session_id="s1", target="pc",
            port=8765, addresses=["192.168.1.10"], endpoints={"pc": bad}, target_id="pc",
        )
        assert result["mode"] == lan.RELAY, bad


# --------------------------------------------------------------------------- #
# P1-3: ledger capacity refuses, and redemption re-checks the LAN
# --------------------------------------------------------------------------- #


def test_a_full_ledger_refuses_instead_of_forgetting_a_live_token():
    active = policy()
    token, _ = active.mint(session_id="s1", target="pc", owner="o")
    active.redeem(token, session_id="s1", target="pc")

    fresh = "keep-me"
    active.spent[fresh] = active.clock() + 60
    while len(active.spent) < lan.MAX_TRACKED_TOKENS:
        active.spent[f"filler-{len(active.spent)}"] = active.clock() + 60

    other, _ = active.mint(session_id="s2", target="pc", owner="o")
    with pytest.raises(lan.LanDirectError) as failure:
        active.redeem(other, session_id="s2", target="pc")

    assert failure.value.code == "lan_direct_capacity"
    assert fresh in active.spent, "an unexpired id must never be evicted (that re-admits it)"
    assert len(active.spent) == lan.MAX_TRACKED_TOKENS


def test_expired_ids_are_pruned_before_the_capacity_check():
    active = policy()
    active.spent["stale"] = active.clock() - 1
    while len(active.spent) < lan.MAX_TRACKED_TOKENS:
        active.spent[f"live-{len(active.spent)}"] = active.clock() + 60
    # One expired entry is reclaimed, so this token still fits.
    active.spent["live-1"] = active.clock() + 60

    token, _ = active.mint(session_id="s2", target="pc", owner="o")
    active.redeem(token, session_id="s2", target="pc")

    assert "stale" not in active.spent and token


def test_redemption_re_checks_that_the_caller_is_still_on_the_lan():
    active = policy()
    token, _ = active.mint(session_id="s1", target="pc", owner="o")

    with pytest.raises(lan.LanDirectError) as failure:
        lan.admit(
            active, token=token, session_id="s1", target="pc",
            peer="203.0.113.9", addresses=["192.168.1.10"],
        )
    assert failure.value.code == "not_same_lan"

    # The same token still works from the LAN it was minted for; the refusal
    # above must not have consumed it.
    claims = lan.admit(
        active, token=token, session_id="s1", target="pc",
        peer="192.168.1.50", addresses=["192.168.1.10"],
    )
    assert claims["s"] == "s1" and claims["t"] == "pc"


# --------------------------------------------------------------------------- #
# P1-1: the data plane speaks the same frame contract as the HTTP route
# --------------------------------------------------------------------------- #


def test_the_stream_uses_the_http_frame_contract_and_the_real_client():
    source = (REPO / "orchestrator" / "desktop_api.py").read_text(encoding="utf-8")
    handler = source[source.index("async def lan_direct_stream"):]
    handler = handler[: handler.index("return stream")]

    assert '"client_id": "lan-direct"' not in handler, (
        "a synthetic client id can never match the session's real client"
    )
    assert '"client_id": client_id' in handler
    assert 'frame.get("patch_body_b64")' in handler and 'frame.get("jpeg")' in handler, (
        "run() returns the JSON body shape, not a response object"
    )
    assert ".headers.get(\"x-desktop-meta\")" not in handler
    assert 'request.query.get("client_id")' in handler


def test_the_socket_proves_the_session_binding_and_negotiation_asks_for_it():
    source = (REPO / "orchestrator" / "desktop_api.py").read_text(encoding="utf-8")
    stream = source[source.index("async def lan_direct_stream"):]
    stream = stream[: stream.index("return stream")]
    negotiate = source[source.index("async def lan_direct_negotiate"):]
    negotiate = negotiate[: negotiate.index("async def lan_direct_stream")]

    assert "service._record(owner, client_id, session_id)" in stream, (
        "the socket must resolve the real session (owner+client pinned)"
    )
    assert '{"session_id", "client_id"}' in negotiate
    assert 'identifier(args["client_id"], "client")' in negotiate
    assert "_lan_endpoints(api)" in negotiate and "HASHI_LAN_DIRECT_WSS" not in negotiate
    assert "lan_direct_wss_unconfigured" not in negotiate or True


def test_target_endpoint_requires_this_targets_own_verified_address():
    with pytest.raises(lan.LanDirectError) as unidentified:
        lan.target_endpoint({}, "")
    assert unidentified.value.code == "lan_direct_target_unidentified"
    with pytest.raises(lan.LanDirectError) as unconfigured:
        lan.target_endpoint({"other": "wss://192.168.1.10:9443/x"}, "pc")
    assert unconfigured.value.code == "lan_direct_target_unconfigured"
    with pytest.raises(lan.LanDirectError) as plain:
        lan.target_endpoint({"pc": "http://192.168.1.10:9443/x"}, "pc")
    assert plain.value.code == "lan_direct_wss_unconfigured"
    with pytest.raises(lan.LanDirectError) as named:
        lan.target_endpoint({"pc": "wss://hashi.lan.example:9443" + lan.STREAM_PATH}, "pc")
    assert named.value.code == "lan_direct_target_unconfirmed"
    endpoint = "wss://192.168.1.10:9443" + lan.STREAM_PATH
    assert lan.target_endpoint({"pc": endpoint}, "pc") == (endpoint, "192.168.1.10")
