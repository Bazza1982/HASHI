"""
Protocol manager for Hashi Remote peer-to-peer messaging.

This is the service-owned control plane for:
  - peer handshake
  - active agent directory exchange
  - merged peer state inspection
  - protocol message ingress
  - durable Session/Run reply correlation
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import logging
import socket
import ssl
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote, urlsplit
from urllib import request as urllib_request
from urllib.error import HTTPError

from orchestrator.hchat_attachment_contract import (
    HCHAT_ATTACHMENT_CLAIM_KEY,
    canonical_hchat_attachment_manifest,
)
from orchestrator.runtime_defaults import DEFAULT_HASHI_REMOTE_PORT, DEFAULT_WORKBENCH_PORT
from orchestrator.service_endpoints import (
    ServiceEndpointError,
    load_service_endpoint,
)
from remote.routing import build_route_candidates, same_machine_hint, validate_same_host_port_conflicts
from remote.local_http import local_http_hosts, local_http_url
from remote.live_endpoints import read_live_endpoints
from remote.peer.base import is_valid_instance_id
from remote.security.shared_token import (
    HEADER_NONCE,
    build_auth_headers,
    load_shared_token,
    verify_response_auth,
)

logger = logging.getLogger(__name__)


def _normalize_identity(value: str) -> str:
    value = str(value or "").strip().lower()
    return "".join(ch for ch in value if ch.isalnum())


def _wsl_unc_anchor(value: str) -> str:
    text = str(value or "").strip().lower().replace("/", "\\")
    while text.startswith("\\\\\\"):
        text = text[1:]
    if not text.startswith("\\\\wsl$\\"):
        return ""
    parts = [part for part in text.split("\\") if part]
    if len(parts) < 2:
        return ""
    return f"\\\\{parts[0]}\\{parts[1]}\\"


def _is_loopback_host(value: str | None) -> bool:
    host = str(value or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _pick_best_payload_host(
    client_ip: str | None,
    address_candidates: list[dict] | None = None,
    observed_candidates: list[dict] | None = None,
) -> str:
    preferred_scopes = {"lan", "overlay", "routable", "peer"}
    direct = str(client_ip or "").strip()
    if direct and not _is_loopback_host(direct):
        return direct

    for items in (observed_candidates or [], address_candidates or []):
        for item in items:
            if not isinstance(item, dict):
                continue
            host = str(item.get("host") or "").strip()
            scope = str(item.get("scope") or "").strip().lower()
            if host and scope in preferred_scopes and not _is_loopback_host(host):
                return host

    return direct or "127.0.0.1"

PROTOCOL_VERSION = "2.0"
DEFAULT_REMOTE_PORT = DEFAULT_HASHI_REMOTE_PORT
DEFAULT_CAPABILITIES = [
    "handshake_v2",
    "agent_directory_v1",
    "protocol_message_v1",
    "agent_reply_v1",
    "rescue_control",
    "tui_proxy_v1",
    "message_source_context_v1",
    "private_authorization_proof_v1",
    "message_freshness_v1",
    "hchat_delivery_status_v1",
]
TERMINAL_INFLIGHT_STATES = {
    "reply_sent",
    "reply_unknown",
    "reply_failed",
    # A one-way (DO NOT REPLY) message finished without answering the sender.
    "reply_suppressed",
    "failed",
    # Read-only compatibility for records written before reply wall-clock
    # ceilings were retired. New protocol messages never enter this state.
    "timed_out",
    "abandoned_after_restart",
    "reply_delivered_locally",
    "discarded",
    "confirmation_expired",
    "confirmation_superseded",
}
_BOOTSTRAP_INSTANCE_BUDGET_SECONDS = 4.0
_BOOTSTRAP_MAX_ROUTE_PROBES = 4
_BOOTSTRAP_CONCURRENCY = 4


def build_default_capabilities(*, rescue_start_enabled: bool = True) -> list[str]:
    capabilities = list(DEFAULT_CAPABILITIES)
    if rescue_start_enabled:
        capabilities.extend(("rescue_start", "rescue_restart", "rescue_reboot"))
    return capabilities


class ProtocolManager:
    def __init__(
        self,
        *,
        hashi_root: Path,
        instance_info: dict,
        peer_registry,
        workbench_port: int,
        local_capabilities: list[str] | None = None,
        max_allowed_ttl: int = 8,
        handshake_timeout_seconds: int = 8,
        poll_interval_seconds: float = 30.0,
        settle_window_seconds: float = 2.0,
        use_tls: bool = True,
        discovery_status_provider: Callable[[], dict[str, Any]] | None = None,
    ):
        self._hashi_root = hashi_root
        self._instance_info = instance_info
        self.exchange_connectivity_routes = None
        self._peer_registry = peer_registry
        self._workbench_port = workbench_port
        self._capabilities = list(local_capabilities or DEFAULT_CAPABILITIES)
        self._max_allowed_ttl = max(1, int(max_allowed_ttl))
        self._handshake_timeout_seconds = max(2, int(handshake_timeout_seconds))
        self._poll_interval_seconds = max(1.0, float(poll_interval_seconds))
        self._settle_window_seconds = max(0.5, float(settle_window_seconds))
        self._use_tls = bool(use_tls)
        self._discovery_status_provider = discovery_status_provider
        self._bootstrap_retry_seconds = 300.0
        self._state_dir = Path.home() / ".hashi-remote"
        self._state_dir.mkdir(parents=True, exist_ok=True)
        instance_key = str(instance_info.get("instance_id") or "hashi").lower()
        self._inflight_path = self._state_dir / f"protocol_inflight_{instance_key}.json"
        self._outbound_path = self._state_dir / f"protocol_outbound_{instance_key}.json"
        self._inflight: dict[str, dict[str, Any]] = self._load_json(self._inflight_path).get("messages", {})
        if self._mark_nonterminal_inflight_abandoned_after_restart():
            self._save_inflight()
        self._shared_token = load_shared_token(self._hashi_root)
        self._credential_generation = 1
        self._last_credential_reload_at = 0
        self._credential_config_state = "configured" if self._shared_token else "absent"
        self._credential_config_error = ""
        self._task: asyncio.Task | None = None
        self._bootstrap_task: asyncio.Task | None = None
        self._control_maintenance_task: asyncio.Task | None = None
        self._control_wakeup = asyncio.Event()
        self._running = False
        self._last_bootstrap_run = 0.0
        self._last_handshake_run = 0.0
        self._last_refresh_run = 0.0
        self._last_agent_snapshot_check = 0.0
        self._last_superloop_review = 0.0
        self._last_agent_snapshot_version = ""
        self._last_agent_file_signature: tuple[int, int] | None = None
        self._last_instances_file_signature: tuple | None = None
        self._instances_cache_loaded = False
        self._instances_cache: dict[str, Any] = {}
        self._last_instances_source_check_monotonic = 0.0
        self._instances_source_check_interval_seconds = 1.0
        self._last_agent_directory_state = "core_offline"
        self._force_handshake = False
        self._agent_snapshot_cache: list[dict[str, Any]] = []
        self._agent_snapshot_meta: dict[str, Any] = {
            "version": "",
            "directory_state": "core_offline",
            "updated_at": 0,
        }
        self._core_health_cache: tuple[float, bool] = (0.0, False)
        self._workbench_identity_cache: dict[
            tuple[str, int], tuple[float, bool]
        ] = {}
        self._route_probe_state: dict[tuple[str, str, int], dict[str, float]] = {}
        self._last_successful_routes: dict[str, tuple[str, int]] = {}
        self._activity: dict[str, int] = {
            "control_wakeups": 0,
            "bootstrap_runs": 0,
            "bootstrap_known_peer_skips": 0,
            "route_probes": 0,
            "route_circuit_skips": 0,
            "liveness_backoff_skips": 0,
            "handshake_backoff_skips": 0,
            "liveness_runs": 0,
            "handshake_runs": 0,
            "core_health_checks": 0,
            "agent_snapshot_checks": 0,
            "agent_snapshot_file_reads": 0,
            "instances_source_checks": 0,
            "instances_file_reads": 0,
            "inflight_cycles": 0,
        }

    def get_protocol_status(self) -> dict:
        peers = []
        peer_trust_incomplete = False
        if self._peer_registry:
            for peer in self._peer_registry.get_peers():
                peers.append(self._peer_registry.get_peer_state(peer.instance_id))
                peer_trust_incomplete = peer_trust_incomplete or str(
                    (peer.properties or {}).get("handshake_state") or "handshake_pending"
                ).strip().lower() != "handshake_accepted"
        local_profile = self._local_network_profile()
        active_inflight_count = sum(
            1
            for item in self._inflight.values()
            if str((item or {}).get("state") or "") not in TERMINAL_INFLIGHT_STATES
        )
        total_inflight_count = len(self._inflight)
        discovery = {}
        discovery_status_provider = getattr(self, "_discovery_status_provider", None)
        if callable(discovery_status_provider):
            try:
                discovery = dict(discovery_status_provider() or {})
            except Exception as exc:
                discovery = {
                    "readiness": "degraded",
                    "ready": False,
                    "last_error": f"status unavailable: {type(exc).__name__}",
                }
        return {
            "protocol_version": PROTOCOL_VERSION,
            "display_handle": self.display_handle,
            "capabilities": list(self._capabilities),
            "remote_supervisor": dict(self._instance_info.get("remote_supervisor") or {}),
            "local_agents": self.get_local_agents_snapshot(),
            "local_agent_directory": self.get_local_agent_directory_state(),
            "local_network_profile": local_profile,
            "route_diagnostics": self.get_route_diagnostics(),
            "discovery": discovery,
            "credential": {
                "configured": bool(getattr(self, "_shared_token", None)),
                "generation": int(getattr(self, "_credential_generation", 1)),
                "last_reload_at": int(getattr(self, "_last_credential_reload_at", 0)),
                "rehandshake_required": bool(
                    getattr(self, "_force_handshake", False)
                    or (
                        getattr(self, "_shared_token", None)
                        and peer_trust_incomplete
                    )
                ),
                "configuration_state": str(
                    getattr(self, "_credential_config_state", "unknown")
                ),
                "configuration_error": str(
                    getattr(self, "_credential_config_error", "")
                ),
            },
            "peers": peers,
            "inflight_count": active_inflight_count,
            "inflight_total_count": total_inflight_count,
            "inflight_terminal_count": total_inflight_count - active_inflight_count,
            "max_allowed_ttl": self._max_allowed_ttl,
            "activity": dict(getattr(self, "_activity", {})),
            "peer_registry_activity": (
                self._peer_registry.activity_snapshot()
                if self._peer_registry is not None
                and callable(getattr(self._peer_registry, "activity_snapshot", None))
                else {}
            ),
        }

    def _count_activity(self, name: str, amount: int = 1) -> None:
        activity = getattr(self, "_activity", None)
        if activity is None:
            activity = self._activity = {}
        activity[name] = int(activity.get(name, 0) or 0) + int(amount)

    def _wake_control_loop(self) -> None:
        wakeup = getattr(self, "_control_wakeup", None)
        if wakeup is not None:
            wakeup.set()

    def _start_bootstrap_task(self, *, initial_delay: float = 0.0) -> bool:
        current = getattr(self, "_bootstrap_task", None)
        if current is not None and not current.done():
            return False
        task = asyncio.create_task(
            self._bootstrap_known_peers(initial_delay=initial_delay),
            name="remote-peer-bootstrap",
        )

        def _completed(completed: asyncio.Task) -> None:
            try:
                completed.result()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Remote peer bootstrap failed: %s", exc)
            self._wake_control_loop()

        task.add_done_callback(_completed)
        self._bootstrap_task = task
        return True

    @staticmethod
    def _peer_retry_backoff_seconds(peer) -> float:
        """Return bounded retry delay for a peer already known to be offline."""

        props = dict(getattr(peer, "properties", {}) or {})
        try:
            failures = max(0, int(props.get("consecutive_failures") or 0))
        except (TypeError, ValueError):
            failures = 0
        if failures < 2:
            return 0.0
        # One quick confirmation is retained. Continued failure backs off to
        # five minutes without creating another retry owner or timer task.
        return min(300.0, 30.0 * (2 ** min(failures - 2, 4)))

    def _peer_retry_due(self, peer, *, now: float | None = None) -> bool:
        delay = self._peer_retry_backoff_seconds(peer)
        if delay <= 0:
            return True
        props = dict(getattr(peer, "properties", {}) or {})
        try:
            last_failure = max(
                float(props.get("last_seen_error") or 0),
                float(props.get("last_handshake_at") or 0),
            )
        except (TypeError, ValueError):
            last_failure = 0.0
        if last_failure <= 0:
            return True
        return float(time.time() if now is None else now) - last_failure >= delay

    @staticmethod
    def _route_probe_key(instance_id: str, host: str, port: int) -> tuple[str, str, int]:
        return (
            str(instance_id or "").strip().upper(),
            str(host or "").strip().lower(),
            int(port or 0),
        )

    def _route_probe_allowed(
        self,
        instance_id: str,
        host: str,
        port: int,
        *,
        now: float | None = None,
    ) -> bool:
        state = getattr(self, "_route_probe_state", {}).get(
            self._route_probe_key(instance_id, host, port), {}
        )
        allowed = float(state.get("next_probe_at", 0.0) or 0.0) <= float(
            time.time() if now is None else now
        )
        if not allowed:
            self._count_activity("route_circuit_skips")
        return allowed

    def _record_route_probe(
        self,
        instance_id: str,
        host: str,
        port: int,
        *,
        ok: bool,
    ) -> None:
        key = self._route_probe_key(instance_id, host, port)
        states = getattr(self, "_route_probe_state", None)
        if states is None:
            states = self._route_probe_state = {}
        self._count_activity("route_probes")
        if ok:
            states.pop(key, None)
            routes = getattr(self, "_last_successful_routes", None)
            if routes is None:
                routes = self._last_successful_routes = {}
            routes[key[0]] = (str(host), int(port))
            return
        previous = states.get(key, {})
        failures = int(previous.get("failures", 0) or 0) + 1
        # Five seconds permits quick recovery from a transient loss; repeated
        # failures open the endpoint circuit for at most five minutes.
        delay = min(300.0, 5.0 * (2 ** min(failures - 1, 6)))
        states[key] = {
            "failures": float(failures),
            "next_probe_at": time.time() + delay,
        }

    def _ordered_candidate_hosts(
        self,
        instance_id: str,
        port: int,
        hosts: list[str],
    ) -> list[str]:
        ordered = list(dict.fromkeys(str(host) for host in hosts if str(host).strip()))
        preferred = getattr(self, "_last_successful_routes", {}).get(
            str(instance_id or "").strip().upper()
        )
        states = getattr(self, "_route_probe_state", {})
        original_order = {host: index for index, host in enumerate(ordered)}

        def rank(host: str) -> tuple[int, float, int]:
            state = states.get(self._route_probe_key(instance_id, host, port))
            if state:
                # An address that failed most recently follows unfailed
                # alternatives even after its circuit becomes eligible again.
                # If every address has failed, the oldest failure is retried
                # first so one normal maintenance probe rotates fairly.
                return (
                    2,
                    float(state.get("next_probe_at", 0.0) or 0.0),
                    original_order[host],
                )
            if (
                preferred
                and int(preferred[1]) == int(port)
                and preferred[0] == host
            ):
                return (0, 0.0, original_order[host])
            return (1, 0.0, original_order[host])

        return sorted(ordered, key=rank)

    def _eligible_candidate_hosts(
        self,
        instance_id: str,
        port: int,
        hosts: list[str],
    ) -> list[str]:
        return [
            host
            for host in self._ordered_candidate_hosts(instance_id, port, hosts)
            if self._route_probe_allowed(instance_id, host, int(port))
        ]

    def _select_candidate_host(
        self,
        instance_id: str,
        port: int,
        hosts: list[str],
    ) -> str:
        candidates = self._eligible_candidate_hosts(instance_id, port, hosts)
        return candidates[0] if candidates else ""

    def reload_shared_token(self, token: str | None) -> bool:
        """Adopt a credential change and invalidate every established trust result."""
        normalized = str(token or "").strip() or None
        if normalized == self._shared_token:
            return False
        self._shared_token = normalized
        self._credential_generation += 1
        self._last_credential_reload_at = int(time.time())
        self._force_handshake = True
        if self._peer_registry:
            for peer in self._peer_registry.get_peers():
                self._peer_registry.mark_handshake_result(
                    peer.instance_id,
                    state="rehydrate_required",
                )
        self._wake_control_loop()
        return True

    def record_shared_token_config_state(self, state: str, error: str = "") -> None:
        allowed_states = {
            "absent",
            "configured",
            "configured_environment",
            "configured_file",
            "invalid",
        }
        normalized = str(state or "unknown").strip().lower()
        previous = (
            getattr(self, "_credential_config_state", "unknown"),
            getattr(self, "_credential_config_error", ""),
        )
        self._credential_config_state = normalized if normalized in allowed_states else "unknown"
        # The loader emits classifications only; never surface exception text or bytes.
        self._credential_config_error = str(error or "")[:120]
        if previous != (self._credential_config_state, self._credential_config_error):
            self._wake_control_loop()

    @property
    def display_handle(self) -> str:
        return f"@{str(self._instance_info.get('instance_id', 'hashi')).lower()}"

    def _local_network_profile(self) -> dict:
        from remote.peer.base import PeerInfo

        info = PeerInfo(
            instance_id=str(self._instance_info.get("instance_id") or "HASHI"),
            display_name=str(self._instance_info.get("display_name") or self._instance_info.get("instance_id") or "HASHI"),
            host=str(self._instance_info.get("api_host") or "127.0.0.1"),
            port=int(self._instance_info.get("remote_port") or 0),
            workbench_port=int(self._instance_info.get("workbench_port") or DEFAULT_WORKBENCH_PORT),
            platform=str(self._instance_info.get("platform") or "unknown"),
            hashi_version=str(self._instance_info.get("hashi_version") or "unknown"),
            display_handle=self.display_handle,
            protocol_version=PROTOCOL_VERSION,
            capabilities=list(self._capabilities),
        )
        try:
            from remote.peer.lan import build_local_network_profile
        except ModuleNotFoundError:
            host_identity = _normalize_identity(socket.gethostname())
            return {
                "host_identity": host_identity,
                "environment_kind": str(info.platform or "unknown").lower(),
                "address_candidates": [{"host": "127.0.0.1", "scope": "same_host", "source": "fallback"}],
                "observed_candidates": [{"host": "127.0.0.1", "scope": "same_host", "source": "fallback"}],
            }
        return build_local_network_profile(info)

    def _core_online(self) -> bool:
        # Directory and health rendering run on Remote's HTTP event loop.  A
        # cold Core can expose many local interface candidates, so probing all
        # of them here would make even /health wait on synchronous socket
        # timeouts.  Only publish the last asynchronously observed state.
        _cached_at, cached_value = getattr(
            self, "_core_health_cache", (0.0, False)
        )
        return bool(cached_value)

    async def _refresh_core_online(self) -> bool:
        def probe() -> bool:
            return any(
                self._probe_local_workbench(host, port, timeout=0.4)
                for host, port in self._local_workbench_routes()
            )

        ok = bool(await asyncio.to_thread(probe))
        self._core_health_cache = (time.time(), ok)
        return ok

    def _local_workbench_routes(self) -> list[tuple[str, int]]:
        """Resolve the current local Workbench receipt before config fallback."""

        routes: list[tuple[str, int]] = []

        def add(host: Any, port: Any) -> None:
            text = str(host or "").strip()
            try:
                number = int(port or 0)
            except (TypeError, ValueError):
                return
            route = (text, number)
            if text and 1 <= number <= 65535 and route not in routes:
                routes.append(route)

        instance_id = str(
            (getattr(self, "_instance_info", {}) or {}).get("instance_id") or ""
        ).strip().upper()
        root = getattr(self, "_hashi_root", None)
        if instance_id and root is not None:
            try:
                endpoint = load_service_endpoint(
                    Path(root) / "state" / "service_endpoints.json",
                    "workbench",
                    expected_instance=instance_id,
                )
                add(endpoint.host, endpoint.port)
                for host in local_http_hosts():
                    add(host, endpoint.port)
            except (ServiceEndpointError, TypeError, ValueError):
                pass
        try:
            configured_port = int(
                (getattr(self, "_instance_info", {}) or {}).get("workbench_port")
                or getattr(self, "_workbench_port", DEFAULT_WORKBENCH_PORT)
                or DEFAULT_WORKBENCH_PORT
            )
        except (TypeError, ValueError):
            configured_port = DEFAULT_WORKBENCH_PORT
        for host in local_http_hosts():
            add(host, configured_port)
        return routes

    def _probe_local_workbench(
        self,
        host: str,
        port: int,
        *,
        timeout: float = 0.6,
    ) -> bool:
        """Require the exact local instance identity, not merely an open port."""

        key = (str(host), int(port))
        now = time.monotonic()
        cache = getattr(self, "_workbench_identity_cache", {})
        cached = cache.get(key)
        if cached is not None and now - cached[0] <= 1.0:
            return cached[1]
        expected = str(
            (getattr(self, "_instance_info", {}) or {}).get("instance_id") or ""
        ).strip().upper()
        ok = False
        if expected:
            try:
                health = self._get_json(
                    local_http_url(port, "/api/health", host=host),
                    timeout=timeout,
                )
                actual = str(health.get("instance_id") or "").strip().upper()
                endpoint = health.get("workbench_endpoint")
                endpoint_owner = (
                    str(endpoint.get("instance_id") or "").strip().upper()
                    if isinstance(endpoint, dict)
                    else actual
                )
                ok = (
                    health.get("ok") is True
                    and actual == expected
                    and endpoint_owner == expected
                )
            except Exception:
                ok = False
        cache[key] = (now, ok)
        self._workbench_identity_cache = cache
        return ok

    def _agent_snapshot_version(self, raw: bytes) -> str:
        """Content-only identity of the agent directory file.

        File metadata (mtime/size) is intentionally excluded so a same-length
        content edit with restored timestamps still yields a new version, while
        a pure metadata touch does not.
        """
        return hashlib.sha256(raw).hexdigest()[:16]

    _DIRECTORY_ALERT_WINDOW_SECONDS = 300
    _TRUSTWORTHY_DIRECTORY_STATES = frozenset({"fresh", "stale"})

    @staticmethod
    def _describe_os_error(exc: BaseException) -> str:
        parts = [type(exc).__name__]
        errno_value = getattr(exc, "errno", None)
        if errno_value is not None:
            parts.append(f"errno={errno_value}")
        winerror = getattr(exc, "winerror", None)
        if winerror is not None:
            parts.append(f"winerror={winerror}")
        return " ".join(parts)

    @classmethod
    def _classify_directory_read_error(cls, exc: BaseException) -> tuple[str, str]:
        """Map an agents.json read failure onto a stable, non-sensitive code."""
        if isinstance(exc, PermissionError):
            return "permission_denied", cls._describe_os_error(exc)
        if isinstance(exc, FileNotFoundError):
            return "missing", cls._describe_os_error(exc)
        if isinstance(exc, json.JSONDecodeError):
            return "invalid_json", f"JSONDecodeError line={exc.lineno} column={exc.colno}"
        if isinstance(exc, UnicodeDecodeError):
            return "invalid_json", f"UnicodeDecodeError reason={exc.reason}"
        if isinstance(exc, (TypeError, KeyError)):
            # Readable file, unusable directory structure. Report it as an
            # unreadable configuration instead of a valid empty directory.
            return "invalid_json", f"{type(exc).__name__}: {exc}"
        if isinstance(exc, OSError):
            return "read_error", cls._describe_os_error(exc)
        return "read_error", type(exc).__name__

    def _agent_directory_state(
        self,
        *,
        agents_readable: bool,
        core_online: bool,
        has_cache: bool,
        error_code: str = "",
    ) -> str:
        """Name the directory state by its real cause.

        ``core_offline`` is reserved for "Core is down and we hold no data".
        A read failure while Core answers must never masquerade as that.
        """
        if agents_readable:
            return "fresh" if core_online else "stale"
        if has_cache:
            return "stale"
        if core_online:
            return "config_missing" if error_code == "missing" else "config_unreadable"
        return "core_offline"

    def _agent_directory_meta(
        self,
        *,
        version: str,
        directory_state: str,
        error_code: str = "",
        detail: str = "",
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "version": version,
            "directory_state": directory_state,
            "updated_at": int(time.time()),
        }
        if error_code:
            meta["error_code"] = error_code
            meta["error_detail"] = detail
            meta["retryable"] = True
        return meta

    def _note_directory_read_failure(
        self,
        *,
        path: Path,
        error_code: str,
        detail: str,
        directory_state: str,
    ) -> None:
        """Warn about an unreadable directory at most once per window."""
        key = (str(path), error_code, directory_state)
        now = time.time()
        alerts = getattr(self, "_directory_alert_state", None)
        if alerts is None:
            alerts = self._directory_alert_state = {}
        entry = dict(alerts.get(key) or {})
        suppressed = int(entry.get("suppressed") or 0)
        last_logged_at = float(entry.get("last_logged_at") or 0.0)
        if last_logged_at and (now - last_logged_at) < self._DIRECTORY_ALERT_WINDOW_SECONDS:
            entry["suppressed"] = suppressed + 1
            alerts[key] = entry
            return
        alerts[key] = {"last_logged_at": now, "suppressed": 0}
        logger.warning(
            "Agent directory unreadable: state=%s error_code=%s path=%s detail=%s suppressed_since_last_warning=%d",
            directory_state,
            error_code,
            path,
            detail,
            suppressed,
        )

    def get_local_agent_directory_state(self) -> dict[str, Any]:
        if not hasattr(self, "_agent_snapshot_meta"):
            self._agent_snapshot_meta = {"version": "", "directory_state": "core_offline", "updated_at": 0}
        self.get_local_agents_snapshot()
        return dict(self._agent_snapshot_meta)

    def get_cached_local_agent_directory_state(self) -> dict[str, Any]:
        """Project the last owner-refreshed directory state without new I/O."""

        return dict(
            getattr(
                self,
                "_agent_snapshot_meta",
                {
                    "version": "",
                    "directory_state": "core_offline",
                    "updated_at": 0,
                },
            )
        )

    def _publish_directory_read_failure(
        self,
        *,
        agents_path: Path,
        error_code: str,
        detail: str,
        core_online: bool,
        cache: list[dict],
    ) -> list[dict]:
        """Report a directory we could not read without adopting it as baseline.

        Nothing from a failed read may become the new signature: otherwise the
        next call would take the fast path and call a corrupt file ``fresh``.
        """
        self._last_agent_file_signature = None
        directory_state = self._agent_directory_state(
            agents_readable=False,
            core_online=core_online,
            has_cache=bool(cache),
            error_code=error_code,
        )
        # Warn on the actual read error, not on the derived state: a directory
        # that degrades to ``stale`` behind a usable cache is still a fault
        # worth seeing. Only a genuinely absent file on a first run stays
        # quiet -- once a directory has been read, its disappearance is news.
        if error_code != "missing" or cache:
            self._note_directory_read_failure(
                path=agents_path,
                error_code=error_code,
                detail=detail,
                directory_state=directory_state,
            )
        snapshot = [dict(item, directory_state=directory_state) for item in cache]
        self._agent_snapshot_meta = self._agent_directory_meta(
            version=getattr(self, "_last_agent_snapshot_version", ""),
            directory_state=directory_state,
            error_code="" if directory_state == "core_offline" else error_code,
            detail=detail,
        )
        self._last_agent_directory_state = directory_state
        return snapshot

    def _project_cached_snapshot(
        self,
        cache: list[dict],
        *,
        core_online: bool,
        version: str,
        signature: tuple[int, int],
    ) -> list[dict]:
        """Reuse a snapshot whose content this process already verified."""
        self._last_agent_file_signature = signature
        self._last_agent_snapshot_version = version
        directory_state = self._agent_directory_state(
            agents_readable=True, core_online=core_online, has_cache=True
        )
        snapshot = [dict(item, directory_state=directory_state) for item in cache]
        self._agent_snapshot_cache = snapshot
        self._agent_snapshot_meta = {
            "version": version,
            "directory_state": directory_state,
            "updated_at": int(time.time()),
        }
        self._last_agent_directory_state = directory_state
        return snapshot

    @staticmethod
    def _build_agent_snapshot(
        data: Any,
        *,
        version: str,
        directory_state: str,
        instance_id: str,
    ) -> list[dict]:
        """Project agents.json, rejecting a directory we cannot trust.

        Structure is validated here so a malformed file fails as a directory
        read fault instead of escaping the handler as an unstructured 500.
        """
        if not isinstance(data, dict):
            raise TypeError("agents.json root is not an object")
        agents = data.get("agents", [])
        if agents is None:
            raise TypeError("agents field is null")
        if not isinstance(agents, list):
            raise TypeError(f"agents field is {type(agents).__name__}, not a list")
        snapshot: list[dict] = []
        for agent in agents:
            if not isinstance(agent, dict):
                raise TypeError("agent entry is not an object")
            name = agent.get("name")
            if not isinstance(name, str) or not name.strip():
                raise TypeError("agent entry has no usable name")
            if not agent.get("is_active", True):
                continue
            snapshot.append(
                {
                    "agent_name": name,
                    "agent_address": f"{name}@{instance_id.lower()}",
                    "display_name": agent.get("display_name", name),
                    "is_active": True,
                    "directory_state": directory_state,
                    "updated_at": int(time.time()),
                    "agent_snapshot_version": version,
                }
            )
        return snapshot

    def get_local_agents_snapshot(self, *, refresh: bool = False) -> list[dict]:
        if not getattr(self, "_hashi_root", None):
            self._agent_snapshot_meta = {"version": "", "directory_state": "core_offline", "updated_at": int(time.time())}
            return []
        agents_path = self._hashi_root / "agents.json"
        core_online = self._core_online()
        cache = list(getattr(self, "_agent_snapshot_cache", []) or [])
        # Path.exists() propagates a denied stat() on supported Pythons, so ask
        # for the metadata directly and classify whatever comes back: a denied
        # location is not a missing file.
        try:
            stat = agents_path.stat()
        except Exception as exc:
            error_code, detail = self._classify_directory_read_error(exc)
            return self._publish_directory_read_failure(
                agents_path=agents_path,
                error_code=error_code,
                detail=detail,
                core_online=core_online,
                cache=cache,
            )
        signature = (int(stat.st_mtime_ns), int(stat.st_size))
        last_version = getattr(self, "_last_agent_snapshot_version", "")
        if (
            not refresh
            and signature == getattr(self, "_last_agent_file_signature", None)
            and last_version
        ):
            return self._project_cached_snapshot(
                cache, core_online=core_online, version=last_version, signature=signature
            )
        try:
            raw = agents_path.read_bytes()
            self._count_activity("agent_snapshot_file_reads")
            version = self._agent_snapshot_version(raw)
            if refresh and last_version and version == last_version:
                # Owner refresh verified the content is unchanged: project the
                # cached snapshot without re-parsing JSON.
                return self._project_cached_snapshot(
                    cache, core_online=core_online, version=version, signature=signature
                )
            data = json.loads(raw.decode("utf-8-sig"))
            directory_state = self._agent_directory_state(
                agents_readable=True, core_online=core_online, has_cache=bool(cache)
            )
            snapshot = self._build_agent_snapshot(
                data,
                version=version,
                directory_state=directory_state,
                instance_id=str(self._instance_info.get("instance_id", "HASHI")),
            )
        except Exception as exc:
            error_code, detail = self._classify_directory_read_error(exc)
            return self._publish_directory_read_failure(
                agents_path=agents_path,
                error_code=error_code,
                detail=detail,
                core_online=core_online,
                cache=cache,
            )
        # Publish the new baseline only after the whole directory parsed.
        self._last_agent_file_signature = signature
        self._last_agent_snapshot_version = version
        self._agent_snapshot_cache = [dict(item) for item in snapshot]
        self._agent_snapshot_meta = self._agent_directory_meta(
            version=version,
            directory_state=directory_state,
        )
        self._last_agent_directory_state = directory_state
        return snapshot

    def local_agent_directory_is_trustworthy(self) -> bool:
        """Whether the cached projection may answer "this agent does not exist"."""
        state = str(
            self.get_cached_local_agent_directory_state().get("directory_state") or ""
        )
        return state in self._TRUSTWORTHY_DIRECTORY_STATES

    def _directory_unavailable_error(self, *, payload: dict) -> dict:
        """503 body for "the local directory cannot answer right now"."""
        directory = self.get_cached_local_agent_directory_state()
        directory_state = str(directory.get("directory_state") or "unknown")
        instance_id = str(self._instance_info.get("instance_id") or "")
        error = self._error_payload(
            "directory_unavailable",
            f"Agent directory on {instance_id} is not readable ({directory_state}); retry once it recovers",
            retryable=True,
            payload=payload,
        )
        error["body"]["details"] = {
            "directory_state": directory_state,
            "directory_error_code": str(directory.get("error_code") or ""),
        }
        return error

    def _refresh_local_agent_snapshot_if_changed(self) -> bool:
        if not getattr(self, "_hashi_root", None):
            return False
        previous = getattr(self, "_last_agent_snapshot_version", "")
        previous_state = getattr(self, "_last_agent_directory_state", "")
        self.get_local_agents_snapshot(refresh=True)
        current = getattr(self, "_last_agent_snapshot_version", "")
        current_state = str((getattr(self, "_agent_snapshot_meta", {}) or {}).get("directory_state") or "")
        changed = bool(previous and current and (previous != current or previous_state != current_state))
        self._last_agent_directory_state = current_state
        if changed:
            self._force_handshake = True
            self._wake_control_loop()
            logger.info("Agent directory snapshot changed: %s/%s -> %s/%s", previous, previous_state, current, current_state)
        return changed

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # Seed the cache once. Thereafter the protocol control loop is the sole
        # directory-refresh owner; discovery advertising reads this projection
        # instead of duplicating Core health and agents.json work.
        self._refresh_local_agent_snapshot_if_changed()
        self._last_agent_snapshot_check = time.time()
        # Reset any stale handshake_in_progress states left over from a previous run.
        # These would otherwise block the handshake cycle indefinitely.
        if self._peer_registry:
            for peer in self._peer_registry.get_peers():
                state = str((peer.properties or {}).get("handshake_state") or "")
                if state == "handshake_in_progress":
                    self._peer_registry.mark_handshake_result(peer.instance_id, state="handshake_pending")
        # Bootstrap known peers from instances.json before first handshake cycle.
        # This ensures peers are reachable even when mDNS multicast fails
        # (e.g. WSL2 → physical LAN boundary).
        self._last_bootstrap_run = time.time()
        self._control_wakeup.clear()
        self._start_bootstrap_task(initial_delay=2.0)
        self._task = asyncio.create_task(self._control_loop())

    async def stop(self) -> None:
        self._running = False
        self._wake_control_loop()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        control_maintenance = getattr(self, "_control_maintenance_task", None)
        if control_maintenance:
            control_maintenance.cancel()
            await asyncio.gather(control_maintenance, return_exceptions=True)
            self._control_maintenance_task = None
        if self._bootstrap_task:
            self._bootstrap_task.cancel()
            await asyncio.gather(self._bootstrap_task, return_exceptions=True)
            self._bootstrap_task = None

    async def _bootstrap_known_peers(self, *, initial_delay: float = 0.0) -> None:
        """
        Probe unregistered peers listed in instances.json and register reachable ones.

        This is a fallback for environments where mDNS multicast doesn't cross
        network boundaries (e.g. WSL2 to physical LAN). Any instance that has
        a remote_port and a reachable host is injected into the peer registry so
        the normal handshake cycle can then proceed with it. Once a peer is in
        the registry, liveness and handshake are its sole recovery owners; they
        already consume current route candidates and apply peer/endpoint backoff.
        """
        if initial_delay > 0:
            await asyncio.sleep(initial_delay)  # Give discovery backends a moment before first bootstrap
        self._count_activity("bootstrap_runs")
        self._last_bootstrap_run = time.time()
        local_id = str(self._instance_info.get("instance_id") or "").upper()
        instances = self._dedupe_bootstrap_instances(self._load_instances())
        live_endpoints = read_live_endpoints(self._hashi_root) if instances else {}
        semaphore = asyncio.Semaphore(_BOOTSTRAP_CONCURRENCY)

        async def probe_entry(key: str, entry: dict) -> None:
            if not isinstance(entry, dict):
                return
            instance_id = str(entry.get("instance_id") or key).upper()
            if not is_valid_instance_id(instance_id):
                logger.debug("Bootstrap: skipping invalid instance identity from seed: %s", instance_id or key)
                return
            if instance_id == local_id:
                return
            existing_peer = self._peer_registry.get_peer(instance_id) if self._peer_registry else None
            if existing_peer:
                self._count_activity("bootstrap_known_peer_skips")
                return
            live_entry = live_endpoints.get(instance_id.lower(), {})
            probe_ports = self._bootstrap_probe_ports(entry, live_entry)
            if not probe_ports:
                logger.debug("Bootstrap: %s has no live or fallback probe ports, skipping", instance_id)
                return
            seen_hosts = self._candidate_hosts_for_entry(entry)
            routes: list[tuple[str, int]] = []
            for remote_port in probe_ports:
                for host in self._ordered_candidate_hosts(
                    instance_id, int(remote_port), seen_hosts
                ):
                    route = (host, int(remote_port))
                    if route not in routes and self._route_probe_allowed(
                        instance_id, host, int(remote_port)
                    ):
                        routes.append(route)
            preferred = getattr(self, "_last_successful_routes", {}).get(instance_id)
            if preferred in routes:
                routes.remove(preferred)
                routes.insert(0, preferred)
            async with semaphore:
                deadline = (
                    asyncio.get_running_loop().time()
                    + _BOOTSTRAP_INSTANCE_BUDGET_SECONDS
                )
                for host, remote_port in routes[:_BOOTSTRAP_MAX_ROUTE_PROBES]:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    probe_timeout = max(0.1, min(2.0, remaining))
                    reachable = await asyncio.to_thread(
                        self._probe_instance_route,
                        host,
                        int(remote_port),
                        instance_id,
                        timeout=probe_timeout,
                    )
                    self._record_route_probe(
                        instance_id,
                        host,
                        int(remote_port),
                        ok=bool(reachable),
                    )
                    if not reachable:
                        continue
                    from remote.peer.base import PeerInfo
                    peer = PeerInfo(
                        instance_id=instance_id,
                        display_name=str(live_entry.get("display_name") or entry.get("display_name") or instance_id),
                        host=host,
                        port=int(remote_port),
                        workbench_port=int(
                            live_entry.get("workbench_port")
                            or entry.get("workbench_port")
                            or DEFAULT_WORKBENCH_PORT
                        ),
                        platform=str(live_entry.get("platform") or entry.get("platform") or "unknown"),
                        hashi_version=str(entry.get("hashi_version") or "unknown"),
                        display_handle=f"@{instance_id.lower()}",
                        protocol_version=str(live_entry.get("protocol_version") or entry.get("protocol_version") or "1.0"),
                        capabilities=list(live_entry.get("capabilities") or entry.get("capabilities") or []),
                        properties={
                            "discovery": "bootstrap",
                            "live_endpoint_source": "cache" if live_entry else "seed",
                            "address_candidates": list(entry.get("address_candidates") or []),
                            "observed_candidates": list(entry.get("observed_candidates") or []),
                            "host_identity": _normalize_identity(live_entry.get("host_identity") or entry.get("host_identity") or ""),
                            "environment_kind": str(live_entry.get("environment_kind") or entry.get("environment_kind") or "").strip().lower(),
                        },
                    )
                    if self._peer_registry:
                        self._peer_registry.on_peers_changed([peer])
                        logger.info("Bootstrap: registered %s @ %s:%d", instance_id, host, int(remote_port))
                    self._wake_control_loop()
                    return
            logger.debug("Bootstrap: %s routes=%s not reachable", instance_id, routes[:_BOOTSTRAP_MAX_ROUTE_PROBES])

        await asyncio.gather(*(
            probe_entry(key, entry) for key, entry in instances.items()
        ))

    def _bootstrap_probe_ports(self, entry: dict, live_entry: dict | None = None) -> list[int]:
        ports: list[int] = []

        def add(value: Any) -> None:
            try:
                port = int(value or 0)
            except Exception:
                return
            if port > 0 and port not in ports:
                ports.append(port)

        live = live_entry or {}
        add(live.get("port"))
        add(live.get("remote_port"))
        add(entry.get("announced_port"))
        add(entry.get("remote_port"))
        platform = str(live.get("platform") or entry.get("platform") or "").strip().lower()
        environment = str(live.get("environment_kind") or entry.get("environment_kind") or "").strip().lower()
        if platform in {"windows", "linux", "darwin", "macos"} or environment in {"windows", "linux", "darwin", "macos"}:
            add(DEFAULT_REMOTE_PORT)
        return ports

    def _bootstrap_entry_score(self, entry: dict) -> tuple[int, int, str]:
        caps = list(entry.get("capabilities") or [])
        try:
            protocol = int(float(entry.get("protocol_version") or 0) * 100)
        except Exception:
            protocol = 0
        score = 0
        score += protocol
        score += len(caps) * 10
        if _normalize_identity(entry.get("host_identity") or ""):
            score += 25
        if str(entry.get("environment_kind") or "").strip().lower():
            score += 10
        if entry.get("same_host_loopback"):
            score += 5
        return score, len(caps), str(entry.get("instance_id") or "").upper()

    def _bootstrap_entry_primary_host(self, entry: dict) -> str:
        if not isinstance(entry, dict):
            return ""
        for key in ("lan_ip", "api_host", "tailscale_ip"):
            host = str(entry.get(key) or "").strip().lower()
            if host and host not in {"127.0.0.1", "localhost", "0.0.0.0"}:
                return host
        for item in entry.get("address_candidates") or []:
            if not isinstance(item, dict):
                continue
            host = str(item.get("host") or "").strip().lower()
            scope = str(item.get("scope") or "").strip().lower()
            if host and host not in {"127.0.0.1", "localhost", "0.0.0.0"} and scope in {"lan", "peer", "overlay", "routable"}:
                return host
        hosts = self._candidate_hosts_for_entry(entry)
        for host in hosts:
            host = str(host or "").strip().lower()
            if host and host not in {"127.0.0.1", "localhost", "0.0.0.0"}:
                return host
        return ""

    def _bootstrap_entry_endpoint_key(self, entry: dict) -> tuple[str, int, int] | None:
        if not isinstance(entry, dict):
            return None
        remote_port = int(entry.get("remote_port") or 0)
        if remote_port <= 0:
            return None
        workbench_port = int(entry.get("workbench_port") or DEFAULT_WORKBENCH_PORT)
        primary_host = self._bootstrap_entry_primary_host(entry)
        if not primary_host:
            return None
        return primary_host, remote_port, workbench_port

    def _dedupe_bootstrap_instances(self, instances: dict) -> dict:
        if not isinstance(instances, dict):
            return {}
        # One instance identity owns one bootstrap candidate.  Multiple legacy
        # aliases/addresses for the same instance must not each impose their
        # own synchronous timeout budget.
        best_by_instance: dict[str, tuple[str, dict]] = {}
        for key, entry in instances.items():
            if not isinstance(entry, dict):
                continue
            iid = str(entry.get("instance_id") or key).strip().upper()
            chosen = best_by_instance.get(iid)
            if chosen is None or self._bootstrap_entry_score(entry) > self._bootstrap_entry_score(chosen[1]):
                best_by_instance[iid] = (key, entry)
        instance_keys = {key for key, _entry in best_by_instance.values()}
        best_by_endpoint: dict[tuple[str, int, int], tuple[str, dict]] = {}
        for key, entry in instances.items():
            if not isinstance(entry, dict) or key not in instance_keys:
                continue
            endpoint_key = self._bootstrap_entry_endpoint_key(entry)
            if endpoint_key is None:
                continue
            chosen = best_by_endpoint.get(endpoint_key)
            if chosen is None or self._bootstrap_entry_score(entry) > self._bootstrap_entry_score(chosen[1]):
                best_by_endpoint[endpoint_key] = (key, entry)
        keep_keys = {key for key, _entry in best_by_endpoint.values()}
        deduped: dict[str, dict] = {}
        for key, entry in instances.items():
            if not isinstance(entry, dict):
                continue
            if key not in instance_keys:
                continue
            endpoint_key = self._bootstrap_entry_endpoint_key(entry)
            if endpoint_key is not None and key not in keep_keys:
                instance_id = str(entry.get("instance_id") or key).upper()
                winner = best_by_endpoint[endpoint_key][1]
                winner_id = str(winner.get("instance_id") or best_by_endpoint[endpoint_key][0]).upper()
                logger.info("Bootstrap: skipping duplicate alias %s in favor of %s", instance_id, winner_id)
                continue
            deduped[key] = entry
        return deduped

    def _start_control_maintenance_task(
        self,
        *,
        run_core_health: bool,
        run_liveness: bool,
        run_handshake: bool,
    ) -> bool:
        current = getattr(self, "_control_maintenance_task", None)
        if current is not None and not current.done():
            return False
        if not run_core_health and not run_liveness and not run_handshake:
            return False
        self._control_maintenance_task = asyncio.create_task(
            self._run_control_maintenance(
                run_core_health=run_core_health,
                run_liveness=run_liveness,
                run_handshake=run_handshake,
            ),
            name="remote-control-maintenance",
        )
        return True

    async def _run_control_maintenance(
        self,
        *,
        run_core_health: bool,
        run_liveness: bool,
        run_handshake: bool,
    ) -> None:
        """Run slow control probes outside the message-processing critical path."""
        try:
            if run_core_health:
                self._count_activity("core_health_checks")
                try:
                    await self._refresh_core_online()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Local Workbench health maintenance failed: %s", exc)
                finally:
                    _checked_at, online = getattr(
                        self, "_core_health_cache", (0.0, False)
                    )
                    self._core_health_cache = (time.time(), bool(online))
            if run_liveness:
                try:
                    attempts = await self._refresh_peer_liveness_once()
                    if attempts:
                        self._count_activity("liveness_runs")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Remote peer liveness maintenance failed: %s", exc)
                finally:
                    self._last_refresh_run = time.time()
            if run_handshake or getattr(self, "_force_handshake", False):
                try:
                    attempts = await self._handshake_once()
                    if attempts:
                        self._count_activity("handshake_runs")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Remote peer handshake maintenance failed: %s", exc)
                finally:
                    self._last_handshake_run = time.time()
        finally:
            if (
                getattr(self, "_control_maintenance_task", None)
                is asyncio.current_task()
            ):
                self._control_maintenance_task = None
            self._wake_control_loop()

    async def _control_loop(self) -> None:
        while self._running:
            wakeup = getattr(self, "_control_wakeup", None)
            if wakeup is None:
                wakeup = self._control_wakeup = asyncio.Event()
            wakeup.clear()
            active_inflight = False
            try:
                self._count_activity("control_wakeups")
                now = time.time()
                if now - self._last_bootstrap_run >= self._bootstrap_retry_seconds:
                    self._start_bootstrap_task()
                    self._last_bootstrap_run = now
                core_health_cache = getattr(
                    self, "_core_health_cache", (0.0, False)
                )
                self._start_control_maintenance_task(
                    run_core_health=now - float(core_health_cache[0]) >= 30,
                    run_liveness=now - self._last_refresh_run >= 120,
                    run_handshake=(
                        getattr(self, "_force_handshake", False)
                        or now - self._last_handshake_run >= 30
                    ),
                )
                if now - getattr(self, "_last_agent_snapshot_check", 0.0) >= 30:
                    self._count_activity("agent_snapshot_checks")
                    self._refresh_local_agent_snapshot_if_changed()
                    self._last_agent_snapshot_check = now
                active_inflight = any(
                    str((item or {}).get("state") or "")
                    not in TERMINAL_INFLIGHT_STATES
                    or bool((item or {}).get("delivery_status_pending"))
                    for item in getattr(self, "_inflight", {}).values()
                )
                if active_inflight or now - getattr(self, "_last_superloop_review", 0.0) >= 30:
                    self._count_activity("inflight_cycles")
                    await self._process_inflight_once()
                    self._last_superloop_review = now
            except Exception as exc:
                logger.warning("Protocol control loop failed: %s", exc)
            if not self._running:
                break
            try:
                await asyncio.wait_for(
                    wakeup.wait(),
                    timeout=0.5 if active_inflight else self._poll_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass

    async def _refresh_peer_liveness_once(self) -> int:
        if not self._peer_registry:
            return 0
        semaphore = asyncio.Semaphore(4)

        async def refresh(peer) -> bool | None:
            async with semaphore:
                return await self._refresh_single_peer_liveness(peer)

        results = await asyncio.gather(
            *(refresh(peer) for peer in self._peer_registry.get_peers())
        )
        return sum(result is not None for result in results)

    async def _refresh_single_peer_liveness(
        self, peer, *, timeout: float = 4
    ) -> bool | None:
        if not self._peer_registry or peer is None:
            return False
        if not self._peer_retry_due(peer):
            self._count_activity("liveness_backoff_skips")
            return None
        ordered_hosts = self._ordered_candidate_hosts(
            peer.instance_id,
            int(peer.port),
            self._candidate_hosts_for_peer(peer),
        )
        selected_host = self._select_candidate_host(
            peer.instance_id, int(peer.port), ordered_hosts
        )
        candidate_hosts = [selected_host] if selected_host else []
        if not candidate_hosts:
            return None
        last_exc = None
        refreshed = False
        attempted = False
        for host in candidate_hosts:
            attempted = True
            for url in self._candidate_urls(host, peer.port, "/health"):
                try:
                    health = await asyncio.get_running_loop().run_in_executor(
                        None,
                        lambda u=url: self._get_json(u, timeout=timeout),
                    )
                    if not health or not health.get("ok", True):
                        continue
                    instance = health.get("instance") or {}
                    remote_instance = str(instance.get("instance_id") or peer.instance_id).strip().upper()
                    if remote_instance and remote_instance != peer.instance_id.upper():
                        logger.debug("Liveness refresh ignored mismatched peer %s via %s", remote_instance, url)
                        continue
                    network_profile = health.get("local_network_profile") or {}
                    remote_port = int(instance.get("remote_port") or peer.port or 0)
                    workbench_port = int(
                        instance.get("workbench_port")
                        or peer.workbench_port
                        or DEFAULT_WORKBENCH_PORT
                    )
                    self._peer_registry.mark_refresh_result(
                        peer.instance_id,
                        ok=True,
                        host=host,
                        port=remote_port,
                        workbench_port=workbench_port,
                        address_candidates=list(network_profile.get("address_candidates") or []),
                        observed_candidates=list(network_profile.get("observed_candidates") or []),
                        host_identity=str(network_profile.get("host_identity") or ""),
                        environment_kind=str(network_profile.get("environment_kind") or ""),
                    )
                    self._record_route_probe(
                        peer.instance_id, host, int(peer.port), ok=True
                    )
                    refreshed = True
                    break
                except Exception as exc:
                    last_exc = exc
                    logger.debug("Liveness refresh: %s via %s failed: %s", peer.instance_id, url, exc)
            if not refreshed:
                self._record_route_probe(
                    peer.instance_id, host, int(peer.port), ok=False
                )
            if refreshed:
                break
        if not refreshed and attempted:
            self._peer_registry.mark_refresh_result(
                peer.instance_id,
                ok=False,
                last_error=str(last_exc or f"all health probes failed: {candidate_hosts}"),
            )
        return refreshed

    async def refresh_peer_liveness_for_status(
        self,
        *,
        max_age_seconds: int = 75,
        timeout: float = 1.0,
        max_peers: int = 6,
    ) -> dict[str, Any]:
        """Refresh stale/offline peer liveness before rendering operator status."""
        if not self._peer_registry:
            return {"checked": 0, "refreshed": 0, "skipped": 0}
        now = int(time.time())
        checked = 0
        refreshed = 0
        skipped = 0
        for peer in self._peer_registry.get_peers():
            props = peer.properties or {}
            live_status = str(props.get("live_status") or "").strip().lower()
            try:
                last_seen_ok = int(props.get("last_seen_ok") or 0)
            except Exception:
                last_seen_ok = 0
            age = now - last_seen_ok if last_seen_ok > 0 else None
            needs_refresh = live_status in {"", "unknown", "stale", "offline"}
            if age is None or age > max_age_seconds:
                needs_refresh = True
            if not needs_refresh:
                skipped += 1
                continue
            if checked >= max_peers:
                skipped += 1
                continue
            checked += 1
            if await self._refresh_single_peer_liveness(peer, timeout=timeout):
                refreshed += 1
        if checked:
            logger.info("Status liveness refresh: checked=%s refreshed=%s skipped=%s", checked, refreshed, skipped)
        return {"checked": checked, "refreshed": refreshed, "skipped": skipped}

    async def _handshake_once(self) -> int:
        if not self._peer_registry:
            return 0
        attempt_count = 0
        for peer in self._peer_registry.get_peers():
            state = str((peer.properties or {}).get("handshake_state") or "handshake_pending")
            last_handshake_at = float((peer.properties or {}).get("last_handshake_at") or 0)
            handshake_age = time.time() - last_handshake_at
            should_revalidate = state in {
                "handshake_accepted",
                "handshake_rejected",
            } and handshake_age >= 300
            should_revalidate = should_revalidate or bool(getattr(self, "_force_handshake", False))
            if state == "handshake_in_progress" and handshake_age < 30:
                continue
            if state in {"handshake_accepted", "handshake_rejected"} and not should_revalidate:
                continue
            if (
                state in {"handshake_timed_out", "unreachable"}
                and not getattr(self, "_force_handshake", False)
                and not self._peer_retry_due(peer)
            ):
                self._count_activity("handshake_backoff_skips")
                continue
            # Keep the last durable state while an outbound attempt is in
            # flight.  A transient in-progress write both caused unnecessary
            # disk churn and could briefly erase accepted trust from health.
            local_profile = self._local_network_profile()
            payload = {
                "from_instance": self._instance_info.get("instance_id"),
                "display_name": self._instance_info.get("display_name"),
                "display_handle": self.display_handle,
                "protocol_version": PROTOCOL_VERSION,
                "capabilities": list(getattr(self, "_capabilities", DEFAULT_CAPABILITIES)),
                "hashi_version": self._instance_info.get("hashi_version", "unknown"),
                "agents": self.get_local_agents_snapshot(),
                "agent_directory": self.get_local_agent_directory_state(),
                "remote_port": self._instance_info.get("remote_port") or 0,
                "workbench_port": (
                    self._instance_info.get("workbench_port") or DEFAULT_WORKBENCH_PORT
                ),
                "platform": self._instance_info.get("platform") or "unknown",
                "host_identity": local_profile.get("host_identity"),
                "environment_kind": local_profile.get("environment_kind"),
                "remote_supervisor": dict(self._instance_info.get("remote_supervisor") or {}),
                "address_candidates": list(local_profile.get("address_candidates") or []),
                "observed_candidates": list(local_profile.get("observed_candidates") or []),
            }
            ordered_hosts = self._ordered_candidate_hosts(
                peer.instance_id,
                int(peer.port),
                self._candidate_hosts_for_peer(peer),
            )
            selected_host = self._select_candidate_host(
                peer.instance_id, int(peer.port), ordered_hosts
            )
            candidate_hosts = [selected_host] if selected_host else []

            if not candidate_hosts:
                continue

            succeeded = False
            attempted = False
            attempt_count += 1
            for host in candidate_hosts:
                attempted = True
                for url in self._candidate_urls(host, peer.port, "/protocol/handshake"):
                    try:
                        result = await asyncio.get_running_loop().run_in_executor(
                            None,
                            lambda u=url: self._post_json(
                                u,
                                payload,
                                timeout=min(3.0, self._handshake_timeout_seconds),
                            ),
                        )
                        remote_instance = str(result.get("instance_id") or "").strip().upper()
                        if remote_instance and remote_instance != peer.instance_id.upper():
                            logger.warning(
                                "Handshake: expected %s via %s but %s responded; ignoring alias endpoint",
                                peer.instance_id,
                                url,
                                remote_instance,
                            )
                            continue
                        if str(result.get("status") or "").lower() == "handshake_reject":
                            self._peer_registry.mark_handshake_result(
                                peer.instance_id,
                                state="handshake_rejected",
                                last_error=str(result.get("reason") or "rejected"),
                            )
                            self._record_route_probe(
                                peer.instance_id, host, int(peer.port), ok=True
                            )
                            succeeded = True
                            break
                        # A known same-host loopback is an observer-local route,
                        # not a new LAN advertisement. Publishing it as fallback
                        # made every refresh fight the unchanged LAN observation.
                        known_loopback = str((peer.properties or {}).get("same_host_loopback") or "").strip()
                        same_host_route = host in {"127.0.0.1", "localhost", "::1"} and (
                            host == known_loopback or self._same_machine_hint(
                                self._load_instances().get(peer.instance_id.lower(), {}),
                            )
                        )
                        if host != peer.host and not same_host_route:
                            updated = dataclasses.replace(peer, host=host)
                            updated.properties = {
                                key: value
                                for key, value in dict(peer.properties or {}).items()
                                if key not in {
                                    "preferred_backend",
                                    "alternate_backends",
                                    "handshake_state",
                                    "last_handshake_at",
                                    "last_error",
                                    "remote_agents",
                                }
                            }
                            updated.properties["discovery"] = "bootstrap_fallback"
                            self._peer_registry.on_peers_changed([updated])
                            logger.info("Handshake: switched %s host from %s to %s", peer.instance_id, peer.host, host)
                        self._peer_registry.mark_handshake_result(
                            peer.instance_id,
                            state="handshake_accepted",
                            protocol_version=str(result.get("protocol_version") or PROTOCOL_VERSION),
                            capabilities=list(result.get("capabilities") or []),
                            hashi_version=str(result.get("hashi_version") or "unknown"),
                            display_name=str(
                                result.get("display_name")
                                or result.get("display_handle")
                                or peer.instance_id
                            ),
                            display_handle=str(
                                result.get("display_handle")
                                or f"@{peer.instance_id.lower()}"
                            ),
                            remote_port=result.get("remote_port"),
                            workbench_port=result.get("workbench_port"),
                            platform=str(result.get("platform") or "unknown"),
                            host_identity=str(result.get("host_identity") or ""),
                            environment_kind=str(
                                result.get("environment_kind") or ""
                            ),
                            address_candidates=list(
                                result.get("address_candidates") or []
                            ),
                            observed_candidates=list(
                                result.get("observed_candidates") or []
                            ),
                            remote_agents=list(result.get("agents") or []),
                            remote_agent_directory=dict(result.get("agent_directory") or {}),
                            remote_supervisor=dict(result.get("remote_supervisor") or {}),
                        )
                        self._record_route_probe(
                            peer.instance_id, host, int(peer.port), ok=True
                        )
                        succeeded = True
                        break
                    except Exception as exc:
                        logger.debug("Handshake: %s via %s failed: %s", peer.instance_id, url, exc)
                if not succeeded:
                    self._record_route_probe(
                        peer.instance_id, host, int(peer.port), ok=False
                    )
                if succeeded:
                    break

            if not succeeded and attempted:
                self._peer_registry.mark_handshake_result(
                    peer.instance_id,
                    state="handshake_timed_out",
                    last_error=f"all hosts unreachable: {candidate_hosts}",
                )
        self._force_handshake = False
        return attempt_count

    def handle_handshake(self, payload: dict) -> dict:
        from_instance = str(payload.get("from_instance") or "").strip().upper()
        if not from_instance:
            return {"status": "handshake_reject", "reason": "missing from_instance"}
        if from_instance == str(self._instance_info.get("instance_id") or "").upper():
            return {"status": "handshake_reject", "reason": "self handshake rejected"}

        # Reverse-register the sender as a peer so we can reach them back.
        # The sender's IP comes from the HTTP request (_client_ip injected by server.py).
        client_ip = str(payload.get("_client_ip") or "").strip()
        remote_port = int(payload.get("remote_port") or 0)
        if client_ip and remote_port and self._peer_registry:
            from remote.peer.base import PeerInfo
            address_candidates = list(payload.get("address_candidates") or [])
            observed_candidates = list(payload.get("observed_candidates") or [])
            effective_host = _pick_best_payload_host(
                client_ip,
                address_candidates=address_candidates,
                observed_candidates=observed_candidates,
            )
            peer = PeerInfo(
                instance_id=from_instance,
                display_name=str(
                    payload.get("display_name")
                    or payload.get("display_handle")
                    or from_instance
                ),
                host=effective_host,
                port=remote_port,
                workbench_port=int(payload.get("workbench_port") or DEFAULT_WORKBENCH_PORT),
                platform=str(payload.get("platform") or "unknown"),
                hashi_version=str(payload.get("hashi_version") or "unknown"),
                display_handle=str(payload.get("display_handle") or f"@{from_instance.lower()}"),
                protocol_version=str(payload.get("protocol_version") or PROTOCOL_VERSION),
                capabilities=list(payload.get("capabilities") or []),
                properties={
                    "discovery": "handshake_inbound",
                    "address_candidates": address_candidates,
                    "observed_candidates": observed_candidates,
                    "host_identity": _normalize_identity(payload.get("host_identity") or ""),
                    "environment_kind": str(payload.get("environment_kind") or "").strip().lower(),
                    "remote_supervisor": dict(payload.get("remote_supervisor") or {}),
                    "agent_snapshot_version": str((payload.get("agent_directory") or {}).get("version") or ""),
                    "directory_state": str((payload.get("agent_directory") or {}).get("directory_state") or ""),
                },
            )
            observation_is_equivalent = getattr(
                self._peer_registry, "observation_is_equivalent", None
            )
            equivalent = bool(
                callable(observation_is_equivalent)
                and observation_is_equivalent(
                    peer,
                    backend="handshake_inbound",
                )
            )
            if not equivalent:
                self._peer_registry.on_peers_changed([peer])
                logger.info(
                    "Handshake: reverse-registered %s @ %s:%d",
                    from_instance,
                    effective_host,
                    remote_port,
                )
            else:
                logger.debug(
                    "Handshake: refreshed unchanged inbound peer %s",
                    from_instance,
                )
            mark_handshake_result = getattr(
                self._peer_registry, "mark_handshake_result", None
            )
            if callable(mark_handshake_result):
                mark_handshake_result(
                    from_instance,
                    state="handshake_accepted",
                    protocol_version=str(
                        payload.get("protocol_version") or PROTOCOL_VERSION
                    ),
                    capabilities=list(payload.get("capabilities") or []),
                    hashi_version=str(payload.get("hashi_version") or "unknown"),
                    display_name=str(
                        payload.get("display_name")
                        or payload.get("display_handle")
                        or from_instance
                    ),
                    display_handle=str(
                        payload.get("display_handle")
                        or f"@{from_instance.lower()}"
                    ),
                    remote_port=remote_port,
                    workbench_port=int(
                        payload.get("workbench_port") or DEFAULT_WORKBENCH_PORT
                    ),
                    platform=str(payload.get("platform") or "unknown"),
                    host_identity=str(payload.get("host_identity") or ""),
                    environment_kind=str(
                        payload.get("environment_kind") or ""
                    ),
                    address_candidates=address_candidates,
                    observed_candidates=observed_candidates,
                    remote_agents=list(payload.get("agents") or []),
                    remote_agent_directory=dict(
                        payload.get("agent_directory") or {}
                    ),
                    remote_supervisor=dict(
                        payload.get("remote_supervisor") or {}
                    ),
                )

        local_profile = self._local_network_profile()
        return {
            "status": "handshake_accept",
            "instance_id": self._instance_info.get("instance_id"),
            "display_name": self._instance_info.get("display_name"),
            "display_handle": self.display_handle,
            "protocol_version": PROTOCOL_VERSION,
            "capabilities": list(self._capabilities),
            "hashi_version": self._instance_info.get("hashi_version", "unknown"),
            "agents": self.get_local_agents_snapshot(),
            "agent_directory": self.get_local_agent_directory_state(),
            "remote_port": self._instance_info.get("remote_port") or 0,
            "workbench_port": (
                self._instance_info.get("workbench_port") or DEFAULT_WORKBENCH_PORT
            ),
            "platform": self._instance_info.get("platform") or "unknown",
            "host_identity": local_profile.get("host_identity"),
            "environment_kind": local_profile.get("environment_kind"),
            "remote_supervisor": dict(self._instance_info.get("remote_supervisor") or {}),
            "address_candidates": list(local_profile.get("address_candidates") or []),
            "observed_candidates": list(local_profile.get("observed_candidates") or []),
        }

    async def handle_protocol_message(self, payload: dict) -> tuple[int, dict]:
        message_type = str(payload.get("message_type") or "agent_message").strip().lower()
        if message_type == "delivery_status":
            return await self._handle_delivery_status(payload)
        if message_type == "agent_reply":
            return await self._handle_agent_reply(payload)

        normalized_ttl = min(max(int(payload.get("ttl") or self._max_allowed_ttl), 0), self._max_allowed_ttl)
        if normalized_ttl <= 0:
            return 400, self._error_payload("delivery_expired", "TTL expired or invalid", retryable=False, payload=payload)

        message_id = str(payload.get("message_id") or "").strip()
        idempotency_key = str(payload.get("idempotency_key") or "").strip()
        conversation_id = str(payload.get("conversation_id") or "").strip()
        from_instance = str(payload.get("from_instance") or "").strip().upper()
        from_agent = str(payload.get("from_agent") or "").strip().lower()
        to_agent = str(payload.get("to_agent") or "").strip().lower()
        route_trace = [str(x).upper() for x in (payload.get("route_trace") or []) if str(x).strip()]
        local_instance = str(self._instance_info.get("instance_id") or "").upper()

        if not all([message_id, conversation_id, from_instance, from_agent, to_agent]):
            return 400, self._error_payload("invalid_message", "Missing required protocol message fields", retryable=False, payload=payload)
        if idempotency_key != f"hchat:{message_id}":
            return 400, self._error_payload(
                "invalid_message",
                "Protocol message idempotency_key does not match message_id",
                retryable=False,
                payload=payload,
            )
        if local_instance in route_trace:
            return 409, self._error_payload("loop_detected", "Local instance already present in route_trace", retryable=False, payload=payload)

        existing = self._inflight.get(message_id)
        if existing:
            state = str(existing.get("state") or "")
            if state in {
                "discarded",
                "confirmation_expired",
                "confirmation_superseded",
            }:
                return 200, {
                    "ok": True,
                    "message_type": "ack",
                    "message_id": message_id,
                    "conversation_id": conversation_id,
                    "accepted": False,
                    "state": state,
                    "confirmation_id": existing.get("confirmation_id"),
                    "normalized_ttl": existing.get("ttl", normalized_ttl),
                }
            if state in {"reply_sent", "completed"}:
                return 409, self._error_payload("duplicate_message", "Message already completed", retryable=False, payload=payload)
            if state == "awaiting_confirmation":
                return 202, {
                    "ok": True,
                    "message_type": "ack",
                    "message_id": message_id,
                    "conversation_id": conversation_id,
                    "accepted": False,
                    "confirmation_required": True,
                    "confirmation_id": existing.get("confirmation_id"),
                    "state": "awaiting_confirmation",
                    "normalized_ttl": existing.get("ttl", normalized_ttl),
                }
            if state in {"delivery_in_progress", "delivered_to_local_queue", "assistant_started", "assistant_streaming"}:
                return 202, {
                    "ok": True,
                    "message_type": "ack",
                    "message_id": message_id,
                    "conversation_id": conversation_id,
                    "accepted": True,
                    "state": state,
                    "request_id": existing.get("request_id"),
                    "normalized_ttl": existing.get("ttl", normalized_ttl),
                }
            if state in {"reply_unknown", "reply_failed"}:
                return 409, self._error_payload(
                    "delivery_outcome_unknown",
                    "Prior reply outcome is unknown and will not be replayed",
                    retryable=False,
                    payload=payload,
                )

        # If message is addressed to a different instance, forward it there.
        to_instance = str(payload.get("to_instance") or "").strip().upper()
        if to_instance and to_instance != local_instance:
            peer = self._peer_registry.get_peer(to_instance) if self._peer_registry else None
            if peer is None:
                return 404, self._error_payload(
                    "target_instance_not_found",
                    f"Target instance '{to_instance}' not in peer registry",
                    retryable=True, payload=payload,
                )
            live_status = str((peer.properties or {}).get("live_status") or "").strip().lower()
            if live_status in {"stale", "offline"}:
                await self._refresh_single_peer_liveness(peer)
                peer = self._peer_registry.get_peer(to_instance) if self._peer_registry else peer
            # Add ourselves to route_trace before forwarding
            forward_payload = dict(payload)
            forward_payload["route_trace"] = list(route_trace) + [local_instance]
            forward_payload["hop_count"] = int(payload.get("hop_count") or 0) + 1
            forward_payload["ttl"] = normalized_ttl - 1
            fwd_hosts = self._eligible_candidate_hosts(
                to_instance,
                int(peer.port),
                self._candidate_hosts_for_peer(peer),
            )
            fwd_exc = None
            for fwd_host in fwd_hosts:
                reached = False
                for fwd_url in self._candidate_urls(fwd_host, peer.port, "/protocol/message"):
                    try:
                        result = await asyncio.get_running_loop().run_in_executor(
                            None,
                            lambda u=fwd_url: self._post_json(u, forward_payload, timeout=4),
                        )
                        reached = True
                        if self._response_is_error(result):
                            raise RuntimeError(result)
                        self._record_route_probe(
                            to_instance, fwd_host, int(peer.port), ok=True
                        )
                        return 202, result
                    except Exception as exc:
                        fwd_exc = exc
                        logger.debug("Forward: %s via %s failed: %s", to_instance, fwd_url, exc)
                self._record_route_probe(
                    to_instance, fwd_host, int(peer.port), ok=reached
                )
            return 502, self._error_payload(
                "forward_failed",
                f"Failed to forward to {to_instance} (tried {fwd_hosts}): {fwd_exc}",
                retryable=True, payload=payload,
            )

        local_agents = {item["agent_name"] for item in self.get_local_agents_snapshot()}
        if to_agent not in local_agents:
            # "No such agent" is only a valid answer when the directory behind
            # the lookup is readable. Otherwise report the real fault so the
            # sender retries instead of dropping the message as undeliverable.
            if not self.local_agent_directory_is_trustworthy():
                return 503, self._directory_unavailable_error(payload=payload)
            from orchestrator.agent_move.service import moved_agent_destination

            moved = moved_agent_destination(self._hashi_root, to_agent)
            if moved:
                error = self._error_payload(
                    "agent_moved",
                    f"Target agent '{to_agent}' moved to {moved['address']}; refresh the Agent directory",
                    retryable=False,
                    payload=payload,
                )
                error["body"]["details"] = {"moved_to": moved["address"]}
                return 410, error
            return 404, self._error_payload("target_agent_not_found", f"Target agent '{to_agent}' not found", retryable=False, payload=payload)

        body = payload.get("body") or {}
        attachments = None
        if payload.get("_local_attachment_manifest_verified") is True:
            try:
                attachments = canonical_hchat_attachment_manifest(
                    body.get("attachments") or []
                )
            except ValueError as exc:
                return 400, self._error_payload(
                    "invalid_attachment_manifest",
                    str(exc),
                    retryable=False,
                    payload=payload,
                )
        prompt_text = self._render_remote_message_prompt(
            from_agent, from_instance, body
        )
        from orchestrator.hchat_reply_policy import normalize_reply_policy

        # What the sender wants to happen to our answer is decided by the
        # sender, so the frame is the right source here.  Resolve it once and
        # keep it on every inflight entry: the completion and restart-recovery
        # paths dispatch the answer themselves and must not lose it.
        declared_reply_policy = self._declared_reply_policy(payload)
        message_reply_policy = normalize_reply_policy(declared_reply_policy)
        enqueue_kwargs = {
            "exchange_kind": "message",
            "message_id": message_id,
            "idempotency_key": idempotency_key,
            "conversation_id": conversation_id,
            "from_instance": from_instance,
            "from_agent": from_agent,
            "to_instance": local_instance,
            "to_agent": to_agent,
            "route_trace": route_trace,
            "authenticated_peer": str(
                payload.get("_network_authenticated_instance") or ""
            ),
            "network_authentication": str(
                payload.get("_network_authentication") or "not_verified"
            ),
            "private_authorization_proofs": list(
                payload.get("private_authorization_proofs") or []
            ),
            "authorization_resources": list(
                payload.get("authorization_resources") or []
            ),
            "authorization_content_text": str(
                payload.get("_private_authorization_content_text")
                if payload.get("_private_authorization_content_text") is not None
                else body.get("text")
                or ""
            ),
            "reply_policy": declared_reply_policy,
        }
        if attachments:
            enqueue_kwargs["attachments"] = attachments

        from orchestrator.hchat_freshness_gate import (
            check_hchat_freshness_and_register,
            hchat_payload_digest,
        )

        originated_at = (
            payload.get("originated_at")
            or (body.get("originated_at") if isinstance(body, dict) else None)
        )
        enqueue_kwargs["originated_at"] = originated_at
        enqueue_kwargs["payload_digest"] = hchat_payload_digest(
            message_id=message_id,
            originated_at=originated_at,
            from_agent=from_agent,
            from_instance=from_instance,
            to_agent=to_agent,
            is_reply=False,
            text=str(body.get("text") or ""),
            attachment_binding=attachments or [],
        )
        from orchestrator.audio_assets import AudioAssetError

        try:
            frontend_store = self._frontend_session_store()
        except (AudioAssetError, OSError) as exc:
            cause = exc.__cause__ or exc
            logger.warning(
                "Protocol message storage unavailable stage=session_store_init instance=%s "
                "cause_type=%s errno=%s winerror=%s",
                local_instance, type(cause).__name__,
                getattr(cause, "errno", None), getattr(cause, "winerror", None),
            )
            return 503, self._error_payload(
                "protocol_storage_unavailable",
                "Message storage is temporarily unavailable",
                retryable=True,
                payload=payload,
            )
        is_fresh, conf = check_hchat_freshness_and_register(
            store=frontend_store,
            originated_at=originated_at,
            is_remote=True,
            to_agent=to_agent,
            from_agent=from_agent,
            from_instance=from_instance,
            message_id=message_id,
            text=str(body.get("text") or ""),
            is_reply=False,
            transport="protocol",
            connector_id="hchat_protocol",
            idempotency_key=idempotency_key,
            canonical_text=str(body.get("text") or ""),
            attachment_binding=attachments or [],
            payload_to_execute={
                "to_agent": to_agent,
                "prompt_text": prompt_text,
                "enqueue_kwargs": enqueue_kwargs,
                "originated_at": originated_at,
            },
        )
        if not is_fresh and conf:
            confirmation_state = str(conf.get("state") or "")
            waiting = confirmation_state in {"awaiting_confirmation", "confirming"}
            protocol_state = {
                "awaiting_confirmation": "awaiting_confirmation",
                "confirming": "awaiting_confirmation",
                "confirmed": "delivered_to_local_queue",
                "discarded": "discarded",
                "expired": "confirmation_expired",
                "superseded": "confirmation_superseded",
            }.get(confirmation_state, "failed")
            self._inflight[message_id] = {
                "message_id": message_id,
                "conversation_id": conversation_id,
                "from_instance": from_instance,
                "from_agent": from_agent,
                "to_instance": local_instance,
                "to_agent": to_agent,
                "confirmation_id": conf["confirmation_id"],
                "owner_id": conf["owner_id"],
                "state": protocol_state,
                "reply_target_agent": from_agent,
                "reply_policy": message_reply_policy,
                "updated_at": int(time.time()),
                "ttl": normalized_ttl,
            }
            self._save_inflight()
            return (202 if waiting or confirmation_state == "confirmed" else 200), {
                "ok": True,
                "message_type": "ack",
                "message_id": message_id,
                "conversation_id": conversation_id,
                "accepted": confirmation_state == "confirmed",
                "confirmation_required": waiting,
                "confirmation_id": conf["confirmation_id"],
                "state": confirmation_state,
                **(
                    {"run_id": conf.get("run_id")}
                    if confirmation_state == "confirmed" and conf.get("run_id")
                    else {}
                ),
                "normalized_ttl": normalized_ttl,
            }

        local_acceptance = await self._enqueue_local_prompt(
            to_agent,
            prompt_text,
            **enqueue_kwargs,
        )
        if isinstance(local_acceptance, dict):
            if str(local_acceptance.get("state") or "") == "displayed":
                request_id = ""
                session_id = str(local_acceptance.get("session_id") or "")
                run_id = ""
            else:
                request_id = str(local_acceptance.get("request_id") or "")
                session_id = str(local_acceptance.get("session_id") or "")
                run_id = str(local_acceptance.get("run_id") or "")
        else:
            request_id = str(local_acceptance or "")
            session_id = ""
            run_id = ""
        if not request_id:
            return 502, self._error_payload("local_enqueue_failed", "Workbench enqueue failed", retryable=True, payload=payload)

        self._inflight[message_id] = {
            "message_id": message_id,
            "conversation_id": conversation_id,
            "from_instance": from_instance,
            "from_agent": from_agent,
            "to_instance": local_instance,
            "to_agent": to_agent,
            "request_id": request_id,
            "session_id": session_id,
            "run_id": run_id,
            "state": "delivered_to_local_queue",
            "reply_target_agent": from_agent,
            "reply_policy": message_reply_policy,
            "updated_at": int(time.time()),
            "ttl": normalized_ttl,
        }
        self._save_inflight()
        return 202, {
            "ok": True,
            "message_type": "ack",
            "message_id": message_id,
            "conversation_id": conversation_id,
            "accepted": True,
            "state": "delivered_to_local_queue",
            "request_id": request_id,
            "session_id": session_id or None,
            "run_id": run_id or None,
            "normalized_ttl": normalized_ttl,
        }

    async def _handle_delivery_status(self, payload: dict) -> tuple[int, dict]:
        """Project a peer's immutable delivery outcome without invoking an Agent."""

        from orchestrator.hchat_delivery_status import (
            decode_delivery_status,
            delivery_status_display_text,
            delivery_status_message_id,
        )
        from orchestrator.message_freshness import parse_rfc3339_utc

        message_id = str(payload.get("message_id") or "").strip()
        idempotency_key = str(payload.get("idempotency_key") or "").strip()
        conversation_id = str(payload.get("conversation_id") or "").strip()
        in_reply_to = str(payload.get("in_reply_to") or "").strip()
        from_instance = str(payload.get("from_instance") or "").strip().upper()
        from_agent = str(payload.get("from_agent") or "").strip().lower()
        to_instance = str(payload.get("to_instance") or "").strip().upper()
        to_agent = str(payload.get("to_agent") or "").strip().lower()
        originated_at = str(payload.get("originated_at") or "").strip()
        route_trace = [
            str(value).strip().upper()
            for value in payload.get("route_trace") or ()
            if str(value).strip()
        ]
        local_instance = str(
            self._instance_info.get("instance_id") or ""
        ).strip().upper()
        normalized_ttl = min(
            max(int(payload.get("ttl") or self._max_allowed_ttl), 0),
            self._max_allowed_ttl,
        )
        body = payload.get("body") or {}
        try:
            status_notice = decode_delivery_status(str(body.get("text") or ""))
        except ValueError as exc:
            return 400, self._error_payload(
                "invalid_delivery_status",
                str(exc),
                retryable=False,
                payload=payload,
            )
        if (
            normalized_ttl <= 0
            or not all(
                (
                    message_id,
                    conversation_id,
                    in_reply_to,
                    from_instance,
                    from_agent,
                    to_instance,
                    to_agent,
                    originated_at,
                )
            )
            or status_notice is None
            or parse_rfc3339_utc(originated_at) is None
            or idempotency_key != f"hchat:{message_id}"
            or status_notice["original_message_id"] != in_reply_to
            or message_id
            != delivery_status_message_id(in_reply_to, status_notice["state"])
        ):
            return 400, self._error_payload(
                "invalid_delivery_status",
                "Delivery status identity or timestamp is invalid",
                retryable=False,
                payload=payload,
            )
        if local_instance in route_trace:
            return 409, self._error_payload(
                "loop_detected",
                "Local instance already present in delivery status route_trace",
                retryable=False,
                payload=payload,
            )

        if to_instance != local_instance:
            peer = self._peer_registry.get_peer(to_instance) if self._peer_registry else None
            if peer is None:
                return 404, self._error_payload(
                    "target_instance_not_found",
                    f"Target instance '{to_instance}' not in peer registry",
                    retryable=True,
                    payload=payload,
                )
            forward_payload = dict(payload)
            forward_payload["route_trace"] = route_trace + [local_instance]
            forward_payload["hop_count"] = int(payload.get("hop_count") or 0) + 1
            forward_payload["ttl"] = normalized_ttl - 1
            if forward_payload["ttl"] <= 0:
                return 400, self._error_payload(
                    "delivery_expired",
                    "TTL expired while forwarding delivery status",
                    retryable=False,
                    payload=payload,
                )
            last_exc = None
            hosts = self._eligible_candidate_hosts(
                to_instance,
                int(peer.port),
                self._candidate_hosts_for_peer(peer),
            )
            for host in hosts:
                reached = False
                for url in self._candidate_urls(host, peer.port, "/protocol/message"):
                    try:
                        result = await asyncio.get_running_loop().run_in_executor(
                            None,
                            lambda u=url: self._post_json(u, forward_payload, timeout=4),
                        )
                        reached = True
                        if self._response_is_error(result):
                            raise RuntimeError(result)
                        self._record_route_probe(
                            to_instance, host, int(peer.port), ok=True
                        )
                        return 202, result
                    except Exception as exc:
                        last_exc = exc
                self._record_route_probe(
                    to_instance, host, int(peer.port), ok=reached
                )
            return 502, self._error_payload(
                "forward_failed",
                f"Failed to forward delivery status to {to_instance}: {last_exc}",
                retryable=True,
                payload=payload,
            )

        correlation = self._outbound_correlation_for(in_reply_to)
        if not correlation:
            return 409, self._error_payload(
                "delivery_status_correlation_missing",
                "Delivery status does not match a local outbound HChat message",
                retryable=False,
                payload=payload,
            )
        expected = {
            "conversation_id": conversation_id,
            "from_instance": to_instance,
            "from_agent": to_agent,
            "to_instance": from_instance,
            "to_agent": from_agent,
        }
        if any(
            str(correlation.get(key) or "").strip().casefold()
            != str(value or "").strip().casefold()
            for key, value in expected.items()
        ):
            return 409, self._error_payload(
                "delivery_status_correlation_mismatch",
                "Delivery status does not match the original HChat route",
                retryable=False,
                payload=payload,
            )

        local_agents = {
            str(item.get("agent_name") or "").strip().lower()
            for item in self.get_local_agents_snapshot()
        }
        if to_agent not in local_agents:
            return 404, self._error_payload(
                "target_agent_unavailable",
                f"Delivery status target '{to_agent}' is unavailable",
                retryable=True,
                payload=payload,
            )
        self._mark_outbound_delivery_status(
            in_reply_to,
            status=status_notice["state"],
            status_message_id=message_id,
            updated_at=int(time.time()),
        )
        raw_status_text = str(body.get("text") or "")
        visible_text = delivery_status_display_text(status_notice)
        displayed = await self._enqueue_local_prompt(
            to_agent,
            raw_status_text,
            exchange_kind="status",
            message_id=message_id,
            conversation_id=conversation_id,
            from_instance=from_instance,
            from_agent=from_agent,
            to_instance=local_instance,
            to_agent=to_agent,
            route_trace=route_trace,
            terminal_response_text=visible_text,
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            in_reply_to=in_reply_to,
        )
        if not displayed:
            return 502, self._error_payload(
                "local_status_projection_failed",
                "Delivery status could not be projected locally",
                retryable=True,
                payload=payload,
            )
        return 200, {
            "ok": True,
            "message_type": "ack",
            "message_id": message_id,
            "in_reply_to": in_reply_to,
            "conversation_id": conversation_id,
            "accepted": True,
            "state": "displayed",
            "delivery_status": status_notice["state"],
            "normalized_ttl": normalized_ttl,
        }

    @staticmethod
    def _declared_reply_policy(payload: Mapping[str, Any]) -> str | None:
        """Read the sender's reply policy from a LAN frame.

        The frame carries the field at the top level; ``body`` is accepted for
        older senders.  ``None`` means the documented default (receipt) and is
        left off the wire.
        """

        from orchestrator.hchat_reply_policy import wire_reply_policy

        body = payload.get("body")
        body = body if isinstance(body, Mapping) else {}
        declared = payload.get("reply_policy") or body.get("reply_policy")
        return wire_reply_policy(declared) if declared else None

    def _archive_hchat_reply_locally(
        self,
        *,
        to_agent: str,
        message_id: str,
        text: str,
        from_agent: str,
        from_instance: str,
    ) -> dict[str, str] | None:
        """Project a receipt reply into the local Session without a turn."""

        from orchestrator.hchat_freshness_gate import _resolve_hchat_owner

        clean = str(text or "").strip()
        if not clean:
            return None
        store = self._frontend_session_store()
        try:
            owner_id = _resolve_hchat_owner(store, to_agent=to_agent)
            session = store.resolve_primary_session(
                owner_id=owner_id,
                agent_id=to_agent,
                establish=True,
            )
            displayed = store.append_presentation_message(
                session_id=session["session_id"],
                owner_id=owner_id,
                agent_id=to_agent,
                role="assistant",
                text=clean,
                source="hchat-reply",
                idempotency_key=f"hchat-display:{message_id}",
                presentation_channel="hchat-reply",
                history_eligible=True,
                message_context={
                    "system_exchange": True,
                    "system_exchange_kind": "reply",
                    "system_exchange_terminal": True,
                    "hchat_message_id": message_id,
                    "hchat_from_agent": str(from_agent or "").strip().lower(),
                    "hchat_from_instance": str(from_instance or "").strip().upper(),
                    "hchat_reply_archived": True,
                },
            )
        except Exception as exc:  # pragma: no cover - defensive logging
            logger.warning(
                "Hchat receipt reply could not be archived for %s: %s",
                to_agent,
                exc,
            )
            return None
        return {
            "session_id": str(session["session_id"]),
            "message_id": str(displayed.get("message_id") or ""),
        }

    async def _handle_agent_reply(self, payload: dict) -> tuple[int, dict]:
        message_id = str(payload.get("message_id") or "").strip()
        idempotency_key = str(payload.get("idempotency_key") or "").strip()
        conversation_id = str(payload.get("conversation_id") or "").strip()
        in_reply_to = str(payload.get("in_reply_to") or "").strip()
        to_agent = str(payload.get("to_agent") or "").strip().lower()
        from_agent = str(payload.get("from_agent") or "").strip().lower()
        from_instance = str(payload.get("from_instance") or "").strip().upper()
        body = payload.get("body") or {}
        route_trace = [str(x).upper() for x in (payload.get("route_trace") or []) if str(x).strip()]
        local_instance = str(self._instance_info.get("instance_id") or "").strip().upper()
        normalized_ttl = min(max(int(payload.get("ttl") or self._max_allowed_ttl), 0), self._max_allowed_ttl)

        if normalized_ttl <= 0:
            return 400, self._error_payload("delivery_expired", "TTL expired or invalid", retryable=False, payload=payload)
        if not all([message_id, conversation_id, in_reply_to, from_instance, from_agent, to_agent]):
            return 400, self._error_payload("invalid_reply", "Missing required agent_reply fields", retryable=False, payload=payload)
        if idempotency_key != f"hchat:{message_id}":
            return 400, self._error_payload(
                "invalid_reply",
                "Protocol reply idempotency_key does not match message_id",
                retryable=False,
                payload=payload,
            )
        if local_instance in route_trace:
            return 409, self._error_payload("loop_detected", "Local instance already present in reply route_trace", retryable=False, payload=payload)
        if from_instance == local_instance:
            return 409, self._error_payload("loop_detected", "Refusing local self-bounce agent_reply", retryable=False, payload=payload)

        existing_reply = self._inflight.get(message_id)
        if existing_reply:
            state = str(existing_reply.get("state") or "")
            if state in {
                "reply_delivered_locally",
                "discarded",
                "confirmation_expired",
                "confirmation_superseded",
            }:
                return 200, {
                    "ok": True,
                    "message_type": "ack",
                    "message_id": message_id,
                    "conversation_id": conversation_id,
                    "accepted": state == "reply_delivered_locally",
                    "state": state,
                    "confirmation_id": existing_reply.get("confirmation_id"),
                    "normalized_ttl": existing_reply.get("ttl", normalized_ttl),
                }
            if state in TERMINAL_INFLIGHT_STATES:
                return 409, self._error_payload("duplicate_message", "Reply message already terminal", retryable=False, payload=payload)
            if state == "awaiting_confirmation":
                return 202, {
                    "ok": True,
                    "message_type": "ack",
                    "message_id": message_id,
                    "conversation_id": conversation_id,
                    "accepted": False,
                    "confirmation_required": True,
                    "confirmation_id": existing_reply.get("confirmation_id"),
                    "state": "awaiting_confirmation",
                    "normalized_ttl": existing_reply.get("ttl", normalized_ttl),
                }
            return 202, {
                "ok": True,
                "message_type": "ack",
                "message_id": message_id,
                "conversation_id": conversation_id,
                "accepted": True,
                "state": state,
                "request_id": existing_reply.get("request_id"),
                "normalized_ttl": existing_reply.get("ttl", normalized_ttl),
            }

        correlation_state = "missing_legacy_allowed"
        correlated = self._inflight.get(in_reply_to)
        outbound_correlation = None
        if correlated:
            correlated_conversation_id = str(correlated.get("conversation_id") or "").strip()
            if correlated_conversation_id and correlated_conversation_id != conversation_id:
                return 409, self._error_payload("reply_correlation_mismatch", "Reply conversation_id does not match correlation record", retryable=False, payload=payload)
            correlation_state = "matched"
        else:
            outbound_correlation = self._outbound_correlation_for(in_reply_to)
            if outbound_correlation:
                correlated_conversation_id = str(outbound_correlation.get("conversation_id") or "").strip()
                if correlated_conversation_id and correlated_conversation_id != conversation_id:
                    return 409, self._error_payload("reply_correlation_mismatch", "Reply conversation_id does not match outbound correlation record", retryable=False, payload=payload)
                correlation_state = "matched_outbound"

        local_agents = {item["agent_name"] for item in self.get_local_agents_snapshot()}
        if to_agent not in local_agents:
            # "No such agent" is only a valid answer when the directory behind
            # the lookup is readable. Otherwise report the real fault so the
            # sender retries instead of dropping the message as undeliverable.
            if not self.local_agent_directory_is_trustworthy():
                return 503, self._directory_unavailable_error(payload=payload)
            from orchestrator.agent_move.service import moved_agent_destination

            moved = moved_agent_destination(self._hashi_root, to_agent)
            if moved:
                error = self._error_payload(
                    "agent_moved",
                    f"Reply target '{to_agent}' moved to {moved['address']}; refresh the Agent directory",
                    retryable=False,
                    payload=payload,
                )
                error["body"]["details"] = {"moved_to": moved["address"]}
                return 410, error
            return 404, self._error_payload("target_agent_unavailable", f"Reply target '{to_agent}' is unavailable", retryable=True, payload=payload)
        from orchestrator.hchat_reply_policy import (
            REPLY_POLICY_ACT_ON_REPLY,
            normalize_reply_policy,
        )

        # What the answer means was decided when *we* sent the original
        # message.  Only our own durable record decides it: a policy field on
        # the answer is the peer's claim, and a missing record means the
        # documented default (a receipt), not permission to trust the frame.
        recorded_policy = str(
            (outbound_correlation or correlated or {}).get("reply_policy") or ""
        ).strip()
        reply_policy = normalize_reply_policy(recorded_policy)
        act_on_reply = reply_policy == REPLY_POLICY_ACT_ON_REPLY
        from orchestrator.hchat_freshness_gate import (
            check_hchat_freshness_and_register,
            hchat_payload_digest,
        )

        originated_at = payload.get("originated_at")
        payload_digest = hchat_payload_digest(
            message_id=message_id,
            originated_at=originated_at,
            from_agent=from_agent,
            from_instance=from_instance,
            to_agent=to_agent,
            is_reply=True,
            text=str((body or {}).get("text") or "").strip(),
        )
        is_fresh, conf = check_hchat_freshness_and_register(
            store=self._frontend_session_store(),
            originated_at=originated_at,
            is_remote=True,
            to_agent=to_agent,
            from_agent=from_agent,
            from_instance=from_instance,
            message_id=message_id,
            text=str((body or {}).get("text") or "").strip(),
            is_reply=True,
            transport="protocol",
            connector_id="hchat_protocol",
            idempotency_key=idempotency_key,
            canonical_text=str((body or {}).get("text") or "").strip(),
            payload_to_execute={
                "to_agent": to_agent,
                "conversation_id": conversation_id,
                "in_reply_to": in_reply_to,
                "text": str((body or {}).get("text") or "").strip(),
                "reply_target_agent": from_agent,
                "originated_at": originated_at,
                "message_id": message_id,
                "from_instance": from_instance,
                # The decision our own record produced must survive the delay,
                # otherwise a confirmed act-on-reply degrades into an archive.
                "reply_policy": reply_policy,
            },
        )
        if not is_fresh and conf:
            now_ts = int(time.time())
            confirmation_state = str(conf.get("state") or "")
            waiting = confirmation_state in {"awaiting_confirmation", "confirming"}
            protocol_state = {
                "awaiting_confirmation": "awaiting_confirmation",
                "confirming": "awaiting_confirmation",
                "confirmed": "reply_delivered_locally",
                "discarded": "discarded",
                "expired": "confirmation_expired",
                "superseded": "confirmation_superseded",
            }.get(confirmation_state, "failed")
            self._inflight[message_id] = {
                "message_id": message_id,
                "conversation_id": conversation_id,
                "in_reply_to": in_reply_to,
                "from_instance": from_instance,
                "from_agent": from_agent,
                "to_instance": local_instance,
                "to_agent": to_agent,
                "confirmation_id": conf["confirmation_id"],
                "owner_id": conf["owner_id"],
                "state": protocol_state,
                "reply_target_agent": from_agent,
                "correlation_state": correlation_state,
                "route_trace": route_trace,
                "ttl": normalized_ttl,
                "created_at": now_ts,
                "updated_at": now_ts,
            }
            self._save_inflight()
            return (202 if waiting or confirmation_state == "confirmed" else 200), {
                "ok": True,
                "message_type": "ack",
                "message_id": message_id,
                "conversation_id": conversation_id,
                "accepted": confirmation_state == "confirmed",
                "confirmation_required": waiting,
                "confirmation_id": conf["confirmation_id"],
                "state": confirmation_state,
                **(
                    {"run_id": conf.get("run_id")}
                    if confirmation_state == "confirmed" and conf.get("run_id")
                    else {}
                ),
                "normalized_ttl": normalized_ttl,
            }
        from orchestrator.hchat_reply_policy import wire_reply_policy

        archived: dict[str, str] | None = None
        if not act_on_reply:
            # A receipt is a fresh answer that still starts no turn.  Stale
            # answers already stopped above and need the user's confirmation.
            archived = self._archive_hchat_reply_locally(
                to_agent=to_agent,
                message_id=message_id,
                text=str((body or {}).get("text") or "").strip(),
                from_agent=from_agent,
                from_instance=from_instance,
            )
            if archived is not None:
                now_ts = int(time.time())
                if correlated:
                    correlated["state"] = "reply_delivered_locally"
                    correlated["reply_message_id"] = message_id
                    correlated["reply_delivered_at"] = now_ts
                if outbound_correlation:
                    self._mark_outbound_reply_delivered(
                        in_reply_to,
                        reply_message_id=message_id,
                        delivered_at=now_ts,
                    )
                self._inflight[message_id] = {
                    "message_id": message_id,
                    "conversation_id": conversation_id,
                    "in_reply_to": in_reply_to,
                    "from_instance": from_instance,
                    "from_agent": from_agent,
                    "to_instance": local_instance,
                    "to_agent": to_agent,
                    "session_id": archived["session_id"],
                    "state": "reply_delivered_locally",
                    "correlation_state": correlation_state,
                    "route_trace": route_trace,
                    "ttl": normalized_ttl,
                    "created_at": now_ts,
                    "updated_at": now_ts,
                    "reply_policy": reply_policy,
                }
                self._save_inflight()
                return 202, {
                    "ok": True,
                    "message_type": "ack",
                    "message_id": message_id,
                    "accepted": True,
                    "state": "reply_delivered_locally",
                    "archived": True,
                    "session_id": archived["session_id"],
                    "in_reply_to": in_reply_to,
                    "conversation_id": conversation_id,
                    "correlation_state": correlation_state,
                    "normalized_ttl": normalized_ttl,
                }
            # An instance with ambiguous ownership cannot pick a Session to
            # archive into.  Fall through to the presentation-only projection
            # rather than dropping the peer's answer.
            logger.warning(
                "Hchat receipt reply for %s could not be archived; "
                "falling back to a presentation-only turn",
                to_agent,
            )
        prompt_text = (
            self._render_remote_act_on_reply_prompt(from_agent, from_instance, body)
            if act_on_reply
            else self._render_remote_reply_prompt(from_agent, from_instance, body)
        )
        local_acceptance = await self._enqueue_local_prompt(
            to_agent,
            prompt_text,
            exchange_kind="reply",
            message_id=message_id,
            conversation_id=conversation_id,
            from_instance=from_instance,
            from_agent=from_agent,
            terminal_response_text=str((body or {}).get("text") or "").strip(),
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            payload_digest=payload_digest,
            reply_policy=wire_reply_policy(reply_policy),
            act_on_reply=act_on_reply,
        )
        if isinstance(local_acceptance, dict):
            request_id = str(local_acceptance.get("request_id") or "")
            session_id = str(local_acceptance.get("session_id") or "")
            run_id = str(local_acceptance.get("run_id") or "")
        else:
            request_id = str(local_acceptance or "")
            session_id = ""
            run_id = ""
        displayed_without_run = bool(
            isinstance(local_acceptance, dict)
            and str(local_acceptance.get("state") or "") == "displayed"
        )
        if not request_id and not displayed_without_run:
            return 502, self._error_payload("local_enqueue_failed", "Failed to inject reply into local agent", retryable=True, payload=payload)
        now = int(time.time())
        if correlated:
            correlated["state"] = "reply_delivered_locally"
            correlated["reply_message_id"] = message_id
            correlated["reply_delivered_at"] = now
        if outbound_correlation:
            self._mark_outbound_reply_delivered(in_reply_to, reply_message_id=message_id, delivered_at=now)
        self._inflight[message_id] = {
            "message_id": message_id,
            "conversation_id": conversation_id,
            "in_reply_to": in_reply_to,
            "from_instance": from_instance,
            "from_agent": from_agent,
            "to_instance": local_instance,
            "to_agent": to_agent,
            "request_id": request_id,
            "session_id": session_id,
            "run_id": run_id,
            "state": "reply_delivered_locally",
            "correlation_state": correlation_state,
            "route_trace": route_trace,
            "ttl": normalized_ttl,
            "created_at": now,
            "updated_at": now,
        }
        self._save_inflight()
        return 202, {
            "ok": True,
            "message_type": "ack",
            "message_id": message_id,
            "accepted": True,
            "state": "reply_delivered_locally",
            "request_id": request_id or None,
            "session_id": session_id or None,
            "run_id": run_id or None,
            "in_reply_to": in_reply_to,
            "conversation_id": conversation_id,
            "correlation_state": correlation_state,
            "normalized_ttl": normalized_ttl,
        }

    def _render_remote_message_prompt(self, from_agent: str, from_instance: str, body: dict) -> str:
        text = str((body or {}).get("text") or "").strip()
        return (
            f"System exchange message from {from_agent}@{from_instance}:\n{text}\n\n"
            "Protocol rule: respond once in your normal assistant response. "
            "Do not send Hchat, protocol messages, acknowledgements, or a "
            "separate reply; the protocol returns this response automatically."
        )

    def _render_remote_reply_prompt(self, from_agent: str, from_instance: str, body: dict) -> str:
        text = str((body or {}).get("text") or "").strip()
        return (
            f"System exchange reply from {from_agent}@{from_instance}:\n{text}\n\n"
            "Terminal protocol notice: this reply is archived for the user as its "
            "own message. Do not answer the peer, summarize the body, acknowledge, "
            "confirm, or send any Hchat/protocol message. This reply closes the "
            "exchange."
        )

    def _render_remote_act_on_reply_prompt(
        self,
        from_agent: str,
        from_instance: str,
        body: dict,
    ) -> str:
        from orchestrator.hchat_reply_policy import ACT_ON_REPLY_INSTRUCTION

        text = str((body or {}).get("text") or "").strip()
        return (
            f"System exchange reply from {from_agent}@{from_instance}:\n{text}\n\n"
            f"{ACT_ON_REPLY_INSTRUCTION}"
        )

    async def _enqueue_local_prompt(
        self,
        agent_name: str,
        text: str,
        *,
        exchange_kind: str,
        message_id: str,
        conversation_id: str,
        from_instance: str,
        from_agent: str,
        to_instance: str | None = None,
        to_agent: str | None = None,
        route_trace: list[str] | None = None,
        authenticated_peer: str | None = None,
        network_authentication: str = "not_verified",
        private_authorization_proofs: list[dict[str, Any]] | None = None,
        authorization_resources: list[str] | None = None,
        authorization_content_text: str | None = None,
        terminal_response_text: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        originated_at: str | None = None,
        idempotency_key: str | None = None,
        in_reply_to: str | None = None,
        payload_digest: str | None = None,
        reply_policy: str | None = None,
        act_on_reply: bool = False,
    ) -> dict[str, str] | None:
        terminal = exchange_kind in {"reply", "status"}
        hchat_message_type = (
            "delivery_status"
            if exchange_kind == "status"
            else "agent_reply"
            if terminal
            else "agent_message"
        )
        request_metadata = {
            "system_exchange": True,
            "system_exchange_kind": exchange_kind,
            "system_exchange_terminal": terminal,
            "protocol_message_id": message_id,
            "protocol_conversation_id": conversation_id,
            "protocol_from_instance": from_instance,
            "protocol_from_agent": from_agent,
            "connector_id": "remote",
            "ingress_transport": "remote.protocol",
            "session_surface": "remote",
            "session_channel_key": (
                f"{str(from_instance).strip().upper()}:"
                f"{str(conversation_id).strip()}"
            ),
        }
        resolved_target_instance = str(
            to_instance
            or getattr(self, "_instance_info", {}).get("instance_id")
            or ""
        ).strip().upper()
        resolved_target_agent = str(to_agent or agent_name).strip().casefold()
        resolved_peer = str(authenticated_peer or "").strip().upper()
        relay_chain = [
            str(item).strip().upper()
            for item in route_trace or ()
            if str(item).strip().upper()
            not in {str(from_instance).strip().upper(), resolved_target_instance}
        ]
        request_metadata.update(
            {
                "_message_source_reserved": "hchat",
                "_hchat_context": {
                    "from_agent": from_agent,
                    "from_instance": from_instance,
                    "to_agent": resolved_target_agent,
                    "to_instance": resolved_target_instance,
                    "authenticated_peer": resolved_peer,
                    "network_authentication": network_authentication,
                    "sender_assurance": (
                        "shared_network_member_declared"
                        if resolved_peer
                        else "declared"
                    ),
                    "relay_chain": relay_chain,
                    "message_id": message_id,
                    "idempotency_key": idempotency_key or f"hchat:{message_id}",
                    "payload_digest": payload_digest,
                    "originated_at": originated_at,
                    "message_type": hchat_message_type,
                    "conversation_id": conversation_id,
                    "in_reply_to": in_reply_to,
                    **({"reply_policy": reply_policy} if reply_policy else {}),
                    **({"act_on_reply": True} if act_on_reply else {}),
                    "origin_instance": {
                        "id": from_instance,
                        "assurance": (
                            "shared_network_hmac"
                            if resolved_peer == str(from_instance).strip().upper()
                            else "declared"
                        ),
                    },
                },
            }
        )
        from orchestrator.runtime_debug_reporting import (
            record_automatic_report_metadata,
        )

        # A debug report arriving over the Remote protocol queue must not
        # report its own failure, so the received body decides here.
        record_automatic_report_metadata(request_metadata, text)
        normalized_attachments = (
            canonical_hchat_attachment_manifest(attachments)
            if attachments
            else None
        )
        if normalized_attachments:
            request_metadata[HCHAT_ATTACHMENT_CLAIM_KEY] = normalized_attachments
        if private_authorization_proofs:
            from orchestrator.private_authorization import (
                authorization_content_sha256,
            )

            content_digest = authorization_content_sha256(
                text if authorization_content_text is None else authorization_content_text
            )
            request_metadata["_private_authorization_proofs"] = [
                dict(item)
                for item in private_authorization_proofs
                if isinstance(item, dict)
            ]
            request_metadata["_private_authorization_binding"] = {
                "message_id": message_id,
                "from_instance": from_instance,
                "from_agent": from_agent,
                "to_instance": resolved_target_instance,
                "to_agent": resolved_target_agent,
                "content_sha256": content_digest,
                "resources": list(authorization_resources or []),
            }
            request_metadata["_private_authorization_content_sha256"] = (
                content_digest
            )
        from orchestrator.message_context import seal_connector_evidence

        connector_claims = {
            key: request_metadata[key]
            for key in (
                "_message_source_reserved",
                "_hchat_context",
                "_private_authorization_proofs",
                "_private_authorization_binding",
                "_private_authorization_content_sha256",
                HCHAT_ATTACHMENT_CLAIM_KEY,
            )
            if key in request_metadata
        }
        connector_root = getattr(self, "_hashi_root", None)
        connector_evidence = (
            seal_connector_evidence(
                connector_root,
                claims=connector_claims,
                prompt=text,
            )
            if connector_root is not None
            else None
        )
        for key in connector_claims:
            request_metadata.pop(key, None)
        if connector_evidence is not None:
            request_metadata["_connector_evidence"] = connector_evidence
        if terminal and act_on_reply:
            # The sender asked this reply to start real work, so the turn keeps
            # its tools.  It still may not answer the peer: the runtime
            # suppresses the automatic reply and the egress fence blocks a
            # direct HChat send back to the original sender.
            request_metadata["hchat_act_on_reply"] = True
        elif terminal:
            # A receipt reply never starts a turn, and the legacy presentation
            # projection keeps the tool catalogue frozen so a model-generated
            # ACK/Hchat cannot start a new cross-instance conversation.
            request_metadata["tool_allowlist"] = []
            normalized_terminal_text = str(terminal_response_text or "").strip()
            if normalized_terminal_text:
                # The provider may absorb the reply for session continuity,
                # but the user-visible terminal body remains protocol-owned.
                request_metadata["system_exchange_terminal_text"] = (
                    normalized_terminal_text
                )
        payload = {
            "agent": agent_name,
            "text": text,
            "source": f"protocol:{exchange_kind}",
            "request_metadata": request_metadata,
            "idempotency_key": idempotency_key or f"hchat:{message_id}",
            "message_id": message_id,
            "originated_at": originated_at,
            "message_type": hchat_message_type,
            **({"reply_policy": reply_policy} if reply_policy else {}),
        }
        if normalized_attachments:
            payload["remote_attachments"] = normalized_attachments
        last_exc = None
        for host, port in self._local_workbench_routes():
            if not self._probe_local_workbench(host, port):
                continue
            url = local_http_url(port, "/api/chat", host=host)
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda u=url: self._post_json(u, payload, timeout=10),
                )
                if result.get("ok"):
                    if str(result.get("state") or "") == "displayed":
                        return {
                            key: value
                            for key, value in {
                                "state": "displayed",
                                "session_id": str(result.get("session_id") or "").strip(),
                                "message_id": str(result.get("message_id") or "").strip(),
                            }.items()
                            if value
                        }
                    request_id = str(result.get("request_id") or "").strip()
                    if not request_id:
                        continue
                    return {
                        key: value
                        for key, value in {
                            "request_id": request_id,
                            "session_id": str(result.get("session_id") or "").strip(),
                            "run_id": str(result.get("run_id") or "").strip(),
                            "message_id": str(result.get("message_id") or "").strip(),
                        }.items()
                        if value
                    }
            except Exception as exc:
                last_exc = exc
        if last_exc:
            logger.warning("Protocol local enqueue failed: %s", last_exc)
        return None

    async def _resolve_request_identity(
        self, agent_name: str, request_id: str
    ) -> dict[str, str] | None:
        """Recover a legacy in-flight item's durable Session and Run IDs."""

        encoded_agent = quote(str(agent_name), safe="")
        encoded_request = quote(str(request_id), safe="")
        path = (
            f"/api/agents/{encoded_agent}/requests/{encoded_request}"
            "/activity?after_sequence=0&limit=1"
        )
        for host, port in self._local_workbench_routes():
            if not self._probe_local_workbench(host, port):
                continue
            url = local_http_url(port, path, host=host)
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda u=url: self._get_json(u, timeout=10),
                )
                session_id = str(result.get("session_id") or "").strip()
                run_id = str(result.get("run_id") or "").strip()
                if result.get("ok") and session_id and run_id:
                    return {
                        "session_id": session_id,
                        "run_id": run_id,
                        "request_id": str(
                            result.get("request_id") or request_id
                        ).strip(),
                    }
            except Exception:
                continue
        return None

    async def _poll_session_result(
        self, agent_name: str, session_id: str, run_id: str
    ) -> dict[str, Any]:
        """Read the exact canonical Run and final Message, never transcript text."""

        last_exc = None
        path = (
            f"/api/v1/sessions/{quote(str(session_id), safe='')}"
            f"/runs/{quote(str(run_id), safe='')}"
        )
        for host, port in self._local_workbench_routes():
            if not self._probe_local_workbench(host, port):
                continue
            url = local_http_url(port, path, host=host)
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda u=url: self._get_json(u, timeout=10),
                )
                run = result.get("run") if isinstance(result, dict) else None
                if not result.get("ok") or not isinstance(run, dict):
                    raise RuntimeError("canonical Run lookup returned no Run")
                if str(run.get("session_id") or "") != str(session_id):
                    raise RuntimeError("canonical Run Session mismatch")
                if str(run.get("run_id") or "") != str(run_id):
                    raise RuntimeError("canonical Run identity mismatch")
                final_message = result.get("final_message")
                text = ""
                attachments: list[dict[str, Any]] = []
                if isinstance(final_message, dict):
                    if str(final_message.get("message_id") or "") != str(
                        run.get("final_message_id") or ""
                    ):
                        raise RuntimeError("canonical final Message mismatch")
                    text = str(final_message.get("text") or "")
                    for raw_part in final_message.get("content") or ():
                        if not isinstance(raw_part, dict):
                            continue
                        part_type = str(
                            raw_part.get("type") or ""
                        ).strip().casefold()
                        if part_type in {"attachment", "media"}:
                            attachment_id = str(
                                raw_part.get("attachment_id") or ""
                            ).strip()
                            if not attachment_id:
                                continue
                            attachments.append(
                                {
                                    "kind": "attachment",
                                    "attachment_id": attachment_id,
                                    "filename": str(
                                        raw_part.get("filename") or "attachment"
                                    ),
                                    "mime_type": str(
                                        raw_part.get("mime_type")
                                        or "application/octet-stream"
                                    ),
                                    "size_bytes": int(
                                        raw_part.get("size_bytes") or 0
                                    ),
                                    "sha256": str(
                                        raw_part.get("sha256") or ""
                                    ).strip().casefold(),
                                    "caption": str(
                                        raw_part.get("caption") or ""
                                    ),
                                }
                            )
                        elif part_type == "audio":
                            asset_id = str(
                                raw_part.get("asset_id") or ""
                            ).strip()
                            if not asset_id:
                                continue
                            audio_format = str(
                                raw_part.get("format") or "ogg"
                            ).strip().casefold()
                            attachments.append(
                                {
                                    "kind": "audio_asset",
                                    "asset_id": asset_id,
                                    "filename": str(
                                        raw_part.get("filename")
                                        or f"assistant-audio.{audio_format}"
                                    ),
                                    "mime_type": str(
                                        raw_part.get("mime_type")
                                        or f"audio/{audio_format}"
                                    ),
                                    "size_bytes": int(
                                        raw_part.get("size_bytes") or 0
                                    ),
                                    "sha256": str(
                                        raw_part.get("sha256") or ""
                                    ).strip().casefold(),
                                    "caption": str(
                                        raw_part.get("caption") or ""
                                    ),
                                }
                            )
                return {
                    "state": str(run.get("state") or "queued"),
                    "request_id": str(run.get("request_id") or ""),
                    "session_id": str(session_id),
                    "run_id": str(run_id),
                    "text": text,
                    "attachments": attachments,
                    "error_code": str(run.get("error_code") or ""),
                }
            except Exception as exc:
                last_exc = exc
        raise last_exc or RuntimeError("canonical Run poll failed")

    async def _process_superloop_receipts(self) -> None:
        root = getattr(self, "_hashi_root", None)
        if root is None or not (root / "superloops" / "loops").is_dir():
            return
        from orchestrator.superloop_receipts import SuperloopReceiptService
        from orchestrator.superloop_store import SuperloopStore

        receipts = [dict(item) for item in self._inflight.values() if item.get("state") == "reply_delivered_locally"]
        def enqueue(payload: dict) -> str | None:
            for host, port in self._local_workbench_routes():
                if not self._probe_local_workbench(host, port):
                    continue
                try:
                    result = self._post_json(local_http_url(port, "/api/chat", host=host), payload, timeout=10)
                    if result.get("ok") and result.get("request_id"):
                        return str(result["request_id"])
                except Exception:
                    continue
            return None

        def activity(agent: str, request_id: str) -> dict | None:
            path = f"/api/agents/{quote(agent, safe='')}/requests/{quote(request_id, safe='')}/activity?limit=1"
            for host, port in self._local_workbench_routes():
                if not self._probe_local_workbench(host, port):
                    continue
                try:
                    result = self._get_json(local_http_url(port, path, host=host), timeout=10)
                    if result.get("ok"):
                        return result
                except Exception:
                    continue
            return None

        def resolve_session(agent: str, request_id: str) -> str | None:
            result = activity(agent, request_id) or {}
            return str(result["session_id"]) if result.get("session_id") else None

        try:
            service = getattr(self, "_superloop_receipt_service", None)
            if service is None:
                service = self._superloop_receipt_service = SuperloopReceiptService(
                    SuperloopStore(root / "superloops"), local_instance=str(self._instance_info.get("instance_id") or ""),
                )
            await asyncio.get_running_loop().run_in_executor(None, service.process, receipts, enqueue, resolve_session, activity)
        except Exception:
            logger.exception("Superloop receipt review deferred; durable receipt retained")

    async def _process_inflight_once(self) -> None:
        await self._process_superloop_receipts()
        if not self._inflight:
            return
        dirty = False
        now = time.time()
        for message_id, item in list(self._inflight.items()):
            state = str(item.get("state") or "")
            if (
                state in TERMINAL_INFLIGHT_STATES
                and not item.get("delivery_status_pending")
            ):
                continue
            try:
                changed = await self._advance_inflight_item(item, now=now)
                dirty = dirty or changed
                self._inflight[message_id] = item
            except Exception as exc:
                logger.warning("Failed processing inflight %s: %s", message_id, exc)
        if dirty:
            self._save_inflight()

    async def _flush_pending_delivery_status(
        self,
        item: dict,
        *,
        now: float,
    ) -> bool:
        pending = str(item.get("delivery_status_pending") or "").strip()
        if not pending:
            return False
        sent = await self._send_delivery_status(
            item,
            pending,
            reason=str(item.get("delivery_status_reason") or "").strip() or None,
        )
        item["updated_at"] = int(now)
        if sent:
            item["delivery_status_notified_state"] = pending
            item.pop("delivery_status_pending", None)
            item.pop("delivery_status_reason", None)
            item.pop("delivery_status_error_code", None)
        return True

    async def _advance_inflight_item(self, item: dict, *, now: float) -> bool:
        if item.get("delivery_status_pending"):
            return await self._flush_pending_delivery_status(item, now=now)
        if str(item.get("state") or "") == "awaiting_confirmation":
            confirmation_id = str(item.get("confirmation_id") or "").strip()
            owner_id = str(item.get("owner_id") or "").strip()
            if not confirmation_id or not owner_id:
                item["state"] = "failed"
                item["error_code"] = "confirmation_identity_missing"
                item["updated_at"] = int(now)
                return True
            from orchestrator.ingress_confirmation import (
                ConfirmationNotFoundError,
                IngressConfirmationService,
            )

            try:
                confirmation = IngressConfirmationService(
                    self._frontend_session_store()
                ).get(
                    confirmation_id,
                    owner_id=owner_id,
                )
            except ConfirmationNotFoundError:
                item["state"] = "failed"
                item["error_code"] = "confirmation_not_found"
                item["updated_at"] = int(now)
                return True
            confirmation_state = str(confirmation.get("state") or "")
            if confirmation_state in {"awaiting_confirmation", "confirming"}:
                return False
            if confirmation_state == "discarded":
                item["state"] = "discarded"
                item["delivery_status_pending"] = "discarded"
                return await self._flush_pending_delivery_status(item, now=now)
            if confirmation_state == "expired":
                item["state"] = "confirmation_expired"
                item["delivery_status_pending"] = "confirmation_expired"
                item["delivery_status_reason"] = "confirmation_timeout_15m"
                return await self._flush_pending_delivery_status(item, now=now)
            if confirmation_state == "superseded":
                item["state"] = "confirmation_superseded"
                item["delivery_status_pending"] = "confirmation_superseded"
                item["delivery_status_reason"] = "session_context_advanced"
                return await self._flush_pending_delivery_status(item, now=now)
            if confirmation_state != "confirmed":
                return False
            if confirmation.get("message_kind") == "hchat_reply":
                in_reply_to = str(item.get("in_reply_to") or "").strip()
                correlated = self._inflight.get(in_reply_to) if in_reply_to else None
                if correlated:
                    correlated["state"] = "reply_delivered_locally"
                    correlated["reply_message_id"] = item.get("message_id")
                    correlated["reply_delivered_at"] = int(now)
                if in_reply_to and not correlated:
                    self._mark_outbound_reply_delivered(
                        in_reply_to,
                        reply_message_id=str(item.get("message_id") or ""),
                        delivered_at=int(now),
                    )
                item["state"] = "reply_delivered_locally"
                item["delivery_status_pending"] = "displayed"
                return await self._flush_pending_delivery_status(item, now=now)
            run_id = str(confirmation.get("run_id") or "").strip()
            if not run_id:
                return False
            try:
                run = self._frontend_session_store().get_run(
                    run_id,
                    owner_id=owner_id,
                )
            except Exception:
                return False
            item.update(
                {
                    "run_id": run_id,
                    "session_id": str(run.get("session_id") or ""),
                    "request_id": str(run.get("request_id") or ""),
                    "state": str(run.get("state") or "queued"),
                    "updated_at": int(now),
                }
            )
            item["delivery_status_pending"] = "executed"
            return await self._flush_pending_delivery_status(item, now=now)

        agent_name = str(item.get("to_agent") or "").lower()
        changed = False
        session_id = str(item.get("session_id") or "").strip()
        run_id = str(item.get("run_id") or "").strip()
        if not session_id or not run_id:
            identity = await self._resolve_request_identity(
                agent_name, str(item.get("request_id") or "")
            )
            if identity is None:
                return False
            session_id = identity["session_id"]
            run_id = identity["run_id"]
            item.update(identity)
            changed = True
        result = await self._poll_session_result(agent_name, session_id, run_id)
        state = str(result.get("state") or "queued")
        if state == "completed":
            from orchestrator.hchat_reply_policy import (
                REPLY_POLICY_NO_REPLY,
                normalize_reply_policy,
            )

            if normalize_reply_policy(item.get("reply_policy")) == REPLY_POLICY_NO_REPLY:
                # A one-way notice: the work is done and nothing goes back to
                # the sender.  This runs before the canonical-final-message
                # requirement because a one-way turn may answer with nothing,
                # and because this path is also the restart-recovery path.
                item["state"] = "reply_suppressed"
                item["delivery_status_pending"] = "executed"
                item["updated_at"] = int(now)
                return await self._flush_pending_delivery_status(item, now=now)
            reply_text = str(result.get("text") or "").strip()
            reply_attachments = [
                dict(item)
                for item in result.get("attachments") or ()
                if isinstance(item, dict)
            ]
            if not reply_text and not reply_attachments:
                item["state"] = "failed"
                item["error_code"] = "canonical_final_message_missing"
                item["updated_at"] = int(now)
                return True
            item["reply_attachments"] = reply_attachments
            delivery = await self._dispatch_agent_reply(item, reply_text)
            item["reply_text"] = reply_text
            item["state"] = (
                "reply_sent"
                if delivery["sent"]
                else "reply_failed"
                if delivery["known_failure"]
                else "reply_unknown"
            )
            item.pop("reply_failure_known", None)
            item["updated_at"] = int(now)
            return True
        if state in {"failed", "stopped", "superseded", "interrupted"}:
            item["state"] = "failed"
            item["error_code"] = str(
                result.get("error_code") or f"remote_run_{state}"
            )
            item["updated_at"] = int(now)
            return True
        if item.get("state") != state:
            item["state"] = state
            item["updated_at"] = int(now)
            changed = True
        return changed

    def _frontend_session_store(self):
        """Open the PAO Session database used by the local Function runtime."""

        from orchestrator.session_store import SessionStore

        cached = getattr(self, "_fc_session_store", None)
        if isinstance(cached, SessionStore):
            return cached
        root = Path(self._hashi_root)
        cached = SessionStore(
            root / "state" / "sessions.sqlite3",
            instance_id=str(
                self._instance_info.get("instance_id") or "HASHI"
            ),
            attachment_root=root / "media" / "session_attachments",
        )
        self._fc_session_store = cached
        return cached

    async def _dispatch_agent_reply(
        self,
        item: dict[str, Any],
        reply_text: str,
    ) -> dict[str, Any]:
        """Claim the canonical FC Event before the Remote transport effect."""

        async def legacy_compatibility() -> dict[str, Any]:
            sent = bool(await self._send_agent_reply(item, reply_text))
            known = bool(item.get("reply_failure_known"))
            return {
                "sent": sent,
                "known_failure": known,
                "state": "delivered" if sent else "failed" if known else "unknown",
            }

        if not getattr(self, "_hashi_root", None):
            return await legacy_compatibility()
        session_id = str(item.get("session_id") or "").strip()
        request_id = str(item.get("request_id") or "").strip()
        from_instance = str(item.get("from_instance") or "").strip().upper()
        conversation_id = str(item.get("conversation_id") or "").strip()
        if not all((session_id, request_id, from_instance, conversation_id)):
            return await legacy_compatibility()

        from orchestrator.session_store import SessionNotFound

        store = self._frontend_session_store()
        try:
            session = store.get_session(session_id)
        except SessionNotFound:
            return await legacy_compatibility()
        owner_id = str(session["owner_id"])
        channel_key = f"{from_instance}:{conversation_id}"
        claim_result = store.claim_run_delivery_outbox(
            request_id=request_id,
            owner_id=owner_id,
            surface="remote",
            channel_key=channel_key,
            worker_id=f"fc-remote-{request_id}",
        )
        if claim_result is None:
            return await legacy_compatibility()
        claim_state = str(claim_result.get("state") or "").casefold()
        if claim_state != "claimed" or "claim" not in claim_result:
            if claim_state == "completed":
                event_id = str(claim_result.get("event_id") or "")
                receipts = (
                    store.frontend_delivery_receipts(
                        session_id=session_id,
                        owner_id=owner_id,
                        event_id=event_id,
                    )
                    if event_id
                    else []
                )
                sent = any(
                    row.get("status") in {"accepted", "delivered", "duplicate"}
                    for row in receipts
                )
                return {
                    "sent": sent,
                    "known_failure": not sent,
                    "state": "already_completed",
                }
            return {
                "sent": False,
                "known_failure": claim_state
                in {"failed", "suppressed", "missing_outbox"},
                "state": claim_state or "unknown",
            }

        from orchestrator.frontend_dispatch import (
            FrontendDispatcher,
            OutcomeConnectorAdapter,
        )

        transport_outcome: dict[str, Any] = {}

        async def send_standard_event(event, *, endpoint_id):
            del endpoint_id
            text_blocks = [
                str(block.get("text") or "")
                for block in event.get("content_blocks") or ()
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            semantic_text = "\n".join(text_blocks).strip()
            media_ids = [
                str(block.get("attachment_id") or "")
                for block in event.get("content_blocks") or ()
                if isinstance(block, dict) and block.get("type") == "media_ref"
            ]
            expected_media_ids = [
                str(
                    attachment.get("attachment_id")
                    or attachment.get("asset_id")
                    or ""
                )
                for attachment in item.get("reply_attachments") or ()
                if isinstance(attachment, dict)
            ]
            if media_ids != expected_media_ids:
                raise ValueError("Remote attachment projection mismatch")
            if not semantic_text and not media_ids:
                raise ValueError("standard frontend Event has no reply content")
            sent = bool(await self._send_agent_reply(item, semantic_text))
            known_failure = bool(item.get("reply_failure_known"))
            outcome = {
                "attempted": True,
                "delivered": sent,
                "state": (
                    "delivered" if sent else "failed" if known_failure else "unknown"
                ),
                "message_id": (
                    f"{item.get('message_id')}:reply" if sent else None
                ),
            }
            transport_outcome.update(outcome)
            return outcome

        dispatcher = FrontendDispatcher(
            store,
            worker_id=f"fc-remote-{request_id}",
            adapters={
                "remote": OutcomeConnectorAdapter("remote", send_standard_event)
            },
        )
        result = await dispatcher.dispatch_claimed_task(
            claim_result["claim"],
            session_id=session_id,
            owner_id=owner_id,
        )
        if transport_outcome.get("delivered"):
            return {"sent": True, "known_failure": False, "state": "delivered"}
        status = str(result.get("status") or "unknown")
        known_failure = bool(item.get("reply_failure_known")) or status in {
            "failed",
            "suppressed",
        }
        return {
            "sent": False,
            "known_failure": known_failure,
            "state": "failed" if known_failure else "unknown",
        }

    async def _send_delivery_status(
        self,
        item: dict[str, Any],
        status: str,
        *,
        reason: str | None = None,
    ) -> bool:
        """Return a durable presentation-only outcome to the sending Agent."""

        from orchestrator.hchat_delivery_status import (
            delivery_status_message_id,
            encode_delivery_status,
        )

        instance_id = str(item.get("from_instance") or "").strip().upper()
        peer = self._peer_registry.get_peer(instance_id) if self._peer_registry else None
        if peer is not None:
            live_status = str(
                (peer.properties or {}).get("live_status") or ""
            ).strip().lower()
            if live_status in {"stale", "offline"}:
                await self._refresh_single_peer_liveness(peer)
                peer = (
                    self._peer_registry.get_peer(instance_id)
                    if self._peer_registry
                    else peer
                )
        peer_capabilities = {
            str(value) for value in getattr(peer, "capabilities", ()) or ()
        }
        if peer is not None and "hchat_delivery_status_v1" not in peer_capabilities:
            item["delivery_status_error_code"] = (
                "hchat_delivery_status_capability_missing"
            )
            return False
        route = self._resolve_peer_route(instance_id)
        if route is None:
            return False
        original_message_id = str(item.get("message_id") or "").strip()
        if not original_message_id:
            return False
        notices = item.setdefault("delivery_status_notices", {})
        notice = notices.get(status)
        if not isinstance(notice, dict):
            notice = {
                "message_id": delivery_status_message_id(
                    original_message_id, status
                ),
                "originated_at": datetime.now(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
            }
            notices[status] = notice
        status_message_id = str(notice["message_id"])
        originated_at = str(notice["originated_at"])
        payload = {
            "message_type": "delivery_status",
            "message_id": status_message_id,
            "idempotency_key": f"hchat:{status_message_id}",
            "conversation_id": item.get("conversation_id"),
            "in_reply_to": original_message_id,
            "from_instance": self._instance_info.get("instance_id"),
            "from_agent": item.get("to_agent"),
            "to_instance": item.get("from_instance"),
            "to_agent": item.get("reply_target_agent") or item.get("from_agent"),
            "body": {
                "text": encode_delivery_status(
                    original_message_id=original_message_id,
                    state=status,
                    reason=reason,
                ),
                "originated_at": originated_at,
            },
            "hop_count": 0,
            "ttl": min(
                int(item.get("ttl") or self._max_allowed_ttl),
                self._max_allowed_ttl,
            ),
            "route_trace": [
                str(self._instance_info.get("instance_id") or "").upper()
            ],
            "originated_at": originated_at,
            "created_at": originated_at,
        }
        urls = self._candidate_urls(
            route["host"], route["port"], "/protocol/message"
        )
        if not urls:
            return False
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: self._post_json(urls[0], payload, timeout=10),
            )
            self._record_route_probe(
                instance_id, route["host"], int(route["port"]), ok=True
            )
            if self._response_confirms_terminal_duplicate(result, payload):
                return True
            if self._response_is_error(result):
                item["delivery_status_error_code"] = "delivery_status_rejected"
                return False
            return bool(result.get("ok", True))
        except Exception as exc:
            self._record_route_probe(
                instance_id, route["host"], int(route["port"]), ok=False
            )
            logger.warning(
                "Delivery status %s for %s has unknown outcome: %s",
                status,
                original_message_id,
                exc,
            )
            return False

    async def _send_agent_reply(self, item: dict, reply_text: str) -> bool:
        instance_id = str(item.get("from_instance") or "")
        peer = self._peer_registry.get_peer(instance_id) if self._peer_registry else None
        if peer is not None:
            live_status = str((peer.properties or {}).get("live_status") or "").strip().lower()
            if live_status in {"stale", "offline"}:
                await self._refresh_single_peer_liveness(peer)
                peer = (
                    self._peer_registry.get_peer(instance_id)
                    if self._peer_registry
                    else peer
                )
        if peer is not None and "message_freshness_v1" not in {
            str(value) for value in getattr(peer, "capabilities", ()) or ()
        }:
            item["reply_failure_known"] = True
            item["reply_error_code"] = "message_freshness_capability_missing"
            logger.warning(
                "Cannot send HChat reply to %s: peer lacks message_freshness_v1",
                instance_id,
            )
            return False
        route = self._resolve_peer_route(instance_id)
        if route is None:
            logger.warning("Cannot send reply for %s: origin peer unavailable", item.get("message_id"))
            return False
        reply_message_id = str(
            item.setdefault("reply_message_id", f"{item['message_id']}:reply")
        )
        reply_originated_at = str(
            item.setdefault(
                "reply_originated_at",
                datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            )
        )
        payload = {
            "message_type": "agent_reply",
            "message_id": reply_message_id,
            "idempotency_key": f"hchat:{reply_message_id}",
            "conversation_id": item.get("conversation_id"),
            "in_reply_to": item.get("message_id"),
            "from_instance": self._instance_info.get("instance_id"),
            "from_agent": item.get("to_agent"),
            "to_instance": item.get("from_instance"),
            "to_agent": item.get("reply_target_agent") or item.get("from_agent"),
            "body": {"text": reply_text, "originated_at": reply_originated_at},
            "hop_count": 0,
            "ttl": min(int(item.get("ttl") or self._max_allowed_ttl), self._max_allowed_ttl),
            "route_trace": [str(self._instance_info.get("instance_id") or "").upper()],
            "originated_at": reply_originated_at,
            "created_at": reply_originated_at,
        }
        reply_attachments = [
            dict(attachment)
            for attachment in item.get("reply_attachments") or ()
            if isinstance(attachment, dict)
        ]
        if reply_attachments:
            peer = (
                self._peer_registry.get_peer(instance_id)
                if self._peer_registry
                else None
            )
            capabilities = {
                str(value)
                for value in getattr(peer, "capabilities", ()) or ()
            }
            if "message_attachments_v1" not in capabilities:
                item["reply_failure_known"] = True
                item["reply_error_code"] = "attachment_capability_missing"
                logger.warning(
                    "Cannot send attachment reply %s: peer %s lacks message_attachments_v1",
                    payload["message_id"],
                    instance_id,
                )
                return False
            return await self._send_agent_reply_attachments(
                item=item,
                route=route,
                payload=payload,
                attachments=reply_attachments,
            )
        urls = self._candidate_urls(route["host"], route["port"], "/protocol/message")
        if not urls:
            return False
        url = urls[0]
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: self._post_json(url, payload, timeout=10),
            )
            self._record_route_probe(
                instance_id, route["host"], int(route["port"]), ok=True
            )
            if self._response_confirms_terminal_duplicate(result, payload):
                logger.info(
                    "Reply %s was already terminal at %s; accepting duplicate rejection as delivery success",
                    payload["message_id"],
                    route.get("instance_id"),
                )
                return True
            if self._response_is_error(result):
                item["reply_failure_known"] = True
                item["reply_error_code"] = "reply_rejected"
                return False
            return bool(result.get("ok", True))
        except Exception as exc:
            self._record_route_probe(
                instance_id, route["host"], int(route["port"]), ok=False
            )
            logger.warning(
                "Reply send via %s has unknown outcome; no alternate replay: %s",
                url,
                exc,
            )
            return False

    def _get_bytes(self, url: str, timeout: int = 10) -> bytes:
        request = urllib_request.Request(url, method="GET")
        context = (
            ssl._create_unverified_context()
            if str(url).startswith("https://")
            else None
        )
        with urllib_request.urlopen(
            request, timeout=timeout, context=context
        ) as response:
            return bytes(response.read())

    async def _read_local_reply_attachment(
        self,
        *,
        session_id: str,
        attachment: dict[str, Any],
    ) -> bytes:
        kind = str(attachment.get("kind") or "").strip().casefold()
        identifier = str(
            attachment.get("attachment_id")
            if kind == "attachment"
            else attachment.get("asset_id")
            or ""
        ).strip()
        if not identifier:
            raise ValueError("reply attachment identity is missing")
        if kind == "attachment":
            path = (
                f"/api/v1/sessions/{quote(session_id, safe='')}"
                f"/attachments/{quote(identifier, safe='')}/content"
            )
        elif kind == "audio_asset":
            path = (
                f"/api/v1/sessions/{quote(session_id, safe='')}"
                f"/audio-assets/{quote(identifier, safe='')}"
            )
        else:
            raise ValueError("reply attachment kind is unsupported")
        last_error: Exception | None = None
        for host, port in self._local_workbench_routes():
            if not self._probe_local_workbench(host, port):
                continue
            url = local_http_url(port, path, host=host)
            try:
                payload = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda target=url: self._get_bytes(target, timeout=10),
                )
                declared_size = int(attachment.get("size_bytes") or 0)
                if declared_size and len(payload) != declared_size:
                    raise ValueError("reply attachment size changed")
                declared_digest = str(
                    attachment.get("sha256") or ""
                ).strip().casefold()
                if (
                    declared_digest
                    and hashlib.sha256(payload).hexdigest() != declared_digest
                ):
                    raise ValueError("reply attachment content changed")
                return payload
            except Exception as exc:
                last_error = exc
        raise last_error or RuntimeError("reply attachment bytes are unavailable")

    async def _send_agent_reply_attachments(
        self,
        *,
        item: dict[str, Any],
        route: dict[str, Any],
        payload: dict[str, Any],
        attachments: list[dict[str, Any]],
    ) -> bool:
        """Upload all managed reply bytes, then commit one correlated reply."""

        prepared: list[tuple[dict[str, Any], bytes]] = []
        try:
            for attachment in attachments:
                prepared.append(
                    (
                        attachment,
                        await self._read_local_reply_attachment(
                            session_id=str(item.get("session_id") or ""),
                            attachment=attachment,
                        ),
                    )
                )
        except Exception as exc:
            item["reply_failure_known"] = True
            item["reply_error_code"] = "reply_attachment_unavailable"
            logger.warning("Reply attachment preparation failed: %s", exc)
            return False

        def _url(path: str) -> str:
            candidates = self._candidate_urls(
                route["host"], route["port"], path
            )
            if not candidates:
                raise RuntimeError("reply attachment route is unavailable")
            return candidates[0]

        staged: list[dict[str, Any]] = []
        for index, (attachment, content) in enumerate(prepared, start=1):
            attachment_id = f"att-{index}"
            upload_payload = {
                "message_id": payload["message_id"],
                "from_instance": payload["from_instance"],
                "attachment_id": attachment_id,
                "filename": Path(
                    str(attachment.get("filename") or f"attachment-{index}")
                ).name,
                "mime_type": str(
                    attachment.get("mime_type") or "application/octet-stream"
                ),
                "content_b64": base64.b64encode(content).decode("ascii"),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda target=_url("/attachments/upload"), body=upload_payload: self._post_json(
                        target, body, timeout=15
                    ),
                )
            except Exception as exc:
                logger.warning(
                    "Reply attachment upload has unknown outcome; no replay: %s",
                    exc,
                )
                return False
            if self._response_is_error(result) or not result.get("ok"):
                item["reply_failure_known"] = True
                item["reply_error_code"] = "reply_attachment_upload_rejected"
                await self._cancel_reply_attachment_uploads(
                    route=route,
                    message_id=str(payload["message_id"]),
                    from_instance=str(payload["from_instance"]),
                    staged=staged,
                )
                return False
            pending = dict(result.get("attachment") or {})
            staged.append(
                {
                    "attachment_id": attachment_id,
                    "pending_upload_id": str(
                        pending.get("pending_upload_id") or ""
                    ),
                    "filename": upload_payload["filename"],
                    "mime_type": upload_payload["mime_type"],
                    "size_bytes": len(content),
                    "sha256": upload_payload["sha256"],
                    "caption": str(attachment.get("caption") or ""),
                }
            )

        commit_payload = {**payload, "attachments": staged}
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: self._post_json(
                    _url("/protocol/message-with-attachments"),
                    commit_payload,
                    timeout=15,
                ),
            )
        except Exception as exc:
            logger.warning(
                "Attachment reply commit has unknown outcome; no replay or cancel: %s",
                exc,
            )
            return False
        if self._response_confirms_terminal_duplicate(result, payload):
            return True
        if self._response_is_error(result) or not result.get("ok", True):
            item["reply_failure_known"] = True
            item["reply_error_code"] = "reply_attachment_commit_rejected"
            await self._cancel_reply_attachment_uploads(
                route=route,
                message_id=str(payload["message_id"]),
                from_instance=str(payload["from_instance"]),
                staged=staged,
            )
            return False
        return True

    async def _cancel_reply_attachment_uploads(
        self,
        *,
        route: dict[str, Any],
        message_id: str,
        from_instance: str,
        staged: list[dict[str, Any]],
    ) -> None:
        pending_ids = [
            str(item.get("pending_upload_id") or "")
            for item in staged
            if str(item.get("pending_upload_id") or "")
        ]
        if not pending_ids:
            return
        candidates = self._candidate_urls(
            route["host"], route["port"], "/attachments/upload/cancel"
        )
        if not candidates:
            return
        body = {
            "message_id": message_id,
            "from_instance": from_instance,
            "pending_upload_ids": pending_ids,
            "reason": "reply_commit_rejected",
        }
        try:
            await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: self._post_json(candidates[0], body, timeout=10),
            )
        except Exception as exc:
            logger.warning("Reply attachment cleanup failed safely: %s", exc)

    def _error_payload(self, code: str, message: str, *, retryable: bool, payload: dict) -> dict:
        return {
            "ok": False,
            "message_type": "error",
            "body": {
                "code": code,
                "message": message,
                "retryable": bool(retryable),
                "failed_message_id": payload.get("message_id"),
                "conversation_id": payload.get("conversation_id"),
                "from_instance": payload.get("from_instance"),
                "from_agent": payload.get("from_agent"),
                "to_instance": payload.get("to_instance") or self._instance_info.get("instance_id"),
                "to_agent": payload.get("to_agent"),
                "details": {},
            },
        }

    def _mark_nonterminal_inflight_abandoned_after_restart(self) -> bool:
        """Make restart adoption explicit instead of leaving old inflight state ambiguous."""
        changed = False
        now = int(time.time())
        for message_id, item in list(self._inflight.items()):
            if not isinstance(item, dict):
                continue
            state = str(item.get("state") or "")
            if state in TERMINAL_INFLIGHT_STATES:
                continue
            if state == "awaiting_confirmation" and item.get("confirmation_id"):
                # The PAO confirmation ledger is restart-safe and authoritative;
                # keep polling it instead of abandoning a visible user decision.
                continue
            item["previous_state"] = state or "unknown"
            item["state"] = "abandoned_after_restart"
            item["abandoned_reason"] = "sidecar_restart_without_rebind"
            item["updated_at"] = now
            self._inflight[message_id] = item
            changed = True
        return changed

    def _load_outbound_correlations(self) -> dict[str, dict[str, Any]]:
        data = self._load_json(self._outbound_path)
        messages = data.get("messages", {}) if isinstance(data, dict) else {}
        return messages if isinstance(messages, dict) else {}

    def _save_outbound_correlations(self, messages: dict[str, dict[str, Any]]) -> None:
        self._outbound_path.write_text(
            json.dumps({"messages": messages}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _outbound_correlation_for(self, message_id: str) -> dict[str, Any] | None:
        item = self._load_outbound_correlations().get(str(message_id or "").strip())
        return item if isinstance(item, dict) else None

    def _mark_outbound_reply_delivered(self, message_id: str, *, reply_message_id: str, delivered_at: int) -> None:
        messages = self._load_outbound_correlations()
        item = messages.get(str(message_id or "").strip())
        if not isinstance(item, dict):
            return
        item["state"] = "reply_delivered_locally"
        item["reply_message_id"] = reply_message_id
        item["reply_delivered_at"] = delivered_at
        item["updated_at"] = delivered_at
        messages[str(message_id).strip()] = item
        self._save_outbound_correlations(messages)

    def _mark_outbound_delivery_status(
        self,
        message_id: str,
        *,
        status: str,
        status_message_id: str,
        updated_at: int,
    ) -> None:
        messages = self._load_outbound_correlations()
        item = messages.get(str(message_id or "").strip())
        if not isinstance(item, dict):
            return
        item["state"] = str(status)
        item["delivery_status"] = str(status)
        item["delivery_status_message_id"] = str(status_message_id)
        item["updated_at"] = int(updated_at)
        messages[str(message_id).strip()] = item
        self._save_outbound_correlations(messages)

    def _get_json(self, url: str, timeout: int = 10) -> dict:
        req = urllib_request.Request(url, method="GET")
        context = ssl._create_unverified_context() if str(url).startswith("https://") else None
        with urllib_request.urlopen(req, timeout=timeout, context=context) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post_json(self, url: str, payload: dict, timeout: int = 10) -> dict:
        body_bytes = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        path = urlsplit(url).path
        if self._shared_token and path in {
            "/attachments/upload",
            "/attachments/upload/cancel",
            "/protocol/announce",
            "/protocol/handshake",
            "/protocol/message",
            "/protocol/message-with-attachments",
        }:
            headers.update(
                build_auth_headers(
                    shared_token=self._shared_token,
                    method="POST",
                    path=path,
                    from_instance=str(self._instance_info.get("instance_id") or ""),
                    body_bytes=body_bytes,
                )
            )
        req = urllib_request.Request(
            url,
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        context = ssl._create_unverified_context() if str(url).startswith("https://") else None
        try:
            with urllib_request.urlopen(req, timeout=timeout, context=context) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8")
            try:
                result = json.loads(body) if body else {}
            except Exception:
                raise
            if isinstance(result, dict):
                result["__http_status"] = exc.code
        if (
            self._shared_token
            and path in {"/protocol/announce", "/protocol/handshake"}
            and isinstance(result, dict)
            and str(result.get("status") or "").lower() == "handshake_accept"
        ):
            response_auth = result.get("response_auth")
            authenticated_payload = {
                key: value
                for key, value in result.items()
                if key not in {"response_auth", "__http_status"}
            }
            if not verify_response_auth(
                shared_token=self._shared_token,
                request_nonce=str(headers.get(HEADER_NONCE) or ""),
                payload=authenticated_payload,
                response_auth=response_auth,
            ):
                raise RuntimeError("protocol handshake response authentication failed")
            result.pop("response_auth", None)
        return result

    def _response_is_error(self, result: dict) -> bool:
        if not isinstance(result, dict):
            return True
        status = int(result.get("__http_status") or 200)
        if status >= 400:
            return True
        if result.get("message_type") == "error":
            return True
        return result.get("ok", True) is False

    @staticmethod
    def _response_confirms_terminal_duplicate(result: dict, payload: dict) -> bool:
        """Recognize an authenticated peer's idempotent terminal reply receipt."""
        if not isinstance(result, dict) or not isinstance(payload, dict):
            return False
        try:
            status = int(result.get("__http_status") or 200)
        except (TypeError, ValueError):
            return False
        body = result.get("body")
        if status != 409 or result.get("message_type") != "error" or not isinstance(body, dict):
            return False
        return (
            body.get("code") == "duplicate_message"
            and body.get("retryable") is False
            and str(body.get("failed_message_id") or "")
            == str(payload.get("message_id") or "")
            and str(body.get("conversation_id") or "")
            == str(payload.get("conversation_id") or "")
        )

    def _candidate_urls(self, host: str, port: int, path: str) -> list[str]:
        try:
            port_num = int(port)
        except Exception:
            port_num = 0
        schemes = ("https", "http") if self._use_tls else ("http", "https")
        return [f"{scheme}://{host}:{port_num}{path}" for scheme in schemes]

    def _load_json(self, path: Path) -> dict:
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            return {}

    @staticmethod
    def _instances_file_signature(path: Path) -> tuple:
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

    def _load_instances(self) -> dict:
        path = self._hashi_root / "instances.json"
        now = time.monotonic()
        if (
            getattr(self, "_instances_cache_loaded", False)
            and now
            - float(getattr(self, "_last_instances_source_check_monotonic", 0.0))
            < float(getattr(self, "_instances_source_check_interval_seconds", 1.0))
        ):
            return getattr(self, "_instances_cache", {})
        self._last_instances_source_check_monotonic = now
        self._count_activity("instances_source_checks")
        signature = self._instances_file_signature(path)
        if (
            getattr(self, "_instances_cache_loaded", False)
            and signature == getattr(self, "_last_instances_file_signature", None)
        ):
            return getattr(self, "_instances_cache", {})
        data = self._load_json(path)
        instances = data.get("instances", {}) if isinstance(data, dict) else {}
        if not isinstance(instances, dict):
            instances = {}
        self._last_instances_file_signature = signature
        self._instances_cache_loaded = True
        self._instances_cache = instances
        if signature and signature[0] == "file":
            self._count_activity("instances_file_reads")
        return instances

    def _same_machine_hint(self, entry: dict) -> bool:
        if not isinstance(entry, dict):
            return False
        instances = self._load_instances()
        local_entry = instances.get(str(self._instance_info.get("instance_id") or "").lower(), {})
        local_profile = self._local_network_profile()
        local_entry = dict(local_entry)
        local_entry.setdefault("platform", self._instance_info.get("platform") or local_profile.get("environment_kind"))
        return same_machine_hint(
            local_entry=local_entry,
            target_entry=entry,
            target_platform=str(entry.get("platform") or ""),
            local_profile=local_profile,
        )

    def _candidate_hosts_for_entry(self, entry: dict) -> list[str]:
        return [candidate.host for candidate in self._route_candidates_for_entry(entry)]

    def _candidate_hosts_for_peer(self, peer) -> list[str]:
        candidates = self._route_candidates_for_peer(peer) if peer is not None else []
        return [candidate.host for candidate in candidates]

    def _route_candidates_for_entry(self, entry: dict) -> list:
        if not isinstance(entry, dict):
            return []
        port = int(entry.get("remote_port") or 0)
        if port <= 0:
            return []
        return build_route_candidates(
            target_entry=entry,
            remote_port=port,
            same_host=self._same_machine_hint(entry),
            address_candidates=list(entry.get("address_candidates") or []),
        )

    def _route_candidates_for_peer(self, peer) -> list:
        entry = self._load_instances().get(str(peer.instance_id or "").lower(), {})
        if not isinstance(entry, dict):
            entry = {}
        remote_port = int(getattr(peer, "port", 0) or entry.get("remote_port") or 0)
        if remote_port <= 0:
            return []
        return build_route_candidates(
            target_entry=entry,
            remote_port=remote_port,
            same_host=self._same_machine_hint(entry) if entry else False,
            address_candidates=list(entry.get("address_candidates") or []) + list((peer.properties or {}).get("address_candidates") or []),
            peer_host=str(peer.host or ""),
        )

    def lan_connectivity_urls(self, instance_id: str, path: str, *, sender_host: str = "") -> list[str]:
        """Use discovery's known routes without a health pre-probe or a caller-supplied port."""
        from remote.api.peer_connectivity import lan_host

        target = str(instance_id or "").strip().upper()
        routes = getattr(self, "exchange_connectivity_routes", None)
        advertised = routes(target) if routes else ()
        if advertised:
            return [
                f"{'https' if tls else 'http'}://{host}:{port}{path}"
                for host, port, tls in advertised if not sender_host or sender_host == host
            ]
        peer = self._peer_registry.get_peer(target) if self._peer_registry else None
        if peer is not None:
            candidates = self._route_candidates_for_peer(peer)
        else:
            candidates = self._route_candidates_for_entry(self._load_instances().get(target.lower()))
        eligible = {
            lan_host(candidate.host): candidate.port for candidate in candidates
            if not candidate.same_host and 0 < candidate.port < 65536
        }
        eligible.pop("", None)
        if sender_host:
            eligible = {sender_host: eligible[sender_host]} if sender_host in eligible else {}
        if not eligible:
            return []
        port = next(iter(eligible.values()))
        hosts = self._ordered_candidate_hosts(target, port, list(eligible))[:2]
        first = [self._candidate_urls(host, eligible[host], path) for host in hosts]
        return [urls[scheme] for scheme in range(2) for urls in first]

    def get_route_diagnostics(self) -> dict[str, Any]:
        instances = self._load_instances()
        return {
            "port_conflicts": validate_same_host_port_conflicts(instances),
            "local_instance": str(self._instance_info.get("instance_id") or "").upper(),
        }

    def _probe_instance_route(self, host: str, port: int, expected_instance_id: str, timeout: int = 2) -> bool:
        expected = str(expected_instance_id or "").strip().upper()
        for url in self._candidate_urls(host, port, "/health"):
            try:
                health = self._get_json(url, timeout=timeout)
            except Exception:
                continue
            if not health or not health.get("ok", True):
                continue
            instance = health.get("instance") or {}
            actual = str(instance.get("instance_id") or "").strip().upper()
            if actual and actual == expected:
                return True
            logger.debug("Bootstrap probe ignored %s for expected %s via %s", actual or "unknown", expected, url)
        return False

    def resolve_forward_urls(self, instance_id: str, path: str) -> list[str]:
        route = self._resolve_peer_route(instance_id)
        if route is None:
            return []
        if "tls" in route:
            scheme = "https" if route["tls"] else "http"
            return [f"{scheme}://{route['host']}:{route['port']}{path}"]
        return self._candidate_urls(route["host"], route["port"], path)

    def _resolve_peer_route(self, instance_id: str):
        normalized = str(instance_id or "").strip().upper()
        routes = getattr(self, "exchange_connectivity_routes", None)
        verified = routes(normalized, verified=True) if routes else ()
        if verified:
            host, port, tls = verified[0]
            return {"host": host, "port": port, "instance_id": normalized, "tls": tls}
        peer = self._peer_registry.get_peer(normalized) if self._peer_registry else None
        entry = self._load_instances().get(normalized.lower())
        if peer is not None:
            candidates = self._candidate_hosts_for_peer(peer)
            selected_host = self._select_candidate_host(
                normalized,
                int(peer.port),
                candidates or [str(peer.host or "").strip()],
            )
            if not selected_host:
                return None
            return {"host": selected_host, "port": peer.port, "instance_id": peer.instance_id}
        if not isinstance(entry, dict):
            return None
        port = entry.get("remote_port")
        if not port:
            return None
        candidates = self._candidate_hosts_for_entry(entry)
        if not candidates:
            return None
        selected_host = self._select_candidate_host(
            normalized,
            int(port),
            candidates,
        )
        if not selected_host:
            return None
        return {
            "host": selected_host,
            "port": int(port),
            "instance_id": str(entry.get("instance_id") or instance_id).upper(),
        }

    def _display_network_host(self, entry: dict, peer) -> str:
        candidates: list[str] = []
        seen: set[str] = set()

        def _add(host: str) -> None:
            host = str(host or "").strip()
            if not host or host in {"127.0.0.1", "localhost", "0.0.0.0"} or host in seen:
                return
            seen.add(host)
            candidates.append(host)

        if isinstance(entry, dict):
            for key in ("lan_ip", "tailscale_ip", "api_host"):
                _add(entry.get(key))
        for item in (peer.properties or {}).get("address_candidates") or []:
            if isinstance(item, dict):
                scope = str(item.get("scope") or "").strip().lower()
                if scope in {"lan", "overlay", "routable", "peer"}:
                    _add(item.get("host"))
        return candidates[0] if candidates else ""

    def get_peer_view(self, peer) -> dict:
        data = peer.to_dict()
        entry = self._load_instances().get(str(peer.instance_id or "").lower(), {})
        route_host = str(peer.host or "").strip()
        route_port = int(peer.port or 0)
        if not route_host and isinstance(entry, dict):
            candidates = self._candidate_hosts_for_entry(entry)
            if candidates:
                route_host = candidates[0]
        if not route_port and isinstance(entry, dict):
            try:
                route_port = int(entry.get("remote_port") or 0)
            except (TypeError, ValueError):
                route_port = 0
        same_host = route_host in {"127.0.0.1", "localhost"} and self._same_machine_hint(entry)
        data["resolved_route_host"] = route_host
        data["resolved_route_port"] = route_port
        data["display_network_host"] = self._display_network_host(entry, peer)
        data["same_host"] = same_host
        props = dict(peer.properties or {})
        hashi_state = str(props.get("hashi_state") or "unknown").strip().lower() or "unknown"
        data["hashi_status"] = hashi_state
        data["hashi_running"] = hashi_state == "active"
        data["can_start_hashi"] = bool(props.get("can_start_hashi"))
        data["route_kind"] = "same_host" if same_host else str(props.get("preferred_backend") or props.get("discovery") or "unknown")
        return data

    def _save_inflight(self) -> None:
        self._inflight_path.write_text(
            json.dumps({"messages": self._inflight}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        self._wake_control_loop()
# HASHI-Fingerprint: hfp_608bf402d1414783838e3abc04107bc9
