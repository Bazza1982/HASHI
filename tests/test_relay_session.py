"""Cross-device 3A2: the route a Remote session holds, and what it shows."""

import pytest

from remote import relay_route, relay_session
from remote.relay_session import (
    PROBLEM_RELAY_TOKEN_REQUIRED,
    PROBLEM_RELAY_TOKEN_SHARED,
    PROBLEM_RELAY_UNSUPPORTED,
    RELAY_PROTOCOL,
    RouteCoordinator,
    capability_advertised,
    relay_authorization,
)


def coordinator(**kwargs):
    ticks = [1000.0]

    def clock():
        ticks[0] += 1.0
        return ticks[0]

    return RouteCoordinator(clock=clock, **kwargs)


RELAY_EVIDENCE = {
    "capabilities": (RELAY_PROTOCOL,),
    "relay_token": "relay-secret",
    "hchat_token": "hchat-secret",
}


def observe(route, **kwargs):
    """Sample a peer that advertised the relay and owns a separate credential."""
    for key, value in RELAY_EVIDENCE.items():
        kwargs.setdefault(key, value)
    return route.observe(**kwargs)


def test_a_healthy_lan_keeps_the_session_direct():
    route = coordinator()
    decision = observe(route, lan_state="ok", relay_state="ok")
    assert decision["route"] == relay_route.DIRECT
    assert decision["reason"] == relay_route.REASON_DIRECT_OK
    assert decision["problems"] == []


def test_a_lan_outage_falls_back_to_the_relay_at_once():
    route = coordinator()
    decision = observe(route, lan_state="unavailable", relay_state="ok")
    assert decision["route"] == relay_route.RELAY
    assert decision["reason"] == relay_route.REASON_RELAY_FALLBACK


def test_neither_path_answers_no_route():
    route = coordinator()
    decision = observe(route, lan_state="unavailable", relay_state="unavailable")
    assert decision["route"] == relay_route.NO_ROUTE
    assert decision["reason"] == relay_route.REASON_NO_PATH


def test_the_switch_back_waits_for_the_second_health_sample():
    route = coordinator()
    observe(route, lan_state="unavailable", relay_state="ok")
    first = observe(route, lan_state="ok", relay_state="ok")
    assert first["route"] == relay_route.RELAY
    assert first["switch_back_pending"] is True
    assert first["samples_remaining"] == 1
    second = observe(route, lan_state="ok", relay_state="ok")
    assert second["route"] == relay_route.DIRECT
    assert second["reason"] == relay_route.REASON_SWITCH_BACK


def test_a_dead_relay_hands_the_session_back_at_once():
    route = coordinator()
    observe(route, lan_state="unavailable", relay_state="ok")
    observe(route, lan_state="ok", relay_state="ok")          # streak 1, still held
    decision = observe(route, lan_state="ok", relay_state="unavailable")
    assert decision["route"] == relay_route.DIRECT
    assert decision["reason"] == relay_route.REASON_SWITCH_BACK


def test_an_unsupported_relay_never_carries_a_session():
    route = coordinator()
    decision = observe(route, lan_state="unavailable", relay_state="ok", capabilities=())
    assert decision["route"] == relay_route.NO_ROUTE
    assert decision["reason"] == PROBLEM_RELAY_UNSUPPORTED
    assert decision["problems"] == [PROBLEM_RELAY_UNSUPPORTED]


def test_the_capability_must_be_named_exactly():
    assert capability_advertised([RELAY_PROTOCOL]) is True
    assert capability_advertised({RELAY_PROTOCOL: 1}) is True
    assert capability_advertised([RELAY_PROTOCOL.upper()]) is False
    assert capability_advertised(RELAY_PROTOCOL) is False
    assert capability_advertised(["authorized_routes_v1"]) is False


def test_a_missing_relay_token_is_refused():
    assert relay_authorization("", "chat") == PROBLEM_RELAY_TOKEN_REQUIRED
    assert relay_authorization(None, None) == PROBLEM_RELAY_TOKEN_REQUIRED


def test_a_relay_token_that_is_the_chat_token_is_refused():
    assert relay_authorization("same", "same") == PROBLEM_RELAY_TOKEN_SHARED
    assert relay_authorization("relay-token", "chat-token") is None


def test_a_full_relay_reports_the_session_budget():
    route = coordinator()
    decision = observe(route,
        lan_state="unavailable", relay_state="ok", sessions=relay_route.MAX_RELAY_SESSIONS
    )
    assert decision["route"] == relay_route.NO_ROUTE
    assert decision["reason"] == relay_route.REASON_RELAY_SESSIONS


def test_an_oversized_frame_reports_the_frame_budget():
    route = coordinator()
    decision = observe(route,
        lan_state="unavailable", relay_state="ok",
        frame_bytes=relay_route.MAX_RELAY_FRAME_BYTES + 1,
    )
    assert decision["reason"] == relay_route.REASON_RELAY_FRAME


def test_a_crowded_backlog_reports_the_backlog_budget():
    route = coordinator()
    decision = observe(route,
        lan_state="unavailable", relay_state="ok", queued=relay_route.MAX_RELAY_QUEUE + 1
    )
    assert decision["reason"] == relay_route.REASON_RELAY_BACKLOG


def test_the_projection_carries_the_route_the_reason_and_the_budget():
    route = coordinator()
    observe(route, lan_state="unavailable", relay_state="ok", sessions=3)
    view = route.projection()
    assert view["route"] == relay_route.RELAY
    assert view["protocol"] == RELAY_PROTOCOL
    assert view["reason"] == relay_route.REASON_RELAY_FALLBACK
    assert view["quality"] == "nominal"
    assert view["switches"] == 1
    assert view["relay"]["sessions"] == 3
    assert view["relay"]["session_budget"] == relay_route.MAX_RELAY_SESSIONS
    assert view["relay"]["frame_budget"] == relay_route.MAX_RELAY_FRAME_BYTES
    assert view["relay"]["queue_budget"] == relay_route.MAX_RELAY_QUEUE


def test_a_disconnect_degrades_the_session_and_reconnect_clears_it():
    route = coordinator()
    observe(route, lan_state="ok", relay_state="ok")
    observe(route, lan_state="ok", relay_state="ok")           # streak 2
    route.note_disconnect("socket")
    view = route.projection()
    assert view["quality"] == "degraded"
    assert view["disconnects"] == 1
    assert view["reason"] == "disconnected:socket"
    route.note_reconnect()
    assert route.projection()["quality"] == "nominal"


def test_a_disconnect_restarts_the_switch_back_streak():
    route = coordinator()
    observe(route, lan_state="unavailable", relay_state="ok")
    observe(route, lan_state="ok", relay_state="ok")           # streak 1
    route.note_disconnect("socket")
    after = observe(route, lan_state="ok", relay_state="ok")   # streak restarts at 1
    assert after["route"] == relay_route.RELAY
    assert after["switch_back_pending"] is True


def test_the_projection_merges_into_the_peer_summary():
    route = coordinator()
    observe(route, lan_state="ok", relay_state="ok")
    merged = route.attach({"status": "verified", "forward": {"state": "ok"}})
    assert merged["status"] == "verified"
    assert merged["forward"] == {"state": "ok"}
    assert merged["route"]["route"] == relay_route.DIRECT
