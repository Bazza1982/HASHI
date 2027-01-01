"""
Hashi Remote — Main entry point.

Usage:
    # From the HASHI root directory:
    python -m remote                     # uses config.yaml auto-detected
    python -m remote --no-tls           # disable TLS (dev only)
    python -m remote --port 8766        # custom port
    python -m remote --verbose          # debug logging

Hashi Remote runs alongside HASHI and enables:
  - LAN peer discovery (mDNS)
  - Cross-machine hchat delivery
  - Remote terminal execution (auth-gated)
  - Automatic instances.json update with real peer IPs
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import uvicorn
from starlette.datastructures import State

# Add parent to path if running as script
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator.agent_move.package import (
    AGENT_MOVE_CAPABILITY,
    AGENT_TRANSFER_LIFECYCLE_CAPABILITY,
)
from orchestrator.log_controls import verbose_logs_enabled
from orchestrator.remote_endpoint_config import as_bool, resolve_remote_endpoint
from orchestrator.remote_lifecycle import read_disabled_state
from orchestrator.runtime_defaults import DEFAULT_WORKBENCH_PORT
from orchestrator.stable_port_allocator import (
    SERVICE_HASHI_REMOTE,
    PortAllocationError,
    StablePortAllocator,
)
from remote.api.server import (
    create_app,
    peek_hashi_liveness_snapshot,
    refresh_hashi_liveness,
    set_hashi_liveness_listener,
)
from remote.api.lan_readiness import LanReadinessCache
from remote.exchange_transport import ExchangeTransport
from remote.live_endpoints import remove_live_endpoint, write_live_endpoint
from remote.peer.base import PeerInfo
from remote.peer.lan import LanDiscovery, build_local_network_profile
from remote.peer.registry import PeerRegistry
from remote.peer.tailscale import TailscaleDiscovery
from remote.port_selection import DEFAULT_PORT
from remote.protocol_manager import (
    PROTOCOL_VERSION,
    ProtocolManager,
    build_default_capabilities,
)
from remote.runtime_identity import (
    remove_runtime_claim,
    validate_launch_context,
    write_runtime_claim,
)
from remote.security.pairing import PairingManager
from remote.security.auth import set_shared_token
from remote.security.shared_token import load_shared_token_snapshot
from remote.security.tls import load_or_generate_cert
from remote.terminal.executor import AuthLevel, TerminalExecutor

logger = logging.getLogger(__name__)

DISCOVERY_MAINTENANCE_SECONDS = 30.0
HASHI_LIVENESS_PROBE_SECONDS = 5.0
CORE_REPLACED_EXIT_CODE = 75  # Consumed by the Windows Remote task runner.
CORE_REPLACEMENT_GRACE_SECONDS = 5
logging.getLogger("httpx").setLevel(logging.WARNING)

REMOTE_LOG_MAX_BYTES = 16 * 1024 * 1024
REMOTE_LOG_BACKUP_COUNT = 3
REMOTE_LOG_MAX_RECORD_BYTES = 256 * 1024


class _Utf8ByteBoundedFormatter(logging.Formatter):
    """Keep one malformed or unexpectedly large record within the log budget."""

    def __init__(self, fmt: str, *, max_record_bytes: int) -> None:
        super().__init__(fmt)
        self._max_record_bytes = max(1, int(max_record_bytes))

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        payload = rendered.encode("utf-8", errors="replace")
        if len(payload) <= self._max_record_bytes:
            return rendered
        suffix = f" ... [truncated {len(payload) - self._max_record_bytes} bytes]"
        suffix_bytes = suffix.encode("utf-8")
        if len(suffix_bytes) >= self._max_record_bytes:
            return suffix_bytes[: self._max_record_bytes].decode(
                "utf-8", errors="ignore"
            )
        budget = self._max_record_bytes - len(suffix_bytes)
        return payload[:budget].decode("utf-8", errors="ignore") + suffix


class _Utf8RotatingFileHandler(RotatingFileHandler):
    """Rotate on encoded bytes and use portable LF output on every platform."""

    def _open(self):
        return open(  # noqa: PTH123 - logging handlers require a live text stream
            self.baseFilename,
            self.mode,
            encoding=self.encoding,
            errors=self.errors,
            newline="\n",
        )

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if self.stream is None:
            self.stream = self._open()
        if self.maxBytes <= 0:
            return False
        rendered = f"{self.format(record)}{self.terminator}"
        encoded_size = len(rendered.encode("utf-8", errors="replace"))
        self.stream.seek(0, os.SEEK_END)
        return self.stream.tell() + encoded_size > self.maxBytes


def _verify_log_handler_writeable(handler: RotatingFileHandler) -> None:
    """Prove the selected sink can write and restore it before acceptance."""

    stream = handler.stream
    if stream is None:
        raise OSError("Remote log stream did not open")
    stream.seek(0, os.SEEK_END)
    original_size = stream.tell()
    if handler.maxBytes > 0 and original_size >= handler.maxBytes:
        handler.doRollover()
        stream = handler.stream
        if stream is None:
            raise OSError("Remote log stream did not reopen after rotation")
        stream.seek(0, os.SEEK_END)
        original_size = stream.tell()
    try:
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
        stream.truncate(original_size)
        stream.flush()
        os.fsync(stream.fileno())
    finally:
        stream.seek(0, os.SEEK_END)


def _trim_oversized_log(path: Path, *, max_bytes: int) -> bool:
    """Atomically retain only a bounded tail of a pre-policy supervisor log."""

    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if size <= max_bytes:
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.bounded.tmp")
    try:
        with path.open("rb") as source:
            source.seek(-max_bytes, os.SEEK_END)
            tail = source.read(max_bytes)
        # The retained tail is diagnostic evidence, not a protocol stream. Drop
        # the first partial record when a line boundary is available.
        boundary = tail.find(b"\n")
        if 0 <= boundary < len(tail) - 1:
            tail = tail[boundary + 1 :]
        with temporary.open("xb") as target:
            target.write(tail)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _remote_log_handler(
    path: Path,
    *,
    max_bytes: int,
    backup_count: int,
    max_record_bytes: int = REMOTE_LOG_MAX_RECORD_BYTES,
) -> tuple[RotatingFileHandler, list[Path]]:
    """Create the process-owned bounded log sink and migrate legacy files."""

    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    trimmed: list[Path] = []
    for candidate in [path, *(Path(f"{path}.{index}") for index in range(1, backup_count + 1))]:
        if _trim_oversized_log(candidate, max_bytes=max_bytes):
            trimmed.append(candidate)
    handler: _Utf8RotatingFileHandler | None = None
    try:
        handler = _Utf8RotatingFileHandler(
            path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            delay=False,
        )
        handler.setFormatter(
            _Utf8ByteBoundedFormatter(
                "%(asctime)s [%(name)s] %(levelname)s %(message)s",
                max_record_bytes=min(max_record_bytes, max(1, max_bytes - 1)),
            )
        )
        _verify_log_handler_writeable(handler)
    except BaseException:
        if handler is not None:
            handler.close()
        raise
    assert handler is not None
    return handler, trimmed


def _diag_remote_log_file(log_file: Optional[Path], hashi_root: Path) -> Optional[str]:
    """Path of this Remote's own process log.

    The diagnostics gate serves the instance's configured log directory; the
    Remote may keep its own log somewhere else (``--log-file``).  The *file* is
    handed over, not its directory: the gate exposes that file and its rotated
    copies only, so whatever else lives next to it stays private.
    """

    if log_file is None:
        return None
    path = Path(log_file)
    if not path.is_absolute():
        path = Path(hashi_root) / path
    try:
        return str(path.expanduser().resolve())
    except OSError:
        return None


def _build_local_capabilities(*, rescue_start_enabled: bool) -> list[str]:
    capabilities = build_default_capabilities(
        rescue_start_enabled=rescue_start_enabled
    )
    for capability in (
        "file_transfer_hmac_v1",
        "message_attachments_v1",
        "message_attachments_v2_streaming",
        AGENT_MOVE_CAPABILITY,
        AGENT_TRANSFER_LIFECYCLE_CAPABILITY,
    ):
        if capability not in capabilities:
            capabilities.append(capability)
    return capabilities


def _load_remote_config(hashi_root: Path) -> dict:
    config_path = hashi_root / "remote" / "config.yaml"
    if not config_path.exists():
        return {}
    server = {}
    security = {}
    discovery = {}
    current = None
    for raw_line in config_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line:
            continue
        if not line.startswith(" "):
            key = line.rstrip(":")
            current = key
            continue
        if ":" not in line or not current:
            continue
        key, raw_value = [part.strip() for part in line.split(":", 1)]
        quoted = (
            len(raw_value) >= 2
            and raw_value[0] in {"\"", "'"}
            and raw_value[-1] == raw_value[0]
        )
        value = raw_value[1:-1] if quoted else raw_value
        target = {"server": server, "security": security, "discovery": discovery}.get(current)
        if target is None:
            continue
        normalized_value = value.lower()
        if not quoted and normalized_value in {"null", "none", "~"}:
            target[key] = None
        elif not quoted and normalized_value in {"true", "false"}:
            target[key] = normalized_value == "true"
        elif not quoted:
            try:
                target[key] = int(value)
            except ValueError:
                target[key] = value
        else:
            target[key] = value
    return {"server": server, "security": security, "discovery": discovery}


_AGENTS_CONFIG_ALERT_WINDOW_SECONDS = 300
_AGENTS_CONFIG_ALERTS: dict[str, float] = {}


def _note_agents_config_failure(path: Path, exc: BaseException) -> None:
    """Say why the startup directory is unusable, at most once per window."""
    key = str(path)
    now = time.time()
    last = _AGENTS_CONFIG_ALERTS.get(key)
    if last is not None and (now - last) < _AGENTS_CONFIG_ALERT_WINDOW_SECONDS:
        return
    _AGENTS_CONFIG_ALERTS[key] = now
    logger.warning(
        "agents.json could not be read: path=%s detail=%s:%s",
        path,
        type(exc).__name__,
        getattr(exc, "errno", ""),
    )


def _load_agents_config(hashi_root: Path) -> dict:
    """Load agents.json to get instance info.

    Startup continues without an agent directory, so a file we cannot stat or
    read must be reported here instead of escaping as a crash; a file that is
    simply absent is a normal first run.
    """
    path = hashi_root / "agents.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        _note_agents_config_failure(path, exc)
        return {}
    if not isinstance(data, dict):
        _note_agents_config_failure(path, TypeError(f"root is {type(data).__name__}"))
        return {}
    return data


def _resolve_configured_remote_port(hashi_root: Path, config: dict | None = None) -> int:
    """One stepwise resolver, shared with the launcher.

    Round 3 kept a second precedence here (instance port, then the YAML
    ``server.port``), so an invalid instance port picked the YAML port while the
    launcher picked ``agents.json`` ``global.remote_port``, and an out-of-range
    instance port was accepted outright.
    """

    return int(resolve_remote_endpoint(hashi_root, config)["port"])


def _build_port_allocator(hashi_root: Path, *, host: str) -> StablePortAllocator:
    return StablePortAllocator(
        bridge_home=hashi_root,
        service=SERVICE_HASHI_REMOTE,
        host=host,
    )


def _print_port_assignment_status(allocator: StablePortAllocator) -> int:
    print(json.dumps(allocator.status(), indent=2, sort_keys=True))
    return 0


def _reset_port_assignment(allocator: StablePortAllocator) -> int:
    removed = allocator.reset()
    print(
        json.dumps(
            {
                "service": SERVICE_HASHI_REMOTE,
                "state_path": str(allocator.state_path),
                "removed": removed,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _load_instance_info(
    hashi_root: Path,
    *,
    instance_id: str | None = None,
    display_name: str | None = None,
    workbench_port: int | None = None,
) -> dict:
    """Extract this instance's info from agents.json global section."""
    cfg = _load_agents_config(hashi_root)
    global_cfg = cfg.get("global", {})
    return {
        "instance_id": instance_id or global_cfg.get("instance_id", "HASHI"),
        "display_name": display_name or global_cfg.get("display_name", "HASHI Instance"),
        "workbench_port": (
            workbench_port or global_cfg.get("workbench_port", DEFAULT_WORKBENCH_PORT)
        ),
        "platform": _detect_platform(),
        "hashi_version": cfg.get("version", "unknown"),
    }


