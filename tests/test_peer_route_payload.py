"""The connectivity payload must carry the route this instance derived per peer."""

from __future__ import annotations

import pathlib

import pytest

from remote import relay_session
from remote.api import peer_connectivity as connectivity

TOKEN = "shared-token"
RELAY = "relay-token"
CAP = "encrypted_relay_v1"
PEER = "B"
OTHER = "C"


def _sample(peer: str, state: str = "ok") -> dict:
    return {"state": state, "peer": peer, "reason_code": "", "source": peer}


def _payload(
    peer: str, forward: str, reverse: str, *, relay_state: str | None = None
) -> dict:
    forward_sample = _sample(peer, forward)
    reverse_sample = _sample("local", reverse)
    return connectivity.summarize(
        forward_sample,
        reverse_sample,
        route=connectivity.note_route_sample(
            peer, forward_sample, reverse_sample, relay_state=relay_state
        ),
    )


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    relay_session._COORDINATORS.clear()
    relay_session._PEER_EVIDENCE.clear()
    monkeypatch.setattr(connectivity.auth, "_shared_token", TOKEN)
    yield
    relay_session._COORDINATORS.clear()
    relay_session._PEER_EVIDENCE.clear()


def test_each_peer_payload_carries_its_own_route():
    relay_session.register_peer_relay_evidence(
        PEER, capabilities=(CAP,), relay_token=RELAY, hchat_token=TOKEN
    )
    relay = _payload(PEER, "failed", "failed", relay_state="ok")
    direct = _payload(OTHER, "ok", "ok")
    assert relay["route"]["route"] == "exchange_relay"
    assert direct["route"]["route"] == "local_direct"
    assert relay["route"] is not direct["route"]


def test_a_peer_without_the_capability_never_gets_the_relay():
    relay_session.register_peer_relay_evidence(
        PEER, capabilities=(), relay_token=RELAY, hchat_token=TOKEN
    )
    payload = _payload(PEER, "failed", "failed")
    assert payload["route"]["route"] != "exchange_relay"
    assert payload["route"]["reason"] == "relay_protocol_unsupported"


def test_reusing_the_hchat_credential_is_refused_at_the_same_entry():
    relay_session.register_peer_relay_evidence(
        PEER, capabilities=(CAP,), relay_token=TOKEN, hchat_token=TOKEN
    )
    payload = _payload(PEER, "failed", "failed")
    assert payload["route"]["route"] != "exchange_relay"
    assert payload["route"]["reason"] == "relay_token_shared_with_hchat"


def test_the_endpoint_feeds_the_sample_it_took_for_that_peer():
    source = pathlib.Path(connectivity.__file__).read_text(encoding="utf-8")
    assert "route = note_route_sample(peer_id, forward, reverse)" in source
    assert "return summarize(forward, reverse, route=route)" in source

def test_the_provisioned_relay_credential_reaches_the_decision(monkeypatch):
    """The instance relay credential is read from the environment, not assumed."""
    monkeypatch.setenv(relay_session.RELAY_TOKEN_ENV, RELAY)
    relay_session.register_peer_relay_evidence(PEER, capabilities=(CAP,))
    payload = _payload(PEER, "failed", "failed", relay_state="ok")
    assert payload["route"]["route"] == "exchange_relay"


def test_reusing_the_hchat_credential_is_refused_in_the_real_path(monkeypatch):
    """A relay credential equal to the HChat one is refused where it is used."""
    monkeypatch.setenv(relay_session.RELAY_TOKEN_ENV, TOKEN)
    relay_session.register_peer_relay_evidence(PEER, capabilities=(CAP,))
    payload = _payload(PEER, "failed", "failed")
    assert payload["route"]["route"] != "exchange_relay"
    assert payload["route"]["reason"] == "relay_token_shared_with_hchat"

def test_a_peer_that_declares_the_relay_without_a_working_channel_gets_none():
    """Capability and credential are not a channel: no sample, no relay."""
    relay_session.register_peer_relay_evidence(
        PEER, capabilities=(CAP,), relay_token=RELAY, hchat_token=TOKEN
    )
    payload = _payload(PEER, "failed", "failed")
    assert payload["route"]["route"] != "exchange_relay"
    assert payload["route"]["relay_state"] == "unknown"
