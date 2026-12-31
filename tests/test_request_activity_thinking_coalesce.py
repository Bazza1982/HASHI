"""Reasoning deltas fold into their block instead of filling the event ring.

The Workbench Connector appends ``raw_delta`` once per unseen event, so these
cases also pin the delivery contract: a block a frontend has already read is
never rewritten.
"""

from __future__ import annotations

from types import SimpleNamespace

from orchestrator.frontend_projection import project_ephemeral_feed
from orchestrator.request_activity import RequestActivityStore

THINKING = "thinking"


def _store(max_events: int = 256) -> RequestActivityStore:
    store = RequestActivityStore(max_requests=8, max_events_per_request=max_events)
    store.presentation_settings = lambda: {"think": True}
    return store


def _thinking(delta: str, *, event_id: str = "", summary: str | None = None):
    return SimpleNamespace(
        kind=THINKING,
        summary=delta[:400] if summary is None else summary,
        raw_delta=delta,
        event_id=event_id,
    )


def _thinking_events(payload) -> list:
    return [
        event
        for event in payload["events"]
        if event.get("presentation_channel") == "thinking"
    ]


def test_a_token_per_event_does_not_evict_the_start_of_the_reasoning() -> None:
    store = _store()
    store.start("req-tokens", source="api", created_at=1.0)
    tokens = [f"w{index % 10}" for index in range(720)]
    for token in tokens:
        assert store.publish_stream("req-tokens", _thinking(token)) is True

    payload = store.poll("req-tokens")
    events = _thinking_events(payload)
    assert len(events) < 20, "720 reasoning tokens must not occupy the 256-event ring"
    text = "".join(event["raw_delta"] for event in events)
    assert text == "".join(tokens)
    assert text.startswith("w0w1w2"), "the bubble must not open mid-sentence"


def test_a_block_beyond_the_fold_limit_starts_a_new_event() -> None:
    store = _store()
    store.start("req-long", source="api", created_at=1.0)
    tokens = ["quartet"] * 2500
    for token in tokens:
        store.publish_stream("req-long", _thinking(token))

    events = _thinking_events(store.poll("req-long"))
    assert len(events) >= 3
    assert all(len(event["raw_delta"]) <= 8_000 for event in events)
    assert "".join(event["raw_delta"] for event in events) == "".join(tokens)


def test_an_interleaved_event_keeps_the_two_reasoning_blocks_apart() -> None:
    store = _store()
    store.start("req-split", source="api", created_at=1.0)
    store.publish_stream("req-split", _thinking("alpha"))
    store.publish_stream(
        "req-split", SimpleNamespace(kind="progress", summary="note", raw_delta="")
    )
    store.publish_stream("req-split", _thinking("beta"))

    events = _thinking_events(store.poll("req-split"))
    assert [event["raw_delta"] for event in events] == ["alpha", "beta"]
    assert events[0]["block_id"] != events[1]["block_id"]


def test_a_fold_never_rewrites_a_block_a_frontend_already_read() -> None:
    store = _store()
    store.start("req-live", source="api", created_at=1.0)
    store.publish_stream("req-live", _thinking("abc"))
    seen = store.poll("req-live")
    cursor = seen["latest_sequence"]
    for token in ("def", "ghi"):
        store.publish_stream("req-live", _thinking(token))

    later = store.poll("req-live", after_sequence=cursor)
    assert [event["raw_delta"] for event in _thinking_events(later)] == ["defghi"]
    # The already-delivered event is untouched and the tail still arrives once.
    fresh = _thinking_events(store.poll("req-live"))
    assert [event["raw_delta"] for event in fresh] == ["abc", "defghi"]
    combined = "".join(event["raw_delta"] for event in _thinking_events(seen) + _thinking_events(later))
    assert combined == "abcdefghi"


def test_keyed_events_are_never_folded_away() -> None:
    store = _store()
    store.start("req-keyed", source="api", created_at=1.0)
    store.publish_stream("req-keyed", _thinking("one", event_id="k1"))
    store.publish_stream("req-keyed", _thinking("two", event_id="k2"))

    events = _thinking_events(store.poll("req-keyed"))
    assert [event["raw_delta"] for event in events] == ["one", "two"]


def test_a_fold_updates_the_block_summary_timestamp_and_sequence() -> None:
    store = _store()
    store.start("req-meta", source="api", created_at=1.0)
    store.publish_stream(
        "req-meta",
        SimpleNamespace(kind=THINKING, summary="first", raw_delta="first", event_id="", timestamp=5.0),
    )
    store.publish_stream(
        "req-meta",
        SimpleNamespace(kind=THINKING, summary="second", raw_delta="second", event_id="", timestamp=6.0),
    )

    payload = store.poll("req-meta")
    events = _thinking_events(payload)
    assert len(events) == 1
    assert events[0]["summary"] == "firstsecond"
    assert events[0]["timestamp"] == 6.0
    assert payload["latest_sequence"] == events[0]["sequence"]


