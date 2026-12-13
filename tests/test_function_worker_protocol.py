from __future__ import annotations

import asyncio
import multiprocessing
import threading
import time

import pytest

from orchestrator.function_worker_protocol import (
    FUNCTION_WORKER_PROTOCOL_VERSION,
    IPC_MUX_MAX_CONNECTIONS_PER_BUCKET,
    MAX_FRAME_BYTES,
    FunctionWorkerProtocolError,
    FunctionWorkerRemoteError,
    JsonConnectionPeer,
    _READ_MULTIPLEXER,
    decode_envelope,
    encode_envelope,
    json_value,
)


def _request(**overrides):
    value = {
        "version": FUNCTION_WORKER_PROTOCOL_VERSION,
        "kind": "request",
        "id": "req-1",
        "method": "echo",
        "params": {"value": 42},
    }
    value.update(overrides)
    return value


def test_protocol_round_trip_is_strict_json_not_pickle():
    encoded = encode_envelope(_request())

    assert encoded.startswith(b"{")
    assert decode_envelope(encoded) == _request()
    assert json_value((1, 2)) == [1, 2]


@pytest.mark.parametrize(
    "envelope",
    [
        _request(version="1"),
        _request(version=True),
        _request(params=[]),
        _request(extra="not-negotiated"),
        {
            "version": FUNCTION_WORKER_PROTOCOL_VERSION,
            "kind": "response",
            "id": "req-1",
            "ok": True,
        },
        {
            "version": FUNCTION_WORKER_PROTOCOL_VERSION,
            "kind": "response",
            "id": "req-1",
            "ok": False,
            "result": None,
            "error": {"type": "Failure", "message": "bad"},
        },
    ],
)
def test_protocol_rejects_ambiguous_or_unnegotiated_frames(envelope):
    with pytest.raises(FunctionWorkerProtocolError):
        encode_envelope(envelope)


def test_protocol_rejects_invalid_utf8_and_oversize_frames():
    with pytest.raises(FunctionWorkerProtocolError, match="UTF-8 JSON"):
        decode_envelope(b"\xff")
    with pytest.raises(FunctionWorkerProtocolError, match="exceeds"):
        decode_envelope(b"x" * (MAX_FRAME_BYTES + 1))


@pytest.mark.asyncio
async def test_bidirectional_peer_returns_results_and_typed_remote_errors():
    left_connection, right_connection = multiprocessing.Pipe(duplex=True)

    async def handle(method, params):
        if method == "fail":
            raise ValueError("rejected by worker")
        return {"method": method, "value": params["value"]}

    left = JsonConnectionPeer(left_connection, label="core")
    right = JsonConnectionPeer(
        right_connection,
        label="worker",
        request_handler=handle,
    )
    left.start()
    right.start()
    try:
        assert await left.request("echo", {"value": 7}) == {
            "method": "echo",
            "value": 7,
        }
        with pytest.raises(FunctionWorkerRemoteError, match="ValueError"):
            await left.request("fail", {"value": 0})
    finally:
        await asyncio.gather(left.close(), right.close())


@pytest.mark.asyncio
async def test_many_concurrent_pipes_do_not_starve_threadpool_or_spin_cpu():
    """48 pairs (96 real pipes) exceed both the 32-thread executor cap and the 60-handle bucket cap."""
    pair_count = 48
    assert pair_count >= 40
    assert pair_count * 2 > IPC_MUX_MAX_CONNECTIONS_PER_BUCKET

    async def handle(method, params):
        return {"method": method, "index": params["index"]}

    left_peers: list[JsonConnectionPeer] = []
    right_peers: list[JsonConnectionPeer] = []
    for index in range(pair_count):
        left_conn, right_conn = multiprocessing.Pipe(duplex=True)
        left = JsonConnectionPeer(left_conn, label=f"core-{index}")
        right = JsonConnectionPeer(
            right_conn,
            label=f"worker-{index}",
            request_handler=handle,
        )
        left.start()
        right.start()
        left_peers.append(left)
        right_peers.append(right)

    try:
        # Let all reader tasks register and arm in the multiplexer.
        await asyncio.sleep(0.05)

        mux_threads = [
            t for t in threading.enumerate() if t.name.startswith("worker-ipc-mux-")
        ]
        # 96 connections at 60/bucket => exactly 2 daemon multiplexer threads.
        assert len(mux_threads) == 2

        # Prove default ThreadPoolExecutor is completely unstarved.
        t0 = time.perf_counter()
        probe = await asyncio.to_thread(lambda: "ok")
        probe_elapsed = time.perf_counter() - t0
        assert probe == "ok"
        assert probe_elapsed < 0.1, f"default threadpool starved: {probe_elapsed:.3f}s"

        # Send & receive across all 48 pairs concurrently.
        results = await asyncio.gather(
            *(
                left_peers[i].request("ping", {"index": i}, timeout=5.0)
                for i in range(pair_count)
            )
        )
        assert results == [{"method": "ping", "index": i} for i in range(pair_count)]

        # Measure idle CPU over a 1.5s window with all 96 pipes open.
        cpu_start = time.process_time()
        await asyncio.sleep(1.5)
        cpu_used = time.process_time() - cpu_start
        assert cpu_used < 0.2, f"excessive idle CPU usage: {cpu_used:.3f}s"
    finally:
        await asyncio.gather(
            *(peer.close() for peer in (*left_peers, *right_peers))
        )

    leaked = [t for t in threading.enumerate() if t.name.startswith("worker-ipc-mux-")]
    assert leaked == []
    assert _READ_MULTIPLEXER._buckets == []


@pytest.mark.asyncio
async def test_remote_pipe_close_wakes_reader_and_cleans_up_bucket():
    left_conn, right_conn = multiprocessing.Pipe(duplex=True)
    left = JsonConnectionPeer(left_conn, label="core-eof")
    left.start()
    try:
        await asyncio.sleep(0.02)
        right_conn.close()
        await asyncio.wait_for(left.wait_closed(), timeout=1.0)
        assert left.is_closed
    finally:
        await left.close()

    leaked = [t for t in threading.enumerate() if t.name.startswith("worker-ipc-mux-")]
    assert leaked == []


@pytest.mark.asyncio
async def test_mock_non_os_connection_uses_poll_fallback_cleanly():
    class _FakeConnection:
        def __init__(self) -> None:
            self.inbox: list[bytes] = []
            self.sent: list[bytes] = []
            self.closed = False

        def poll(self, timeout: float = 0.0) -> bool:
            if self.inbox:
                return True
            time.sleep(min(timeout, 0.01))
            return bool(self.inbox)

        def recv_bytes(self, _maxlength: int = MAX_FRAME_BYTES) -> bytes:
            if not self.inbox:
                raise EOFError("closed")
            return self.inbox.pop(0)

        def send_bytes(self, payload: bytes) -> None:
            self.sent.append(payload)

        def close(self) -> None:
            self.closed = True

    conn = _FakeConnection()
    received_events: list[tuple[str, dict]] = []
    got_event = asyncio.Event()

    def on_event(name: str, payload: dict) -> None:
        received_events.append((name, payload))
        got_event.set()

    peer = JsonConnectionPeer(conn, label="mock-peer", event_handler=on_event)
    peer.start()
    try:
        conn.inbox.append(
            encode_envelope(
                {
                    "version": FUNCTION_WORKER_PROTOCOL_VERSION,
                    "kind": "event",
                    "event": "hello",
                    "payload": {"ok": True},
                }
            )
        )
        await asyncio.wait_for(got_event.wait(), timeout=1.0)
        assert received_events == [("hello", {"ok": True})]
    finally:
        await peer.close()
