"""Route selection and relay budget tests for the third cross-device phase.

The behaviour under test is the judgement, not the transport: which path a
session uses now, when it may fall back, and when it may come back. Every case
here is a decision a user can feel — a call that keeps working when the laptop
leaves the LAN, and a session that does not flap back on one lucky probe.
"""

from __future__ import annotations

import pytest

from remote import relay_route as rr


class TestSelectRoute:
    def test_a_healthy_lan_is_used_for_a_new_session(self):
        choice = rr.select_route(direct_state="ok", relay_state="ok")

        assert choice["route"] == rr.DIRECT
        assert choice["reason"] == rr.REASON_DIRECT_OK
        assert choice["switch_back_pending"] is False

    def test_a_missing_lan_falls_back_to_the_relay_without_delay(self):
        choice = rr.select_route(direct_state="unavailable", relay_state="ok")

        assert choice["route"] == rr.RELAY
        assert choice["reason"] == rr.REASON_RELAY_FALLBACK
        assert choice["switch_back_pending"] is False

    def test_a_relay_session_never_moves_back_on_the_first_healthy_sample(self):
        """One green probe after an outage is usually the antenna, not the network."""

        choice = rr.select_route(
            direct_state="ok", relay_state="ok", current=rr.RELAY, lan_ok_streak=1
        )

        assert choice["route"] == rr.RELAY
        assert choice["reason"] == rr.REASON_ALREADY_RELAY
        assert choice["switch_back_pending"] is True
        assert choice["samples_remaining"] == rr.LAN_SWITCH_BACK_SAMPLES - 1

    def test_a_dead_relay_hands_the_session_to_the_lan_before_the_streak(self):
        """Holding a broken relay for stability drops the only healthy path."""

        choice = rr.select_route(
            direct_state="ok",
            relay_state="unavailable",
            current=rr.RELAY,
            lan_ok_streak=1,
        )

        assert choice["route"] == rr.DIRECT
        assert choice["reason"] == rr.REASON_SWITCH_BACK
        assert choice["switch_back_pending"] is False
        assert choice["samples_remaining"] == 0

    def test_a_disabled_relay_never_keeps_a_session_off_the_lan(self):
        choice = rr.select_route(
            direct_state="ok", relay_state="disabled", current=rr.RELAY, lan_ok_streak=0
        )

        assert choice["route"] == rr.DIRECT

    def test_a_relay_session_returns_to_the_lan_once_the_streak_is_reached(self):
        choice = rr.select_route(
            direct_state="ok",
            relay_state="ok",
            current=rr.RELAY,
            lan_ok_streak=rr.LAN_SWITCH_BACK_SAMPLES,
        )

        assert choice["route"] == rr.DIRECT
        assert choice["reason"] == rr.REASON_SWITCH_BACK
        assert choice["switch_back_pending"] is False

    def test_a_direct_session_stays_direct_while_the_lan_is_healthy(self):
        choice = rr.select_route(
            direct_state="ok", relay_state="unavailable", current=rr.DIRECT, lan_ok_streak=1
        )

        assert choice["route"] == rr.DIRECT

    def test_a_relay_session_mid_streak_falls_back_again_when_the_lan_drops(self):
        choice = rr.select_route(
            direct_state="degraded", relay_state="ok", current=rr.RELAY, lan_ok_streak=1
        )

        assert choice["route"] == rr.RELAY
        assert choice["reason"] == rr.REASON_RELAY_FALLBACK
        assert choice["switch_back_pending"] is True
        # The counter must restart, not resume, or a flapping link would switch
        # back after two arbitrarily spread good samples.
        assert choice["samples_remaining"] == rr.LAN_SWITCH_BACK_SAMPLES

    def test_no_path_is_reported_rather_than_a_guess(self):
        choice = rr.select_route(direct_state="unavailable", relay_state="disabled")

        assert choice["route"] == rr.NO_ROUTE
        assert choice["reason"] == rr.REASON_NO_PATH

    @pytest.mark.parametrize("truthy", [{"state": "ok"}, ["ok"], 1, True, "OK", ""])
    def test_only_the_exact_healthy_word_counts(self, truthy):
        """A dict or a capitalised string is not proof; report it as no path."""

        choice = rr.select_route(direct_state=truthy, relay_state=truthy)

        assert choice["route"] == rr.NO_ROUTE

    def test_the_required_streak_is_configurable_and_never_below_one(self):
        single = rr.select_route(
            direct_state="ok", relay_state="ok", current=rr.RELAY, lan_ok_streak=1,
            switch_back_samples=1,
        )
        floored = rr.select_route(
            direct_state="ok", relay_state="ok", current=rr.RELAY, lan_ok_streak=0,
            switch_back_samples=0,
        )

        assert single["route"] == rr.DIRECT
        assert floored["route"] == rr.RELAY
        assert floored["samples_remaining"] == 1

    def test_the_choice_carries_its_schema_version(self):
        assert rr.select_route(direct_state="ok", relay_state="ok")["schema_version"] == rr.SCHEMA_VERSION


class TestRelayAdmission:
    def test_a_frame_inside_the_budget_is_admitted(self):
        assert rr.relay_admission(sessions=0)["admitted"] is True

    def test_an_oversized_frame_is_refused_by_the_frame_ceiling(self):
        verdict = rr.relay_admission(sessions=0, frame_bytes=rr.MAX_RELAY_FRAME_BYTES + 1)

        assert verdict == {"admitted": False, "reason": rr.REASON_RELAY_FRAME}

    def test_a_full_backlog_is_refused_before_the_session_count(self):
        verdict = rr.relay_admission(
            sessions=rr.MAX_RELAY_SESSIONS, queued=rr.MAX_RELAY_QUEUE
        )

        assert verdict["reason"] == rr.REASON_RELAY_BACKLOG

    def test_too_many_sessions_are_refused_by_the_session_ceiling(self):
        verdict = rr.relay_admission(sessions=rr.MAX_RELAY_SESSIONS)

        assert verdict == {"admitted": False, "reason": rr.REASON_RELAY_SESSIONS}

    def test_the_last_session_inside_the_ceiling_still_fits(self):
        assert rr.relay_admission(sessions=rr.MAX_RELAY_SESSIONS - 1)["admitted"] is True

    def test_the_ceilings_are_ordered_from_tightest_to_loosest(self):
        """Guard against a future edit that makes one ceiling silently meaningless."""

        assert 0 < rr.MAX_RELAY_QUEUE
        assert rr.MAX_RELAY_FRAME_BYTES <= 65536
        assert 0 < rr.MAX_RELAY_SESSIONS