def test_other_channels_and_the_event_cap_are_unchanged() -> None:
    store = _store(max_events=32)
    store.start("req-mixed", source="api", created_at=1.0)
    for index in range(40):
        store.publish_stream(
            "req-mixed", SimpleNamespace(kind="progress", summary=f"step {index}", raw_delta="")
        )

    payload = store.poll("req-mixed")
    progress = [event for event in payload["events"] if event["kind"] == "progress"]
    assert len(progress) == 32
    assert [event["summary"] for event in progress] == [
        f"step {index}" for index in range(8, 40)
    ]


def test_a_fold_at_capacity_does_not_evict_an_event() -> None:
    """A merged delta never grows the ring, so nothing may be evicted for it."""

    store = _store(max_events=8)
    store.start("req-capacity", source="api", created_at=1.0)
    for index in range(store.max_events_per_request - 2):
        store.publish_stream(
            "req-capacity",
            SimpleNamespace(kind="progress", summary=f"step {index}", raw_delta=""),
        )
    # One event short of the cap: the first delta fills the ring exactly.
    store.publish_stream("req-capacity", _thinking("abc"))

    # The next delta folds into that block instead of opening an event, so the
    # ring must stay full instead of evicting its oldest entry.
    store.publish_stream("req-capacity", _thinking("def"))
    payload = store.poll("req-capacity")

    assert len(payload["events"]) == store.max_events_per_request
    assert payload["events"][0]["sequence"] == 1
    assert payload["replay_complete"] is True
    assert "".join(event["raw_delta"] for event in _thinking_events(payload)) == "abcdef"


def test_an_unkeyed_delta_never_rewrites_a_keyed_event() -> None:
    """Only the incoming id was checked; a keyed event could absorb a plain one."""

    store = _store()
    store.start("req-keyed-first", source="api", created_at=1.0)
    store.publish_stream("req-keyed-first", _thinking("alpha", event_id="k1"))
    store.publish_stream("req-keyed-first", _thinking("beta"))

    events = _thinking_events(store.poll("req-keyed-first"))
    assert [event["raw_delta"] for event in events] == ["alpha", "beta"]
    assert [event.get("event_id") for event in events] == ["k1", ""]


def test_a_summary_only_block_keeps_both_parts_in_one_poll() -> None:
    """A delta must not replace the summary of the block before it (PIT-06)."""

    store = _store()
    store.start("req-summary", source="api", created_at=1.0)
    # A provider summary carries its text in ``summary`` only.
    store.publish_stream("req-summary", _thinking("", summary="provider summary"))
    store.publish_stream("req-summary", _thinking("provider text"))

    payload = store.poll("req-summary", after_sequence=0)
    texts = [
        event.get("raw_delta") or event.get("body") or event.get("summary")
        for event in _thinking_events(payload)
    ]
    assert texts == ["provider summary", "provider text"]

    feed = project_ephemeral_feed("ses-summary", payload, request_id="req-summary")
    bodies = [
        block.get("text")
        for event in feed["ephemeral_events"]
        for block in event["content_blocks"]
    ]
    assert "provider summary" in bodies
    assert "provider text" in bodies


def test_a_failed_fold_trims_inside_the_lock(monkeypatch) -> None:
    """Trimming after the lock is released exposes an over-capacity ring."""

    store = _store(max_events=32)
    store.start("req-lock", source="api", created_at=1.0)
    for index in range(store.max_events_per_request - 2):
        store.publish_stream(
            "req-lock",
            SimpleNamespace(kind="progress", summary=f"step {index}", raw_delta=""),
        )
    store.publish_stream("req-lock", _thinking("alpha"))
    assert len(store.poll("req-lock")["events"]) == store.max_events_per_request
    assert hasattr(store._lock, "_is_owned")

    owned: list[bool] = []
    original_trim = store._trim_events_unlocked

    def trim(record):
        owned.append(bool(store._lock._is_owned()))
        return original_trim(record)

    def boom(*args, **kwargs):
        raise RuntimeError("projection failed")

    monkeypatch.setattr(store, "_trim_events_unlocked", trim)
    monkeypatch.setattr(store, "_fold_thinking_unlocked", boom)

    assert store.publish_stream("req-lock", _thinking("beta")) is False
    assert owned, "the failed fold still has to restore the ring"
    assert all(owned), owned
    payload = store.poll("req-lock", after_sequence=0)
    assert len(payload["events"]) == store.max_events_per_request
    # Exactly one eviction: the staged delta is trimmed inside the lock, and the
    # reader never observes the over-capacity ring in between.
    assert payload["earliest_available_sequence"] == 2
    assert payload["latest_sequence"] == 33
    assert payload["replay_complete"] is False


