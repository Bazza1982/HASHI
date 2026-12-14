"""3A2 wiring: the route decision follows the peer the request names.

The handler that answers a connectivity request now feeds the sample it just
took into the relay coordinator of *that* peer and returns the resulting route
in the same payload. These tests drive that seam with the real observations and
the real projection, plus the admission evidence the coordinator requires.
"""

from __future__ import annotations

import inspect

import pytest

from remote import relay_session
from remote.api import peer_connectivity as connectivity
from remote.relay_session import (
    PROBLEM_RELAY_UNSUPPORTED,
    RELAY_PROTOCOL,
    relay_authorization,
)

PEER = "peer-wired"
OTHER = "peer-without-relay"


def _ok(source: str, target: str) -> dict:
    return connectivity.observation(source, target, "connected")


def _down(source: str, target: str) -> dict:
    return connectivity.observation(source, target, "remote_response_timeout")


def _reset() -> None:
    relay_session._COORDINATORS.clear()
    relay_session._PEER_EVIDENCE.clear()
    connectivity._ROUTE_PROVIDERS.clear()


@pytest.fixture(autouse=True)
def clean_wiring():
    _reset()
    yield
    _reset()


def test_the_handler_feeds_the_peer_the_request_names():
    source = inspect.getsource(connectivity.create_router)
    assert "note_route_sample(peer_id, forward, reverse)" in source
    # The process-wide provider used to answer every peer with one route.
    assert "_route_projection()" not in source


def test_a_healthy_lan_keeps_the_peer_on_its_direct_route():
    route = connectivity.note_route_sample(PEER, _ok(PEER, "local"), _ok("local", PEER))
    assert route["route"] == "local_direct"
    assert route["reason"] == "lan_direct_ok"


def test_without_advertised_capability_the_peer_never_gets_the_relay():
    decision = relay_session.observe_peer(PEER, lan_state="unavailable")
    assert decision["route"] != "exchange_relay"
    assert PROBLEM_RELAY_UNSUPPORTED in decision["problems"]
    assert decision["reason"] == PROBLEM_RELAY_UNSUPPORTED


def test_without_an_independent_credential_the_peer_never_gets_the_relay():
    relay_session.register_peer_relay_evidence(
        PEER, capabilities=(RELAY_PROTOCOL,), relay_token="same", hchat_token="same",
    )
    decision = relay_session.observe_peer(PEER, lan_state="unavailable")
    assert decision["route"] != "exchange_relay"
    assert decision["problems"], "a shared credential has to surface as a problem"

    relay_session.register_peer_relay_evidence(
        PEER, capabilities=(RELAY_PROTOCOL,), relay_token="", hchat_token="chat",
    )
    decision = relay_session.observe_peer(PEER, lan_state="unavailable")
    assert decision["route"] != "exchange_relay"
    assert relay_authorization("", "chat") in decision["problems"]


def test_a_peer_that_advertised_the_relay_falls_back_to_it_when_the_lan_drops():
    relay_session.register_peer_relay_evidence(
        PEER,
        capabilities=(RELAY_PROTOCOL,),
        relay_token="relay-secret",
        hchat_token="chat-secret",
    )
    # Capability and a credential are not a working relay: without a channel
    # health sample the fallback must not happen, whatever the peer advertises.
    blind = connectivity.note_route_sample(
        PEER, _down(PEER, "local"), _down("local", PEER)
    )
    assert blind["route"] != "exchange_relay"
    assert relay_session.peer_route(PEER)["relay_state"] == "unknown"

    route = connectivity.note_route_sample(
        PEER, _down(PEER, "local"), _down("local", PEER), relay_state="ok"
    )
    assert route["route"] == "exchange_relay"
    assert route["reason"] == "lan_unavailable_relay_fallback"


def test_two_peers_of_one_instance_keep_independent_routes():
    relay_session.register_peer_relay_evidence(
        PEER,
        capabilities=(RELAY_PROTOCOL,),
        relay_token="relay-secret",
        hchat_token="chat-secret",
    )
    wired = connectivity.note_route_sample(
        PEER, _down(PEER, "local"), _down("local", PEER), relay_state="ok"
    )
    plain = connectivity.note_route_sample(
        OTHER, _ok(OTHER, "local"), _ok("local", OTHER),
    )
    assert wired["route"] == "exchange_relay"
    assert plain["route"] == "local_direct"
    # The projection answers for the peer it was asked about, never for a
    # sibling that happened to sample last.
    assert connectivity._route_projection(PEER)["route"] == "exchange_relay"
    assert connectivity._route_projection(OTHER)["route"] == "local_direct"
    assert connectivity._route_projection("peer-never-seen") is None


def test_a_registerd_provider_only_answers_for_its_own_peer():
    connectivity.register_route_provider(PEER, lambda: {"route": "local_direct"})
    assert connectivity._route_projection(PEER) == {"route": "local_direct"}
    assert connectivity._route_projection(OTHER) is None


def test_an_undeclared_relay_channel_never_selects_the_relay():
    relay_session.register_peer_relay_evidence(
        PEER,
        capabilities=(RELAY_PROTOCOL,),
        relay_token="relay-secret",
        hchat_token="chat-secret",
    )
    route = connectivity.note_route_sample(
        PEER, _down(PEER, "local"), _down("local", PEER)
    )
    assert route["route"] == "none"
    assert relay_session.peer_route(PEER)["relay_state"] == "unknown"
    assert route["reason"] != "lan_unavailable_relay_fallback"


def test_a_healthy_relay_channel_is_what_selects_the_relay():
    relay_session.register_peer_relay_evidence(
        PEER,
        capabilities=(RELAY_PROTOCOL,),
        relay_token="relay-secret",
        hchat_token="chat-secret",
    )
    route = connectivity.note_route_sample(
        PEER, _down(PEER, "local"), _down("local", PEER), relay_state="ok"
    )
    assert route["route"] == "exchange_relay"
    assert relay_session.peer_route(PEER)["relay_state"] == "ok"


def test_an_unknown_relay_never_overrides_a_healthy_lan():
    relay_session.register_peer_relay_evidence(
        PEER,
        capabilities=(RELAY_PROTOCOL,),
        relay_token="relay-secret",
        hchat_token="chat-secret",
    )
    route = connectivity.note_route_sample(PEER, _ok(PEER, "local"), _ok("local", PEER))
    assert route["route"] == "local_direct"
    assert relay_session.peer_route(PEER)["relay_state"] == "unknown"