def _detect_platform() -> str:
    import platform
    system = platform.system().lower()
    if system == "linux":
        # Check if running inside WSL
        try:
            release = Path("/proc/version").read_text().lower()
            if "microsoft" in release or "wsl" in release:
                return "wsl"
        except Exception:
            pass
        return "linux"
    elif system == "windows":
        return "windows"
    elif system == "darwin":
        return "macos"
    return system


class HashiRemoteApplication:
    """
    Main coordinator for Hashi Remote.

    Starts the FastAPI server, mDNS discovery, and peer registry.
    Gracefully shuts everything down on SIGINT/SIGTERM.
    """

    def __init__(
        self,
        hashi_root: Optional[Path] = None,
        host: str = "0.0.0.0",
        port: int = DEFAULT_PORT,
        use_tls: bool = False,
        lan_mode: bool = False,
        pairing_auto_approve: bool | None = None,
        pairing_token_ttl_seconds: int | None = None,
        max_terminal_level: str = "L2_WRITE",
        discovery_backend: str = "lan",
        supervised: bool = False,
        instance_id: str | None = None,
        display_name: str | None = None,
        workbench_port: int | None = None,
        control_hashi_root: Optional[Path] = None,
        control_code_root: Optional[Path] = None,
        verbose: bool = False,
        log_file: Optional[Path] = None,
        log_max_bytes: int = REMOTE_LOG_MAX_BYTES,
        log_backup_count: int = REMOTE_LOG_BACKUP_COUNT,
    ):
        self._hashi_root = hashi_root or Path(__file__).resolve().parent.parent
        self._control_hashi_root = control_hashi_root or self._hashi_root
        self._control_code_root = control_code_root or (
            Path(control_hashi_root)
            if control_hashi_root and Path(control_hashi_root).resolve() != Path(self._hashi_root).resolve()
            else Path(__file__).resolve().parent.parent
        )
        self._host = host
        self._port = port
        self._use_tls = use_tls
        self._lan_mode = lan_mode
        self._pairing_auto_approve = (
            lan_mode if pairing_auto_approve is None else bool(pairing_auto_approve)
        )
        self._pairing_token_ttl_seconds = pairing_token_ttl_seconds
        self._max_terminal_level = AuthLevel[max_terminal_level]
        self._discovery_backend = discovery_backend
        self._supervised = supervised
        self._instance_id_override = instance_id
        self._display_name_override = display_name
        self._workbench_port_override = workbench_port
        self._verbose = verbose
        self._log_file = log_file
        self._log_max_bytes = max(1024, int(log_max_bytes))
        self._log_backup_count = max(1, int(log_backup_count))

        self._shutdown_event = threading.Event()
        self._watch_local_core = False
        self._local_core_pid: int | None = None
        self._restart_for_core = False
        # Set once the HTTP listener actually accepts work. An installed Windows
        # service must not report RUNNING earlier than that.
        self._ready_event: Optional[threading.Event] = None
        self._uvicorn_server: Optional[uvicorn.Server] = None
        self._discoveries: list = []
        self._registry: Optional[PeerRegistry] = None
        self._protocol_manager: Optional[ProtocolManager] = None
        self._exchange_transport: Optional[ExchangeTransport] = None
        self._advertisement_task: Optional[asyncio.Task] = None
        self._liveness_wake_event: Optional[asyncio.Event] = None
        self._last_advertised_agent_snapshot = ""
        self._last_advertised_hashi_state = ""
        self._advertised_snapshot_by_backend: dict[int, str] = {}
        self._instance_id = ""
        self._last_loaded_shared_token: str | None = None
        self._last_shared_token_revision = ""
        self._last_shared_token_source_signature: tuple | None = None
        self._discovery_activity = {
            "maintenance_cycles": 0,
            "advertisement_updates": 0,
            "credential_source_checks": 0,
            "credential_reloads": 0,
        }

    def _shared_token_source_signature(self) -> tuple:
        """Return a non-secret, cheap credential-source change signature."""

        env_value = str(os.getenv("HASHI_REMOTE_SHARED_TOKEN") or "").strip()
        if env_value:
            return (
                "environment",
                hashlib.sha256(env_value.encode("utf-8")).hexdigest(),
            )
        path = self._hashi_root / "secrets.json"
        try:
            stat_result = path.stat()
        except FileNotFoundError:
            return ("absent",)
        except OSError as exc:
            return ("unreadable", type(exc).__name__, int(exc.errno or 0))
        return (
            "file",
            int(stat_result.st_mtime_ns),
            int(stat_result.st_ctime_ns),
            int(stat_result.st_size),
            int(getattr(stat_result, "st_ino", 0) or 0),
        )

    def _discovery_status(self) -> dict:
        backends = []
        for discovery in self._discoveries:
            get_status = getattr(discovery, "get_status", None)
            if callable(get_status):
                status = dict(get_status() or {})
            else:
                status = {
                    "backend": str(getattr(discovery, "backend_name", "unknown")),
                    "readiness": "unknown",
                    "advertising": None,
                    "browsing": None,
                }
            backends.append(status)

        peer_states: list[str] = []
        fallback_active = False
        peer_count = 0
        if self._registry:
            peers = self._registry.get_peers()
            peer_count = len(peers)
            for peer in peers:
                properties = dict(peer.properties or {})
                peer_states.append(str(properties.get("handshake_state") or "discovered"))
                preferred = str(
                    properties.get("preferred_backend")
                    or properties.get("discovery")
                    or ""
                ).lower()
                fallback_active = fallback_active or preferred.startswith("bootstrap")

        configured = bool(backends)
        ready = configured and all(item.get("readiness") == "ready" for item in backends)
        if not configured:
            readiness = "disabled"
        elif ready:
            readiness = "ready"
        elif any(item.get("readiness") == "starting" for item in backends):
            readiness = "starting"
        else:
            readiness = "degraded"
        accepted_count = sum(state == "handshake_accepted" for state in peer_states)
        rejected_count = sum(state == "handshake_rejected" for state in peer_states)
        if not peer_states:
            trust_state = "no_peers"
        elif accepted_count:
            trust_state = "accepted"
        elif rejected_count:
            trust_state = "rejected"
        else:
            trust_state = "pending"
        if readiness == "ready" and trust_state == "no_peers":
            state = "ready_empty"
        elif readiness == "ready" and trust_state == "accepted":
            state = "ready"
        elif readiness in {"starting", "disabled"}:
            state = readiness
        else:
            state = "degraded"
        return {
            "backend": self._discovery_backend,
            "readiness": readiness,
            "ready": ready,
            "backends": backends,
            "peer_count": peer_count,
            "trusted_peer_count": accepted_count,
            "rejected_peer_count": rejected_count,
            "trust_state": trust_state,
            "state": state,
            "static_seed_fallback_active": fallback_active,
            "activity": dict(self._discovery_activity),
        }

    def _build_self_peer(
        self,
        *,
        instance_info: dict,
        instance_id: str,
        workbench_port: int,
        local_capabilities: list[str],
        agent_directory: dict | None = None,
        hashi_state: str | None = None,
    ) -> PeerInfo:
        directory = dict(agent_directory or {})
        resolved_hashi_state = str(
            hashi_state
            if hashi_state is not None
            else (peek_hashi_liveness_snapshot().get("hashi_state") or "unknown")
        ).strip().lower() or "unknown"
        peer = PeerInfo(
            instance_id=instance_id,
            display_name=instance_info["display_name"],
            host=socket.gethostname(),
            port=self._port,
            workbench_port=workbench_port,
            platform=instance_info["platform"],
            hashi_version=instance_info["hashi_version"],
            display_handle=f"@{instance_id.lower()}",
            protocol_version=PROTOCOL_VERSION,
            capabilities=list(local_capabilities),
            properties={
                "agent_snapshot_version": str(directory.get("version") or ""),
                "directory_state": str(directory.get("directory_state") or ""),
                "hashi_state": resolved_hashi_state,
                "can_start_hashi": bool(self._control_hashi_root),
            },
        )
        profile = build_local_network_profile(peer)
        peer.properties["host_identity"] = str(profile.get("host_identity") or "")
        peer.properties["environment_kind"] = str(profile.get("environment_kind") or "")
        return peer

    def _setup_logging(self) -> None:
        # ``HASHI_VERBOSE_LOGS=1`` is the single full-diagnostics switch; the
        # Remote ``--verbose`` flag keeps working as an explicit opt-in too.
        level = (
            logging.DEBUG
            if (self._verbose or verbose_logs_enabled())
            else logging.INFO
        )
        handlers: list[logging.Handler]
        trimmed: list[Path] = []
        log_error: OSError | None = None
        if self._log_file is not None:
            log_path = Path(self._log_file)
            if not log_path.is_absolute():
                log_path = self._hashi_root / log_path
            try:
                handler, trimmed = _remote_log_handler(
                    log_path,
                    max_bytes=self._log_max_bytes,
                    backup_count=self._log_backup_count,
                )
                handlers = [handler]
            except OSError as exc:
                # A diagnostic sink must not take Remote offline. The Windows
                # launcher and systemd journal bound this fallback stream.
                log_error = exc
                handlers = [logging.StreamHandler(sys.stderr)]
        else:
            handlers = [logging.StreamHandler(sys.stdout)]
        logging.basicConfig(
            level=level,
            format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
            handlers=handlers,
            force=True,
        )
        if log_error is not None:
            logger.error("Could not activate bounded Remote log %s: %s", log_path, log_error)
        for path in trimmed:
            logger.warning(
                "Trimmed oversized legacy Remote log to the configured %d-byte tail: %s",
                self._log_max_bytes,
                path,
            )

    def _setup_signals(self) -> None:
        def handler(signum, frame):
            logger.info("Signal %s received — shutting down", signum)
            self.shutdown()
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)

    def _follow_stop_event(self, stop_event: threading.Event) -> None:
        """Shut down when an external (service) host asks for a stop.

        Signal handlers can only be installed on the main thread; a Windows
        service starts on an SCM callback thread, so its STOP control reaches
        this object through a shared event instead.
        """
        def follow() -> None:
            stop_event.wait()
            logger.info("Service stop requested — shutting down")
            self.shutdown()

        threading.Thread(
            target=follow, name="remote-service-stop", daemon=True
        ).start()

    def _stop_requested_before_start(self) -> bool:
        """Report whether a stop arrived before this instance owned the port.

        A Windows service can receive STOP while Remote is still reading its
        instance identity. Starting anyway would publish a runtime claim and
        open the listener for a stop that was already requested.
        """
        if not self._shutdown_event.is_set():
            return False
        logger.info("Stop requested during startup — Remote will not claim or listen")
        return True

    async def _run_async(self) -> None:
        instance_info = _load_instance_info(
            self._hashi_root,
            instance_id=self._instance_id_override,
            display_name=self._display_name_override,
            workbench_port=self._workbench_port_override,
        )
        if self._stop_requested_before_start():
            return
        instance_id = instance_info["instance_id"]
        self._instance_id = str(instance_id or "").strip().upper()
        workbench_port = instance_info["workbench_port"]
        claim = write_runtime_claim(
            root=self._hashi_root,
            instance_id=instance_id,
            port=self._port,
            bind_host=self._host,
            code_root=Path(__file__).resolve().parent.parent,
            supervised=self._supervised,
        )
        instance_info["runtime_claim"] = claim

        logger.info("═" * 55)
        logger.info("  Hashi Remote v1.0.0  🌸")
        logger.info("  Instance : %s", instance_id)
        logger.info("  Platform : %s", instance_info["platform"])
        logger.info("  Peer port: %d  |  Backend API: %d", self._port, workbench_port)
        logger.info("  LAN mode : %s", "on" if self._lan_mode else "off")
        logger.info(
            "  Pairing  : %s",
            "one-click" if self._pairing_auto_approve else "approval-required",
        )
        logger.info(
            "  Pair TTL : %s",
            (
                f"{self._pairing_token_ttl_seconds}s"
                if self._pairing_token_ttl_seconds is not None
                else "unlimited"
            ),
        )
        logger.info("  Discovery: %s", self._discovery_backend)
        token_snapshot = load_shared_token_snapshot(self._hashi_root)
        # Startup is fail-closed. Only a later malformed revision may retain an
        # already loaded in-memory credential in the maintenance loop.
        token_snapshot.require_valid(self._hashi_root)
        shared_token = token_snapshot.token
        self._last_loaded_shared_token = shared_token
        self._last_shared_token_revision = token_snapshot.revision
        self._last_shared_token_source_signature = (
            self._shared_token_source_signature()
        )
        logger.info("  Auth     : %s", "shared-token" if shared_token else "discovery-only")
        logger.info("═" * 55)
        if not shared_token:
            logger.warning("Shared token is not configured; protocol trust is disabled and Remote is running in discovery-only mode")
        if token_snapshot.state == "invalid":
            logger.error("Shared-token configuration is invalid: %s", token_snapshot.error)
        if self._lan_mode:
            logger.warning("Legacy LAN mode is enabled; pairing-auth endpoints remain permissive on trusted LANs")

        # Components
        pairing_manager = PairingManager(
            lan_mode=self._lan_mode,
            token_ttl_seconds=self._pairing_token_ttl_seconds,
            auto_approve=self._pairing_auto_approve,
        )
        terminal_executor = TerminalExecutor(
            lan_mode=self._lan_mode,
            max_allowed_level=self._max_terminal_level,
        )
        local_capabilities = _build_local_capabilities(
            rescue_start_enabled=True
        )
        instance_info["remote_supervisor"] = {
            "mode": "supervised" if self._supervised else "child",
            "source": "flag_or_env" if self._supervised else "hashi_child_or_manual",
        }

        # Create FastAPI app first so local workbench port / control root are initialized
        # before initial liveness probing and mDNS advertisement.
        lan_readiness_cache = LanReadinessCache(self._hashi_root, instance_id)

        # Peer registry + discovery
        self._registry = PeerRegistry(self._hashi_root, instance_id)
        self._discoveries = []
        if self._discovery_backend in {"lan", "both"}:
            self._discoveries.append(
                LanDiscovery(
                    self_instance_id=instance_id,
                    on_peers_changed=lambda peers: self._registry.on_peers_changed(
                        peers,
                        backend="lan",
                    ),
                )
            )
        if self._discovery_backend in {"tailscale", "both"}:
            self._discoveries.append(
                TailscaleDiscovery(
                    self_instance_id=instance_id,
                    hashi_root=self._hashi_root,
                    on_peers_changed=lambda peers: self._registry.on_peers_changed(
                        peers,
                        backend="tailscale",
                    ),
                )
            )

        instance_info["remote_port"] = self._port
        self._protocol_manager = ProtocolManager(
            hashi_root=self._hashi_root,
            instance_info=instance_info,
            peer_registry=self._registry,
            workbench_port=workbench_port,
            local_capabilities=local_capabilities,
            use_tls=self._use_tls,
            discovery_status_provider=self._discovery_status,
        )
        self._protocol_manager.record_shared_token_config_state(
            token_snapshot.state,
            token_snapshot.error,
        )
        await self._protocol_manager.start()
        if self._stop_requested_before_start():
            await self._withdraw_stopped_start()
            return

        app = create_app(
            instance_info=instance_info,
            pairing_manager=pairing_manager,
            terminal_executor=terminal_executor,
            peer_registry=self._registry,
            protocol_manager=self._protocol_manager,
            exchange_transport=None,
            lan_readiness_cache=lan_readiness_cache,
            workbench_port=workbench_port,
            hashi_root=str(self._hashi_root),
            control_hashi_root=str(self._control_hashi_root),
            control_code_root=str(self._control_code_root),
            diag_remote_log_file=_diag_remote_log_file(self._log_file, self._hashi_root),
        )

        # Perform one initial local HASHI liveness probe so initial mDNS TXT and /health
        # immediately reflect whether local HASHI is active, starting, or inactive.
        initial_liveness = await asyncio.to_thread(refresh_hashi_liveness, timeout=0.8)
        self._observe_local_core(initial_liveness)

        loop = asyncio.get_running_loop()
        self._liveness_wake_event = asyncio.Event()

        def _on_hashi_liveness_changed(_snapshot: dict) -> None:
            wake_event = self._liveness_wake_event
            if wake_event is None:
                return
            try:
                loop.call_soon_threadsafe(wake_event.set)
            except RuntimeError:
                pass

        set_hashi_liveness_listener(_on_hashi_liveness_changed)

        peer_self = self._build_self_peer(
            instance_info=instance_info,
            instance_id=instance_id,
            workbench_port=workbench_port,
            local_capabilities=local_capabilities,
            hashi_state=str(initial_liveness.get("hashi_state") or "unknown"),
        )
        if self._stop_requested_before_start():
            await self._withdraw_stopped_start()
            return
        write_live_endpoint(self._hashi_root, peer_self)

        # Start discovery/advertising
        for discovery in self._discoveries:
            ok = await discovery.advertise(peer_self)
            if ok:
                logger.info("%s: advertising as %s (hashi_state=%s)", discovery.backend_name, instance_id, peer_self.properties.get("hashi_state"))
            else:
                logger.warning("%s: failed to start discovery/advertising", discovery.backend_name)

        try:
            from orchestrator.exchange_config import load_exchange_config

            exchange_config = load_exchange_config(self._hashi_root)
            if exchange_config.enabled:
                import remote.api.server as _remote_api_server
                from remote.exchange_connectivity import ExchangeConnectivity, is_lan_ipv4
                from remote.peer_check import verify_peer

                def local_endpoint():
                    profile = self._protocol_manager._local_network_profile()
                    hosts = list(dict.fromkeys(
                        item["host"] for item in profile.get("address_candidates", [])
                        if is_lan_ipv4(item.get("host"))
                    ))[:4]
                    return {"hosts": hosts, "remote_port": self._port, "tls": self._use_tls}

                async def diagnose(peer):
                    return await verify_peer(peer, self._port, tls=self._use_tls)

                async def maintain(peer):
                    current = load_exchange_config(self._hashi_root)
                    if (not current.enabled or peer not in current.connectivity_peers
                            or not self._exchange_transport.coordination_configuration_matches(current)):
                        return {"action": "skip", "reason": "local_coordination_not_authorized"}
                    return await _remote_api_server.maintain_exchange_peer_firewall()

                def relay_state(peer):
                    transport = self._exchange_transport
                    checker = getattr(transport, "relay_state_for", None)
                    if not callable(checker):
                        return "unavailable"
                    try:
                        return checker(peer)
                    except Exception:  # noqa: BLE001 - unknown is never available
                        return "unavailable"

                coordination = ExchangeConnectivity(
                    local_id=instance_id, endpoint=local_endpoint, diagnose=diagnose, maintain=maintain,
                    relay_state=relay_state,
                )
                self._protocol_manager.exchange_connectivity_routes = coordination.routes_for
                self._exchange_transport = ExchangeTransport(
                    hashi_root=self._hashi_root,
                    instance_info=instance_info,
                    workbench_port=workbench_port,
                    connectivity=coordination,
                )
                await self._exchange_transport.start()
                _remote_api_server._exchange_transport = self._exchange_transport
                self._exchange_transport.set_relay_request_handler(
                    _remote_api_server.serve_exchange_relay_request
                )
                logger.info("Exchange transport: enabled (outbound WSS)")
            else:
                logger.info("Exchange transport: disabled")
        except Exception as exc:
            self._exchange_transport = None
            logger.error(
                "Exchange transport refused to start (%s)",
                type(exc).__name__,
            )
        self._advertisement_task = asyncio.create_task(
            self._continuous_advertisement_loop(
                api_state=app.state,
                instance_info=instance_info,
                instance_id=instance_id,
                workbench_port=workbench_port,
                local_capabilities=local_capabilities,
            )
        )

        # TLS
        ssl_certfile = ssl_keyfile = None
        if self._use_tls:
            try:
                cert_path, key_path = load_or_generate_cert(socket.gethostname())
                ssl_certfile = str(cert_path)
                ssl_keyfile = str(key_path)
                logger.info("TLS: enabled (cert: %s)", cert_path)
            except Exception as e:
                logger.warning("TLS: cert generation failed (%s), running without TLS", e)

        config = uvicorn.Config(
            app=app,
            host=self._host,
            port=self._port,
            ssl_certfile=ssl_certfile,
            ssl_keyfile=ssl_keyfile,
            log_level="info" if not self._verbose else "debug",
            access_log=self._verbose,
            log_config=None,
        )
        self._uvicorn_server = uvicorn.Server(config)

        logger.info("Server starting on %s:%d %s",
                    self._host, self._port, "(TLS)" if ssl_certfile else "(plain HTTP)")

        if self._stop_requested_before_start():
            # A stop that arrived while components were built must not bind a
            # fresh listener that ignores it.
            await self._withdraw_stopped_start()
            return
        serve_task = asyncio.create_task(self._uvicorn_server.serve())
        while not serve_task.done() and not self._uvicorn_server.started:
            await asyncio.sleep(0.02)
        if self._uvicorn_server.started and self._ready_event is not None:
            self._ready_event.set()
        try:
            await serve_task
        finally:
            if self._exchange_transport is not None:
                await self._exchange_transport.stop()
            await self._withdraw_stopped_start()

    async def _withdraw_stopped_start(self) -> None:
        """Take back everything a cancelled start already published.

        A STOP can arrive after ``shutdown()`` ran its own cleanup - for
        example while the protocol layer or the TLS material was being
        prepared - so the runtime claim, the live endpoint and any component
        started afterwards have to be withdrawn here, in the application's own
        event loop.
        """
        if not self._shutdown_event.is_set():
            return
        advertisement = self._advertisement_task
        if advertisement is not None:
            advertisement.cancel()
            try:
                await advertisement
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 - a cancelled start must still finish
                logger.debug("Advertisement failed while withdrawing a cancelled start: %s", exc)
            self._advertisement_task = None
        for discovery in self._discoveries:
            try:
                await discovery.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Discovery stop failed while withdrawing a cancelled start: %s", exc)
        if self._protocol_manager is not None:
            try:
                await self._protocol_manager.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Protocol stop failed while withdrawing a cancelled start: %s", exc)
        if self._exchange_transport is not None:
            try:
                await self._exchange_transport.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Exchange stop failed while withdrawing a cancelled start: %s", exc)
        if self._instance_id:
            remove_live_endpoint(self._hashi_root, self._instance_id)
        remove_runtime_claim(self._hashi_root, pid=os.getpid())

    def _observe_local_core(self, snapshot: dict) -> None:
        if not self._watch_local_core or self._shutdown_event.is_set():
            return
        health = snapshot.get("health")
        if not isinstance(health, dict) or health.get("ok") is not True:
            return
        if str(health.get("instance_id") or "").strip().upper() != self._instance_id:
            return
        kernel_pid = health.get("kernel_pid")
        if type(kernel_pid) is not int or kernel_pid <= 0:
            return
        if self._local_core_pid is None:
            self._local_core_pid = kernel_pid
        elif kernel_pid != self._local_core_pid:
            logger.info(
                "Local HASHI Core changed from PID %s to %s; refreshing Remote",
                self._local_core_pid,
                kernel_pid,
            )
            self._restart_for_core = True
            self.shutdown()

    async def _continuous_advertisement_loop(
        self,
        *,
        api_state: State,
        instance_info: dict,
        instance_id: str,
        workbench_port: int,
        local_capabilities: list[str],
    ) -> None:
        wake_event = self._liveness_wake_event
        if wake_event is None:
            wake_event = asyncio.Event()
            self._liveness_wake_event = wake_event
        last_maintenance_at = 0.0
        while not self._shutdown_event.is_set():
            now = time.monotonic()
            liveness_changed = wake_event.is_set()
            if liveness_changed:
                wake_event.clear()
            if liveness_changed or last_maintenance_at == 0.0 or (now - last_maintenance_at) >= DISCOVERY_MAINTENANCE_SECONDS:
                self._discovery_activity["maintenance_cycles"] += 1
                try:
                    await self._maintain_discovery_once(
                        instance_info=instance_info,
                        instance_id=instance_id,
                        workbench_port=workbench_port,
                        local_capabilities=local_capabilities,
                    )
                except Exception as exc:
                    logger.warning("Discovery maintenance failed: %s", exc)
                last_maintenance_at = time.monotonic()
            wait_seconds = min(
                float(HASHI_LIVENESS_PROBE_SECONDS),
                max(0.2, float(DISCOVERY_MAINTENANCE_SECONDS) - (time.monotonic() - last_maintenance_at)),
            )
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=wait_seconds)
            except asyncio.TimeoutError:
                try:
                    snapshot = await asyncio.to_thread(refresh_hashi_liveness, timeout=0.8)
                    # A detached rescue restart still owes its durable result.
                    if not any(not task.done() for task in getattr(api_state, "restart_tasks", ())):
                        self._observe_local_core(snapshot)
                except Exception as exc:
                    logger.debug("Periodic HASHI liveness probe failed: %s", exc)

    async def _maintain_discovery_once(
        self,
        *,
        instance_info: dict,
        instance_id: str,
        workbench_port: int,
        local_capabilities: list[str],
    ) -> dict:
        if not self._protocol_manager:
            return {"refreshed": False, "failed_backends": [], "reason": "protocol_unavailable"}

        self._discovery_activity["credential_source_checks"] += 1
        token_source_signature = self._shared_token_source_signature()
        if token_source_signature != self._last_shared_token_source_signature:
            self._last_shared_token_source_signature = token_source_signature
            self._discovery_activity["credential_reloads"] += 1
            token_snapshot = load_shared_token_snapshot(self._hashi_root)
            self._last_shared_token_revision = token_snapshot.revision
            self._protocol_manager.record_shared_token_config_state(
                token_snapshot.state,
                token_snapshot.error,
            )
            if token_snapshot.state == "invalid":
                logger.error(
                    "Shared-token configuration reload rejected; retaining the current credential: %s",
                    token_snapshot.error,
                )
            else:
                loaded_token = token_snapshot.token
                set_shared_token(loaded_token)
                changed = self._protocol_manager.reload_shared_token(loaded_token)
                self._last_loaded_shared_token = loaded_token
                if changed:
                    logger.info(
                        "Shared-token configuration changed; authenticated peer handshakes will be re-established"
                    )

        cached_directory = getattr(
            self._protocol_manager,
            "get_cached_local_agent_directory_state",
            None,
        )
        directory = (
            cached_directory()
            if callable(cached_directory)
            else self._protocol_manager.get_local_agent_directory_state()
        )
        version = str(directory.get("version") or "")
        directory_state = str(directory.get("directory_state") or "")
        hashi_state = str(peek_hashi_liveness_snapshot().get("hashi_state") or "unknown")
        agent_snapshot_key = f"{version}:{directory_state}"
        advertisement_key = (
            agent_snapshot_key
            if hashi_state == "unknown"
            else f"{agent_snapshot_key}:{hashi_state}"
        )
        should_refresh = (
            agent_snapshot_key != self._last_advertised_agent_snapshot
            or (hashi_state != "unknown" and hashi_state != self._last_advertised_hashi_state)
        )
        peer_self = self._build_self_peer(
            instance_info=instance_info,
            instance_id=instance_id,
            workbench_port=workbench_port,
            local_capabilities=local_capabilities,
            agent_directory=directory,
            hashi_state=hashi_state,
        )

        results: list[tuple[str, bool, bool]] = []
        for discovery in self._discoveries:
            name = str(getattr(discovery, "backend_name", "unknown"))
            backend_key = id(discovery)
            if self._advertised_snapshot_by_backend.get(backend_key) == advertisement_key:
                continue
            if should_refresh:
                get_status = getattr(discovery, "get_status", None)
                status = dict(get_status() or {}) if callable(get_status) else {}
                retry_due = getattr(discovery, "retry_due", None)
                recovering = str(status.get("readiness") or "") not in {
                    "",
                    "ready",
                    "unknown",
                }
                if recovering and callable(retry_due) and not retry_due():
                    results.append((name, False, False))
                    continue
                update = getattr(discovery, "update_advertisement", None)
                ok = bool(await update(peer_self)) if callable(update) else False
                self._discovery_activity["advertisement_updates"] += 1
                if ok and callable(get_status):
                    ok = str((get_status() or {}).get("readiness") or "") == "ready"
                if ok:
                    self._advertised_snapshot_by_backend[backend_key] = advertisement_key
                results.append((name, ok, True))
                continue
            retry_due = getattr(discovery, "retry_due", None)
            if callable(retry_due) and retry_due():
                ok = bool(await discovery.advertise(peer_self))
                self._discovery_activity["advertisement_updates"] += 1
                get_status = getattr(discovery, "get_status", None)
                if ok and callable(get_status):
                    ok = str((get_status() or {}).get("readiness") or "") == "ready"
                results.append((name, ok, True))

        failed_backends = [name for name, ok, _attempted in results if not ok]
        attempted_failures = [
            name for name, ok, attempted in results if attempted and not ok
        ]
        all_backends_current = bool(self._discoveries) and all(
            self._advertised_snapshot_by_backend.get(id(discovery)) == advertisement_key
            for discovery in self._discoveries
        )
        refreshed = bool(should_refresh and all_backends_current)
        if refreshed:
            write_live_endpoint(self._hashi_root, peer_self)
            self._last_advertised_agent_snapshot = agent_snapshot_key
            if hashi_state != "unknown":
                self._last_advertised_hashi_state = hashi_state
            logger.info(
                "Advertisement refreshed with agent snapshot %s (hashi_state=%s)",
                version or "none",
                hashi_state,
            )
        elif should_refresh and attempted_failures:
            logger.warning(
                "Advertisement refresh remains pending; failed backends: %s",
                ", ".join(attempted_failures),
            )
        return {
            "refreshed": refreshed,
            "failed_backends": failed_backends,
            "attempted_backends": [
                name for name, _ok, attempted in results if attempted
            ],
            "discovery": self._discovery_status(),
        }

    def run(
        self,
        *,
        stop_event: threading.Event | None = None,
        ready_event: threading.Event | None = None,
    ) -> int:
        """Run until interrupted, or until ``stop_event`` is set.

        ``run`` is decoupled from OS signals in two ways. An installed Windows
        service starts on an SCM callback thread where signal handlers cannot
        be installed, so it passes a ``stop_event`` that the service host sets
        from its STOP control. It also passes ``ready_event``, which is set only
        once the listener is up, so SCM reports RUNNING for a Remote that can
        actually answer.
        """
        self._ready_event = ready_event
        # The legacy Windows task has a runner that can replace its child.
        self._watch_local_core = os.name == "nt" and self._supervised and stop_event is None
        self._setup_logging()
        if stop_event is None:
            self._setup_signals()
        else:
            self._follow_stop_event(stop_event)
        try:
            asyncio.run(self._run_async())
            return CORE_REPLACED_EXIT_CODE if self._restart_for_core else 0
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt — bye!")
            return 0
        except Exception as e:
            logger.error("Fatal: %s", e, exc_info=True)
            return 1
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        if self._uvicorn_server:
            # A stop that arrived before the server object existed must still
            # reach it once it does; otherwise the late listener runs on.
            if self._restart_for_core:
                # A live Workbench SSE stream can otherwise keep serve() open
                # forever after the listener closes, blocking the runner's relaunch.
                self._uvicorn_server.config.timeout_graceful_shutdown = CORE_REPLACEMENT_GRACE_SECONDS
            self._uvicorn_server.should_exit = True
        if self._shutdown_event.is_set():
            return
        self._shutdown_event.set()
        set_hashi_liveness_listener(None)
        loop = None
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = None

        def _stop(coro) -> None:
            if loop is None:
                asyncio.run(coro)
                return
            if loop.is_running():
                loop.create_task(coro)
            else:
                loop.run_until_complete(coro)

        for discovery in self._discoveries:
            _stop(discovery.stop())
        if self._advertisement_task:
            self._advertisement_task.cancel()
        if self._protocol_manager:
            _stop(self._protocol_manager.stop())
        if self._exchange_transport:
            _stop(self._exchange_transport.stop())
        if self._instance_id:
            remove_live_endpoint(self._hashi_root, self._instance_id)
        remove_runtime_claim(self._hashi_root, pid=os.getpid())


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Hashi Remote — LAN peer communication for HASHI instances",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default=None, help="Bind address")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Peer API port. Explicit ports are validated for this run but are not persisted.",
    )
    parser.add_argument("--no-tls", action="store_true", help="Disable TLS (dev/debug only)")
    parser.add_argument("--no-lan-mode", action="store_true",
                        help="Require token auth even on LAN (for internet deployments)")
    parser.add_argument(
        "--pairing-token-ttl-seconds",
        type=int,
        default=None,
        help="Expire bearer pairing tokens after this many seconds; omitted means unlimited",
    )
    parser.add_argument(
        "--pairing-auto-approve",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Approve pairing requests immediately while still requiring the issued token",
    )
    parser.add_argument("--discovery", choices=["lan", "tailscale", "both"], default=None,
                        help="Peer discovery backend")
    parser.add_argument("--max-terminal-level", default=None,
                        choices=["L0_READ_ONLY", "L1_READ_FILES", "L2_WRITE", "L3_RESTART"],
                        help="Maximum allowed terminal auth level")
    parser.add_argument("--hashi-root", type=Path, default=None,
                        help="HASHI root directory (auto-detected if omitted)")
    parser.add_argument("--control-hashi-root", type=Path, default=None,
                        help="HASHI root controlled by rescue endpoints; defaults to --hashi-root")
    parser.add_argument("--control-code-root", type=Path, default=None,
                        help="Program assets for the controlled HASHI; defaults to its code root")
    parser.add_argument("--instance-id", default=None,
                        help="Advertised Remote instance id, for standalone sidecars such as WATCHTOWER")
    parser.add_argument("--display-name", default=None,
                        help="Advertised Remote display name")
    parser.add_argument("--workbench-port", type=int, default=None,
                        help="Backend API port monitored by rescue status (compatibility option name)")
    parser.add_argument("--supervised", action="store_true",
                        help="Mark this Remote as OS-supervised side-program")
    parser.add_argument("--verbose", "-v", action="store_true", help="Debug logging")
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Write process logs to a bounded rotating UTF-8 file instead of stdout",
    )
    parser.add_argument(
        "--log-max-bytes",
        type=_positive_int,
        default=REMOTE_LOG_MAX_BYTES,
        help="Maximum bytes retained in each Remote process log file",
    )
    parser.add_argument(
        "--log-backup-count",
        type=_positive_int,
        default=REMOTE_LOG_BACKUP_COUNT,
        help="Number of rotated Remote process log files to retain",
    )
    parser.add_argument(
        "--check-port-assignment",
        action="store_true",
        help="Print persisted Hashi Remote port-assignment status and exit",
    )
    parser.add_argument(
        "--reset-port-assignment",
        action="store_true",
        help="Clear persisted Hashi Remote port assignment and exit",
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    *,
    stop_event: threading.Event | None = None,
    ready_event: threading.Event | None = None,
) -> int:
    args = parse_args(argv)
    hashi_root = args.hashi_root
    if hashi_root is None:
        hashi_root = Path(__file__).resolve().parent.parent
    hashi_root = hashi_root.expanduser().resolve()
    try:
        validate_launch_context(hashi_root=hashi_root)
    except RuntimeError as exc:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
        logger.error("%s", exc)
        return 1
    host_for_tools = args.host or _load_remote_config(hashi_root).get("server", {}).get("host", "0.0.0.0")
    allocator = _build_port_allocator(hashi_root, host=host_for_tools)
    if args.check_port_assignment:
        return _print_port_assignment_status(allocator)
    if args.reset_port_assignment:
        return _reset_port_assignment(allocator)
    disabled_state = read_disabled_state(hashi_root)
    if disabled_state:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
        logger.info(
            "Hashi Remote is explicitly disabled; exiting without start (state=%s reason=%s)",
            disabled_state.get("path"),
            disabled_state.get("reason"),
        )
        return 0
    config = _load_remote_config(hashi_root)
    server_cfg = config.get("server", {})
    security_cfg = config.get("security", {})
    discovery_cfg = config.get("discovery", {})
    configured_port = _resolve_configured_remote_port(hashi_root, config)

    host = host_for_tools
    try:
        if args.port is not None:
            assignment = allocator.validate_explicit_port(args.port)
        else:
            assignment = allocator.reserve_configured_port(configured_port)
    except PortAllocationError as exc:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
        logger.error("%s", exc)
        return 1
    port = assignment.port
    attempted_ports = assignment.attempted_ports
    if assignment.source == "allocated":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s %(message)s")
        logger.warning(
            "Configured Remote port %s is unavailable on %s; allocated stable fallback %s (attempted=%s state=%s)",
            configured_port,
            host,
            port,
            attempted_ports,
            assignment.state_path,
        )
    use_tls = not args.no_tls if args.no_tls else as_bool(server_cfg.get("use_tls"), False)
    lan_mode = not args.no_lan_mode if args.no_lan_mode else as_bool(security_cfg.get("lan_mode"), False)
    pairing_auto_approve = (
        args.pairing_auto_approve
        if args.pairing_auto_approve is not None
        else security_cfg.get("pairing_auto_approve")
    )
    pairing_token_ttl_seconds = (
        args.pairing_token_ttl_seconds
        if args.pairing_token_ttl_seconds is not None
        else security_cfg.get("pairing_token_ttl_seconds")
    )
    if pairing_token_ttl_seconds is not None:
        pairing_token_ttl_seconds = int(pairing_token_ttl_seconds)
    discovery_backend = args.discovery or os.getenv("HASHI_REMOTE_DISCOVERY") or discovery_cfg.get("backend", "lan")
    max_terminal_level = args.max_terminal_level or security_cfg.get("max_terminal_level", "L2_WRITE")
    supervised = args.supervised or os.getenv("HASHI_REMOTE_SUPERVISED", "").strip().lower() in {"1", "true", "yes", "on"}

    app = HashiRemoteApplication(
        hashi_root=hashi_root,
        host=host,
        port=port,
        use_tls=use_tls,
        lan_mode=lan_mode,
        pairing_auto_approve=pairing_auto_approve,
        pairing_token_ttl_seconds=pairing_token_ttl_seconds,
        max_terminal_level=max_terminal_level,
        discovery_backend=discovery_backend,
        supervised=supervised,
        instance_id=args.instance_id,
        display_name=args.display_name,
        workbench_port=args.workbench_port,
        control_hashi_root=args.control_hashi_root.expanduser().resolve() if args.control_hashi_root else None,
        control_code_root=args.control_code_root.expanduser().resolve() if args.control_code_root else None,
        verbose=args.verbose,
        log_file=args.log_file,
        log_max_bytes=args.log_max_bytes,
        log_backup_count=args.log_backup_count,
    )
    return app.run(stop_event=stop_event, ready_event=ready_event)


if __name__ == "__main__":
    sys.exit(main())