def test_a_failing_display_settings_read_never_stages_an_over_capacity_ring(
    monkeypatch,
) -> None:
    """The display switches are resolved before the event is staged.

    That read can raise, and a raise unwinds out of the lock: anything already
    staged would be trimmed only after the lock is taken again, so a concurrent
    poll would observe an over-capacity ring (and a replay gap on the next one).
    """

    store = _store(max_events=32)
    store.start("req-settings", source="api", created_at=1.0)
    for index in range(store.max_events_per_request - 1):
        store.publish_stream(
            "req-settings",
            SimpleNamespace(kind="progress", summary=f"step {index}", raw_delta=""),
        )
    store.publish_stream("req-settings", _thinking("alpha"))
    before = store.poll("req-settings", after_sequence=0)
    assert len(before["events"]) == store.max_events_per_request

    observed: list[tuple[int, bool]] = []
    original_settings = store._settings_for_request_unlocked

    def settings(request_id):
        if observed:
            return original_settings(request_id)
        record = store._requests.get(str(request_id or ""))
        observed.append(
            (len(record["events"]) if record else -1, bool(store._lock._is_owned()))
        )
        raise RuntimeError("display settings failed")

    monkeypatch.setattr(store, "_settings_for_request_unlocked", settings)

    assert store.publish_stream("req-settings", _thinking("beta")) is False
    assert observed, "the settings read has to be exercised"
    assert all(size <= store.max_events_per_request for size, _ in observed), observed
    assert all(owned for _, owned in observed), observed

    after = store.poll("req-settings", after_sequence=0)
    # Nothing was staged, so the ring the next poll reads is the one it read
    # before the failure: same capacity, same window, same replay verdict.
    assert len(after["events"]) == store.max_events_per_request
    assert after["earliest_available_sequence"] == before["earliest_available_sequence"]
    assert after["latest_sequence"] == before["latest_sequence"]
    assert after["replay_complete"] == before["replay_complete"]


def _grok_adapter(tmp_path):
    from adapters.grok_cli import GrokCLIAdapter

    return GrokCLIAdapter(
        SimpleNamespace(
            name="test",
            model="grok-4.5",
            workspace_dir=tmp_path,
            system_md=None,
            extra={},
            resolve_access_root=lambda: tmp_path,
        ),
        SimpleNamespace(grok_cmd="grok"),
    )


def test_a_grok_thought_block_never_opens_on_blank_lines_across_polls(tmp_path) -> None:
    """The block's lead-in ``\\n\\n`` must not render as an empty "💭" bubble.

    Grok's provider delta is forwarded verbatim, so the blank lines reach the
    Workbench-facing projection.  The first poll after them carries no thinking
    event at all; the next delta opens the block without them, and a paragraph
    break inside the block stays exactly as it arrived.
    """

    adapter = _grok_adapter(tmp_path)
    store = _store()
    store.start("req-grok", source="api", created_at=1.0)

    def deliver(payload: dict) -> None:
        event = adapter._stream_event_from_grok_event(payload)
        assert event is not None
        store.publish_stream("req-grok", event)

    deliver({"type": "thought", "data": "\n\n"})
    first = store.poll("req-grok")
    assert _thinking_events(first) == [], "blank lines alone must not open a bubble"
    cursor = first["latest_sequence"]

    deliver({"type": "thought", "data": "Check part one."})
    second = store.poll("req-grok", after_sequence=cursor)
    assert [event["raw_delta"] for event in _thinking_events(second)] == ["Check part one."]
    cursor = second["latest_sequence"]

    deliver({"type": "thought", "data": "\n\nSecond paragraph."})
    third = store.poll("req-grok", after_sequence=cursor)
    assert [event["raw_delta"] for event in _thinking_events(third)] == ["\n\nSecond paragraph."]
    assert _thinking_events(third)[0]["block_id"] == _thinking_events(second)[0]["block_id"]
    cursor = third["latest_sequence"]

    # A later block opens the same way: only its own lead-in blank lines go.
    store.publish_stream(
        "req-grok", SimpleNamespace(kind="progress", summary="working", raw_delta="")
    )
    cursor = store.poll("req-grok")["latest_sequence"]
    deliver({"type": "thought", "data": "\r\n\r\nCheck part two."})
    fourth = store.poll("req-grok", after_sequence=cursor)
    assert [event["raw_delta"] for event in _thinking_events(fourth)] == ["Check part two."]