"""A Function Worker must keep Unicode output on its inherited redirected stdio.

The Worker is spawned as ``python -I -B <bootstrap>``.  Isolated mode makes the
interpreter ignore ``PYTHONUTF8``/``PYTHONIOENCODING``, so the inherited
stdout/stderr would otherwise encode against the ANSI code page and every
non-ASCII write would drop to the escaped fallback and record a delivery
failure.  These tests pin the startup path and reproduce the defect end to end
in a real isolated process writing to redirected log files.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import bootstrap_logging

ROOT = Path(__file__).resolve().parents[1]
UNICODE_SAMPLE = "\u2705 \u25b6 \U0001f6e0"


class _RecordingStream:
    """Minimal text stream that records the reconfiguration it receives."""

    def __init__(self, encoding: str) -> None:
        self.encoding = encoding
        self.errors = "strict"
        self.written: list[str] = []

    def reconfigure(self, *, encoding=None, errors=None, newline=None):
        if encoding is not None:
            self.encoding = encoding
        if errors is not None:
            self.errors = errors

    def write(self, text: str) -> int:
        self.written.append(text)
        return len(text)

    def flush(self) -> None:
        return None


class _BrokenStream(_RecordingStream):
    def reconfigure(self, *, encoding=None, errors=None, newline=None):
        raise ValueError("stream is detached")


def test_standard_stream_encoding_applies_the_core_policy(monkeypatch):
    stdout, stderr = _RecordingStream("cp1252"), _RecordingStream("cp1252")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    applied = bootstrap_logging.configure_standard_stream_encoding()

    assert applied == ("stdout", "stderr")
    for stream in (stdout, stderr):
        assert stream.encoding == "utf-8"
        assert stream.errors == "backslashreplace"


def test_standard_stream_encoding_never_blocks_startup(monkeypatch):
    broken, healthy = _BrokenStream("cp1252"), _RecordingStream("cp1252")
    monkeypatch.setattr(sys, "stdout", broken)
    monkeypatch.setattr(sys, "stderr", healthy)

    # A stream that refuses reconfiguration and a name that is not a stream
    # must not abort the scan: the healthy sibling is still configured.
    applied = bootstrap_logging.configure_standard_stream_encoding(
        streams=("stdout", "stderr", "missing_stream")
    )

    assert applied == ("stderr",)
    assert healthy.encoding == "utf-8"
    assert broken.encoding == "cp1252"


def test_core_console_encoding_reuses_the_same_stream_policy(monkeypatch):
    stdout, stderr = _RecordingStream("cp1252"), _RecordingStream("cp1252")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(
        bootstrap_logging, "os", SimpleNamespace(name="posix", environ={})
    )

    bootstrap_logging.configure_console_encoding()

    assert (stdout.encoding, stdout.errors) == ("utf-8", "backslashreplace")
    assert (stderr.encoding, stderr.errors) == ("utf-8", "backslashreplace")


class _FakePeer:
    def __init__(self) -> None:
        self.emitted: list[str] = []
        self.closed = False

    def start(self) -> None:
        return None

    async def emit(self, name, payload) -> None:
        self.emitted.append(name)

    async def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


class _FakeRelay:
    async def drain(self) -> None:
        return None


@pytest.mark.asyncio
async def test_worker_startup_configures_streams_before_anything_writes(monkeypatch):
    from orchestrator import function_worker_host

    stdout, stderr = _RecordingStream("cp1252"), _RecordingStream("cp1252")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    observed: dict[str, object] = {}

    class _Host:
        def __init__(self, connection, bootstrap) -> None:
            observed["stdout"] = (sys.stdout.encoding, sys.stdout.errors)
            observed["stderr"] = (sys.stderr.encoding, sys.stderr.errors)
            self.peer = _FakePeer()
            self.bridge_home = ROOT
            self.agent_name = "fixture"
            self.nonce = "nonce"
            self.phase = "PREPARE"

        async def prepare(self) -> None:
            observed["prepared"] = (sys.stdout.encoding, sys.stderr.encoding)
            raise RuntimeError("prepare stops the fixture")

    monkeypatch.setattr(function_worker_host, "FunctionWorkerHost", _Host)
    monkeypatch.setattr(
        bootstrap_logging, "setup_worker_logging", lambda *a, **k: _FakeRelay()
    )

    await function_worker_host.run_function_worker(object(), {})

    assert observed["stdout"] == ("utf-8", "backslashreplace")
    assert observed["stderr"] == ("utf-8", "backslashreplace")
    assert observed["prepared"] == ("utf-8", "utf-8")


_CHILD = '''
import sys
from pathlib import Path

# Both cases must start from the same inherited code page.  Without this the
# control case would only reproduce the defect where the interpreter defaults
# to the ANSI code page; on a UTF-8 default (Linux checks, UTF-8 Windows) the
# unconfigured child would write the sample successfully and fail the
# assertions below for the wrong reason.
sys.stdout.reconfigure(encoding="cp1252", errors="strict")
sys.stderr.reconfigure(encoding="cp1252")
start_encoding = sys.stdout.encoding

code_root, home, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(code_root))

from orchestrator import terminal_console

applied = ()
if mode == "apply":
    from orchestrator.bootstrap_logging import configure_standard_stream_encoding

    applied = configure_standard_stream_encoding()

terminal_console.configure(home)
terminal_console.safe_print("\u2705 \u25b6 \U0001f6e0")

try:
    sys.stderr.write("ERR \u2705\\n")
    sys.stderr.flush()
    stderr_ok = True
except UnicodeEncodeError:
    stderr_ok = False

print("START_ENCODING=" + str(start_encoding))
print("APPLIED=" + ",".join(applied))
print("STDOUT_ENCODING=" + str(sys.stdout.encoding))
print("STDERR_OK=" + str(stderr_ok))
'''


def _run_isolated_child(tmp_path: Path, mode: str) -> tuple[int, str, str, Path]:
    script = tmp_path / "worker_stream_probe.py"
    script.write_text(_CHILD, encoding="utf-8")
    home = tmp_path / "instance"
    home.mkdir(parents=True, exist_ok=True)
    out_log, err_log = tmp_path / "stdout.log", tmp_path / "stderr.log"
    with out_log.open("wb") as out, err_log.open("wb") as err:
        completed = subprocess.run(
            [sys.executable, "-I", "-B", str(script), str(ROOT), str(home), mode],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            timeout=120,
        )
    diagnostics = home / "logs" / "terminal_output_errors.jsonl"
    return (
        completed.returncode,
        out_log.read_text(encoding="utf-8"),
        err_log.read_text(encoding="utf-8"),
        diagnostics,
    )


def test_isolated_worker_keeps_redirected_unicode_output(tmp_path):
    returncode, stdout, stderr, diagnostics = _run_isolated_child(tmp_path, "apply")

    assert returncode == 0
    assert UNICODE_SAMPLE in stdout
    assert "START_ENCODING=cp1252" in stdout
    assert "APPLIED=stdout,stderr" in stdout
    assert "STDOUT_ENCODING=utf-8" in stdout
    assert "STDERR_OK=True" in stdout
    assert "ERR \u2705" in stderr
    # The output that was actually delivered left no encoding-fallback record.
    assert not diagnostics.exists()


_WORKER_CHILD = '''
import asyncio
import sys
from pathlib import Path

# Same inherited starting point as the probe above, so the real entry point is
# exercised against an ANSI code page on every host, not just Windows.
sys.stdout.reconfigure(encoding="cp1252", errors="strict")
sys.stderr.reconfigure(encoding="cp1252")
start_encoding = sys.stdout.encoding

code_root, home = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(code_root))

from orchestrator import bootstrap_logging, function_worker_host, terminal_console

terminal_console.configure(home)


class _Peer:
    def start(self):
        pass

    async def emit(self, name, payload):
        pass

    async def close(self):
        pass


class _Relay:
    async def drain(self):
        pass


class _Host:
    """Stands in for the real host; only stdout delivery is under test."""

    def __init__(self, connection, bootstrap):
        self.peer = _Peer()
        self.bridge_home = home
        self.agent_name = "fixture"
        self.nonce = "nonce"
        self.phase = "PREPARE"

    async def prepare(self):
        result = terminal_console.safe_print("\u2705 \u25b6 \U0001f6e0")
        print("DELIVERED=" + str(result.success) + " SINK=" + str(result.sink))
        print("START_ENCODING=" + str(start_encoding))
        print("WORKER_ENCODING=" + str(sys.stdout.encoding))
        raise RuntimeError("the fixture stops after its first delivery")


function_worker_host.FunctionWorkerHost = _Host
bootstrap_logging.setup_worker_logging = lambda *a, **k: _Relay()
asyncio.run(function_worker_host.run_function_worker(None, {}))
'''


def test_real_worker_entry_keeps_unicode_on_redirected_log(tmp_path):
    script = tmp_path / "worker_entry_probe.py"
    script.write_text(_WORKER_CHILD, encoding="utf-8")
    home = tmp_path / "instance"
    home.mkdir(parents=True, exist_ok=True)
    out_log = tmp_path / "worker.log"
    with out_log.open("wb") as out, (tmp_path / "worker.err.log").open("wb") as err:
        completed = subprocess.run(
            [sys.executable, "-I", "-B", str(script), str(ROOT), str(home)],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            timeout=180,
        )

    log = out_log.read_text(encoding="utf-8")
    assert completed.returncode == 0
    assert "START_ENCODING=cp1252" in log
    assert "WORKER_ENCODING=utf-8" in log
    assert "DELIVERED=True SINK=stdout" in log
    assert UNICODE_SAMPLE in log
    assert not (home / "logs" / "terminal_output_errors.jsonl").exists()


def test_isolated_child_without_the_setup_reproduces_the_defect(tmp_path):
    returncode, stdout, _, diagnostics = _run_isolated_child(tmp_path, "skip")

    assert returncode == 0
    # The child starts on cp1252 and never configures it, so the write fell
    # back to escapes.  Both encodings are asserted so the case cannot pass by
    # inheriting a UTF-8 default instead of reproducing the defect.
    assert "START_ENCODING=cp1252" in stdout
    assert UNICODE_SAMPLE not in stdout
    assert "\\u2705" in stdout
    assert "APPLIED=" in stdout
    assert "STDOUT_ENCODING=cp1252" in stdout

    recorded = diagnostics.read_text(encoding="utf-8").splitlines()
    assert recorded, "the fallback must record a delivery diagnostic"
    assert '"sink": "stdout"' in recorded[0]
    assert '"error_type": "UnicodeEncodeError"' in recorded[0]
# HASHI-Fingerprint: hfp_d0a6145fd86d4138b145e92b691472a7
