"""
hchat_send.py - CLI tool for agents to send Hchat messages to other agents.

Usage:
    python tools/hchat_send.py --to <agent_name> --from <sender_name> --text "<message>"
    python tools/hchat_send.py --to lily --from rain --text "Hi lily, I wanted to update you that..."

Hchat protocol rules:
  1. The local Backend API /api/chat endpoint is the primary delivery surface.
  2. instances.json + agents.json + live health are authoritative.
  3. contacts.json is only a short-lived learned cache.
  4. Hashi Remote /hchat is a restricted-network fallback, not the normal path.
  5. Mailbox is retired and must not be used for delivery.

Cross-instance routing (priority order):
  1. Local agent -> local Backend API
  2. Contacts cache -> refreshed against instances.json before use
  3. Instance discovery -> direct Backend API using instances.json + live health
  4. Remote /hchat -> only when the direct Backend API is unavailable or a forced target needs relay
"""

import argparse
import json
import os
import re
import ssl
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib import request as urllib_request
from urllib.error import HTTPError, URLError

CODE_ROOT = Path(__file__).resolve().parent.parent
ROOT = Path(os.environ.get("BRIDGE_HOME") or CODE_ROOT).resolve()
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))
if __name__ == "__main__":
    sys.modules.setdefault("tools.hchat_send", sys.modules[__name__])

from remote.delivery_results import format_delivery_result  # noqa: E402
from remote.internet_address import (  # noqa: E402
    AddressError,
    GroupAddress,
    PublicAddress,
    parse_hchat_address,
)
from remote.security.client_auth import build_client_auth_headers  # noqa: E402
from orchestrator.hchat_submit_result import (  # noqa: E402
    HChatSubmission, begin_hchat_dispatch, capture_hchat_submission, record_hchat_failure,
    record_hchat_transport_failure, record_hchat_response, record_hchat_rejection, record_hchat_group,
)
from orchestrator.hchat_delivery_status import (  # noqa: E402
    default_hchat_conversation_id,
)
from orchestrator.hchat_reply_policy import (  # noqa: E402
    NO_REPLY_INSTRUCTION,
    REPLY_POLICY_NO_REPLY,
    normalize_reply_policy,
    reply_policy_instruction,
    split_reply_policy_tag,
    wire_reply_policy,
)
from orchestrator.runtime_defaults import (  # noqa: E402
    DEFAULT_HASHI_REMOTE_PORT,
    DEFAULT_WORKBENCH_PORT,
)
from orchestrator.service_endpoints import (  # noqa: E402
    ServiceEndpointError,
    discover_local_hosts,
    load_service_endpoint,
)

CONTACTS_FILE = ROOT / "contacts.json"
INSTANCES_FILE = ROOT / "instances.json"
LIVE_ENDPOINTS_FILE = ROOT / "state" / "remote_live_endpoints.json"
SERVICE_ENDPOINTS_FILE = ROOT / "state" / "service_endpoints.json"
DEFAULT_TTL = 3600
DEFAULT_REMOTE_PORT = DEFAULT_HASHI_REMOTE_PORT
LIVE_ENDPOINT_TTL_SECONDS = int(os.getenv("HASHI_HCHAT_LIVE_ENDPOINT_TTL", "7200"))
HCHAT_HEADER_RE = re.compile(
    r"^\[hchat from (?P<agent>\w+)(?:@(?P<instance>[\w.-]+))?\]\s*(?P<body>.*)$",
    re.DOTALL,
)
HCHAT_AUTOREPLY_INSTRUCTION = (
    "HChat protocol note: answer this request directly in your normal assistant "
    "response. Do not run hchat_send.py or send a separate HChat back to the "
    "sender; the runtime will route your response automatically. Use explicit "
    "HChat only when the user asks you to contact a third party or broadcast."
)
# A reply is archived by the runtime; it is never asked to be repeated by a
# model turn.  Only an explicit act-on-reply appends an instruction.


def _configure_cli_console_encoding() -> None:
    """Keep Unicode CLI receipts printable on legacy Windows consoles."""
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"

    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleCP(65001)
            kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except Exception:
                pass


def _load_json_object_with_salvage(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except Exception:
        return None

    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        try:
            salvaged, end = decoder.raw_decode(raw.lstrip())
        except Exception:
            return None
        trailing = raw.lstrip()[end:].strip()
        if trailing:
            print(
                f"⚠️ Salvaged malformed JSON from {path.name}; ignoring trailing bytes after the first JSON object.",
                file=sys.stderr,
            )
        return salvaged if isinstance(salvaged, dict) else None
    except Exception:
        return None


def _linux_root_to_local_path(root: str) -> Path:
    if root.startswith("/home/") and os.name == "nt":
        parts = [p for p in root.strip("/").split("/") if p]
        path = Path(r"\\wsl.localhost\Ubuntu-22.04")
        for part in parts:
            path /= part
        return path
    return Path(root)


def _load_config() -> dict:
    config_path = ROOT / "agents.json"
    if config_path.exists():
        try:
            data = _load_json_object_with_salvage(config_path)
            if data is not None:
                return data
        except Exception:
            pass
    return {}


def _configured_local_instance(cfg: dict) -> dict:
    global_cfg = cfg.get("global", {}) if isinstance(cfg, dict) else {}
    instance_id = str(global_cfg.get("instance_id") or "HASHI").strip() or "HASHI"
    return {
        instance_id.lower(): {
            "instance_id": instance_id.upper(),
            "display_name": global_cfg.get("display_name") or instance_id,
            "platform": global_cfg.get("platform"),
            "root": str(global_cfg.get("project_root") or ROOT),
            "workbench_port": int(
                global_cfg.get("workbench_port") or DEFAULT_WORKBENCH_PORT
            ),
            "api_host": global_cfg.get("api_host") or "127.0.0.1",
            "remote_port": int(global_cfg.get("remote_port") or DEFAULT_REMOTE_PORT),
            "active": True,
            "_source": "agents.json",
        }
    }


def _load_instances() -> dict:
    cfg = _load_config()
    local_instance = _configured_local_instance(cfg)
    if INSTANCES_FILE.exists():
        data = _load_json_object_with_salvage(INSTANCES_FILE)
        if data is not None:
            instances = data.get("instances", {})
            merged = dict(instances) if isinstance(instances, dict) else {}
            for key, local_info in local_instance.items():
                cached = merged.get(key)
                merged[key] = {
                    **(cached if isinstance(cached, dict) else {}),
                    **local_info,
                }
            return _merge_live_endpoints(merged)
    return _merge_live_endpoints(local_instance)


def _load_live_endpoints() -> dict:
    if not LIVE_ENDPOINTS_FILE.exists():
        return {}
    data = _load_json_object_with_salvage(LIVE_ENDPOINTS_FILE)
    if not isinstance(data, dict):
        return {}
    endpoints = data.get("endpoints", {})
    return endpoints if isinstance(endpoints, dict) else {}


def _merge_live_endpoints(instances: dict) -> dict:
    """Overlay recently discovered live routes over possibly stale instances.json."""
    merged = dict(instances or {})
    now = time.time()
    for key, endpoint in _load_live_endpoints().items():
        if not isinstance(endpoint, dict):
            continue
        try:
            updated_at = float(endpoint.get("updated_at") or 0)
        except Exception:
            updated_at = 0
        if updated_at > 0 and LIVE_ENDPOINT_TTL_SECONDS > 0 and now - updated_at > LIVE_ENDPOINT_TTL_SECONDS:
            continue
        instance_id = _normalize_instance_id(endpoint.get("instance_id") or key)
        if not instance_id:
            continue
        host = str(endpoint.get("host") or "").strip()
        try:
            remote_port = int(endpoint.get("remote_port") or endpoint.get("port") or 0)
        except Exception:
            remote_port = 0
        if not host or remote_port <= 0:
            continue
        instance_key = instance_id.lower()
        current = dict(merged.get(instance_key) or {})
        current.update(
            {
                "instance_id": instance_id,
                "display_name": endpoint.get("display_name") or current.get("display_name") or instance_id,
                "platform": endpoint.get("platform") or current.get("platform"),
                "api_host": host,
                "lan_ip": host,
                "remote_port": remote_port,
                "workbench_port": endpoint.get("workbench_port") or current.get("workbench_port"),
                "active": True,
                "_discovery": endpoint.get("discovery") or current.get("_discovery") or "live_endpoint",
                "protocol_version": endpoint.get("protocol_version") or current.get("protocol_version"),
                "capabilities": endpoint.get("capabilities") or current.get("capabilities") or [],
                "host_identity": endpoint.get("host_identity") or current.get("host_identity"),
                "environment_kind": endpoint.get("environment_kind") or current.get("environment_kind"),
                "_live_endpoint_updated_at": endpoint.get("updated_at"),
            }
        )
        merged[instance_key] = current
    return merged


def _get_workbench_port(cfg: dict) -> int:
    endpoint = _published_local_workbench(cfg)
    if endpoint is not None:
        return endpoint.port
    return cfg.get("global", {}).get("workbench_port", DEFAULT_WORKBENCH_PORT)


def _get_instance_id(cfg: dict) -> str:
    return str(cfg.get("global", {}).get("instance_id") or "HASHI").strip() or "HASHI"


def _published_local_workbench(cfg: dict):
    try:
        return load_service_endpoint(
            SERVICE_ENDPOINTS_FILE,
            "workbench",
            expected_instance=_get_instance_id(cfg),
        )
    except ServiceEndpointError:
        return None


def _hchat_channel_egress_allowed(
    cfg: dict,
    *,
    from_agent: str,
    to_agent: str,
    target_instance: str | None,
    source_instance: str,
) -> bool:
    global_cfg = cfg.get("global", {}) if isinstance(cfg, dict) else {}
    # An act-on-reply turn may act, but it must never answer the peer it is
    # reading.  The fence is checked here, at the point where a message would
    # actually leave, so an Agent that calls this tool directly is covered too.
    from orchestrator.hchat_egress_fence import fence_blocking

    fenced = fence_blocking(
        global_cfg.get("bridge_home") or ROOT,
        agent=from_agent,
        to_agent=to_agent,
        target_instance=str(target_instance or ""),
    )
    if fenced is not None:
        print(
            "❌ HChat egress denied: this turn is acting on a reply from "
            f"{fenced.get('peer_agent')} and must not send back to it.",
            file=sys.stderr,
        )
        return record_hchat_failure(reason="act_on_reply_fence", phase="validate")
    profile = str(global_cfg.get("deployment_profile") or "personal").strip().lower()
    if profile == "personal":
        return True
    try:
        from orchestrator.enterprise.audit_schema import AuditEventWriter
        from orchestrator.enterprise.channel_gate import EnterpriseChannelGate
    except Exception as exc:
        print(f"❌ HChat enterprise channel gate unavailable: {exc}", file=sys.stderr)
        return record_hchat_failure(exc, phase="validate")

    bridge_home = Path(str(global_cfg.get("bridge_home") or ROOT))
    gate = EnterpriseChannelGate.from_global_config(
        SimpleNamespace(
            deployment_profile=profile,
            organization_id=global_cfg.get("organization_id"),
            bridge_home=bridge_home,
        ),
        audit_writer=AuditEventWriter(
            enabled=True,
            jsonl_path=bridge_home / "state" / "enterprise_audit.jsonl",
        ),
    )
    result = gate.check_egress(
        "hchat",
        actor_id=from_agent,
        agent_id=from_agent,
        audit_context={
            "from_agent": from_agent,
            "to_agent": to_agent,
            "target_instance": target_instance,
            "source_instance": source_instance,
            "send_hchat": True,
        },
    )
    if result.allowed:
        return True
    print(f"❌ HChat egress denied by enterprise channel policy: {result.reason}", file=sys.stderr)
    return record_hchat_failure(reason="channel_blocked", phase="validate")


def _is_local_agent(cfg: dict, agent_name: str) -> bool:
    for agent in cfg.get("agents", []):
        if (
            agent.get("name", "").lower() == agent_name.lower()
            and agent.get("is_active", True) is not False
        ):
            return True
    return False


def _moved_agent_destination(agent_name: str) -> dict[str, str] | None:
    try:
        from orchestrator.agent_move.service import moved_agent_destination

        return moved_agent_destination(ROOT, agent_name)
    except Exception:
        return None


def _print_moved_agent_hint(agent_name: str) -> bool:
    moved = _moved_agent_destination(agent_name)
    if not moved:
        return False
    print(
        f"❌ {agent_name} moved to {moved['address']}; refresh the Agent directory "
        "and resend to the new address.",
        file=sys.stderr,
    )
    return True


def _load_contacts() -> dict:
    if CONTACTS_FILE.exists():
        try:
            return json.loads(CONTACTS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_contacts(contacts: dict) -> None:
    CONTACTS_FILE.write_text(json.dumps(contacts, indent=2, ensure_ascii=False), encoding="utf-8")


def update_contact(
    agent_name: str,
    instance_id: str,
    host: str,
    port: int,
    wb_port: int | None = None,
    ttl: int = DEFAULT_TTL,
) -> None:
    contacts = _load_contacts()
    now = time.time()
    contacts[agent_name.lower()] = {
        "instance_id": instance_id,
        "host": host,
        "port": port,
        "wb_port": wb_port or port,
        "updated": now,
        "expires": now + ttl,
    }
    _save_contacts(contacts)


def _normalized_cached_route(agent_name: str, cached: dict) -> dict:
    instance_id = str(cached.get("instance_id", "")).lower()
    authoritative = _load_instances().get(instance_id)
    if not authoritative:
        return cached

    updated = dict(cached)
    authoritative_host = (
        authoritative.get("lan_ip")
        or authoritative.get("tailscale_ip")
        or authoritative.get("internet_host")
        or authoritative.get("api_host")
        or cached.get("host")
    )
    authoritative_wb = authoritative.get("workbench_port", cached.get("wb_port"))
    authoritative_remote = authoritative.get("remote_port", cached.get("port", DEFAULT_REMOTE_PORT))

    changed = False
    if authoritative_host and authoritative_host != updated.get("host"):
        updated["host"] = authoritative_host
        changed = True
    if authoritative_wb and authoritative_wb != updated.get("wb_port"):
        updated["wb_port"] = authoritative_wb
        changed = True
    if authoritative_remote and authoritative_remote != updated.get("port"):
        updated["port"] = authoritative_remote
        changed = True

    if changed:
        contacts = _load_contacts()
        contacts[agent_name.lower()] = updated
        _save_contacts(contacts)
    return updated


def _get_cached_route(agent_name: str) -> dict | None:
    contacts = _load_contacts()
    cached = contacts.get(agent_name.lower())
    if not cached:
        return None
    if cached.get("expires", 0) < time.time():
        return None
    return _normalized_cached_route(agent_name, cached)


def _normalize_instance_id(value: str | None) -> str | None:
    if not value:
        return None
    return value.strip().upper()


def _split_target_address(target: str) -> tuple[str, str | None]:
    parsed = parse_hchat_address(target)
    if isinstance(parsed, GroupAddress):
        return parsed.canonical, None
    if isinstance(parsed, PublicAddress):
        return parsed.agent, parsed.instance_address
    return parsed.agent, _normalize_instance_id(parsed.instance_id)


def parse_return_address(hchat_header: str) -> dict | None:
    m = HCHAT_HEADER_RE.match(hchat_header.strip())
    if m:
        return {
            "agent": m.group("agent").lower(),
            "instance_id": _normalize_instance_id(m.group("instance")),
        }
    m = re.match(r"\[hchat from (\w+)\]", hchat_header)
    if m:
        return {"agent": m.group(1).lower(), "instance_id": None}
    return None


def parse_hchat_message(text: str, default_instance: str | None = None) -> dict | None:
    m = HCHAT_HEADER_RE.match((text or "").strip())
    if not m:
        return None
    return {
        "agent": m.group("agent").lower(),
        "instance_id": _normalize_instance_id(m.group("instance")) or _normalize_instance_id(default_instance),
        "body": m.group("body"),
    }


def _is_hchat_reply_body(text: str) -> bool:
    return (text or "").lstrip().lower().startswith("[hchat reply from ")


def _with_terminal_reply_instruction(text: str, *, reply_policy: Any = None) -> str:
    instruction = reply_policy_instruction(reply_policy)
    if not instruction or instruction in text:
        return text
    return f"{text}\n\n{instruction}"


def format_hchat_terminal_reply(
    from_agent: str,
    text: str,
    *,
    reply_policy: Any = None,
) -> str:
    reply = f"[hchat reply from {from_agent}] {text}"
    return _with_terminal_reply_instruction(reply, reply_policy=reply_policy)


def format_hchat_message(
    from_agent: str,
    source_instance: str,
    text: str,
    *,
    include_autoreply_instruction: bool = True,
    reply_policy: Any = None,
) -> str:
    policy = normalize_reply_policy(reply_policy)
    body = text
    if include_autoreply_instruction:
        if _is_hchat_reply_body(text):
            body = _with_terminal_reply_instruction(text, reply_policy=policy)
        elif policy == REPLY_POLICY_NO_REPLY:
            body = f"{NO_REPLY_INSTRUCTION}\n\n{text}"
        else:
            body = f"{HCHAT_AUTOREPLY_INSTRUCTION}\n\n{text}"
    return f"[hchat from {from_agent}@{source_instance}] {body}"


def _print_hchat_queue_receipt(
    label: str,
    from_agent: str,
    target: str,
    text: str,
) -> None:
    print(f"🟡 Hchat queued ({label}): {from_agent} → {target}")
    print(f"   Message:\n{text}")


def _print_hchat_result_receipt(
    result: dict,
    *,
    label: str,
    from_agent: str,
    target: str,
    text: str,
) -> bool:
    """Project confirmation-aware receiver state and report delivery success."""
    record_hchat_response(result)
    state = str(result.get("state") or "").strip().lower()
    if state in {"awaiting_confirmation", "confirming", "pending_confirmation"}:
        print(f"🟠 Hchat waiting for confirmation ({label}): {from_agent} → {target}")
        print(f"   Message:\n{text}")
        return True
    if state == "confirmed":
        print(f"✅ Hchat confirmed for execution ({label}): {from_agent} → {target}")
        print(f"   Message:\n{text}")
        return True
    terminal_titles = {
        "discarded": "Hchat discarded without execution",
        "expired": "Hchat confirmation expired",
        "confirmation_expired": "Hchat confirmation expired",
        "superseded": "Hchat superseded without execution",
        "confirmation_superseded": "Hchat superseded without execution",
    }
    if state in terminal_titles:
        print(
            f"⚪ {terminal_titles[state]} ({label}): {from_agent} → {target}",
            file=sys.stderr,
        )
        print(f"   Message:\n{text}", file=sys.stderr)
        # This route authoritatively handled the logical message.  Returning
        # success prevents transport failover from resubmitting a discarded or
        # expired message through another connector.
        return True
    _print_hchat_queue_receipt(label, from_agent, target, text)
    return True


def _load_remote_agents(instance_id: str, instance_info: dict) -> list[str]:
    platform = instance_info.get("platform", "")
    if platform == "windows":
        wsl_root = instance_info.get("wsl_root")
        if not wsl_root:
            return []
        agents_path = Path(wsl_root) / "agents.json"
    else:
        root = instance_info.get("root")
        if not root:
            return []
        agents_path = _linux_root_to_local_path(root) / "agents.json"

    if not agents_path.exists():
        return []

    try:
        data = json.loads(agents_path.read_text(encoding="utf-8-sig"))
        return [
            a["name"].lower()
            for a in data.get("agents", [])
            if a.get("is_active", True)
        ]
    except Exception:
        return []


_UNTRUSTWORTHY_DIRECTORY_STATES = frozenset({"config_unreadable", "config_missing", "core_offline"})


def _note_remote_directory_problem(
    diagnostics: list[dict] | None,
    *,
    instance_id: str,
    host: str,
    problem: str,
    detail: str = "",
    directory_state: str = "",
    error_code: str = "",
    status_code: int | None = None,
) -> None:
    """Remember why a peer could not answer with its agent directory."""
    if diagnostics is None:
        return
    diagnostics.append(
        {
            "instance_id": str(instance_id or "").strip().upper(),
            "host": host,
            "problem": problem,
            "detail": detail,
            "directory_state": directory_state,
            "error_code": error_code,
            "status_code": status_code,
        }
    )


def _report_remote_directory_faults(
    to_agent: str, diagnostics: list[dict] | None
) -> bool:
    """Explain a remote directory fault instead of claiming the agent is missing."""
    faults = [
        item
        for item in (diagnostics or [])
        if item.get("problem") in {"directory_unavailable", "directory_degraded"}
    ]
    if not faults:
        return False
    for item in faults:
        facts = [f"directory_state={item.get('directory_state') or 'unknown'}"]
        if item.get("error_code"):
            facts.append(f"error_code={item['error_code']}")
        if item.get("status_code"):
            facts.append(f"HTTP {item['status_code']}")
        print(
            f"❌ Cannot locate {to_agent}: instance {item.get('instance_id') or '?'} "
            f"could not read its agent directory ({', '.join(facts)}).",
            file=sys.stderr,
        )
    print(
        "❌ Remote agent directory unavailable - this is not 'agent not found'. "
        "Fix that instance's agents.json readability (permissions), then retry.",
        file=sys.stderr,
    )
    return True


def _read_http_error_body(exc: HTTPError) -> dict:
    try:
        raw = exc.read()
    except Exception:
        return {}
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _load_remote_agents_live(
    instance_info: dict,
    *,
    instance_id: str = "",
    diagnostics: list[dict] | None = None,
) -> list[str]:
    remote_port = instance_info.get("remote_port")
    if not remote_port:
        return []
    host = _preferred_host(instance_info, for_remote=True)
    shared_token = _shared_token_for_protocol()
    if shared_token:
        url = f"http://{host}:{int(remote_port)}/protocol/directory"
        cfg = _load_config()
        source_instance = _normalize_instance_id(_get_instance_id(cfg))
        peer_instance = instance_id or str(instance_info.get("instance_id") or "")
        try:
            req = urllib_request.Request(
                url,
                headers=build_client_auth_headers(
                    url=url,
                    method="GET",
                    data=b"",
                    token=None,
                    shared_token=shared_token,
                    from_instance=source_instance,
                    normalize_instance=_normalize_instance_id,
                ),
                method="GET",
            )
            with urllib_request.urlopen(req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            directory = body.get("agent_directory")
            directory = directory if isinstance(directory, dict) else {}
            directory_state = str(directory.get("directory_state") or "")
            if directory_state in _UNTRUSTWORTHY_DIRECTORY_STATES or directory.get("error_code"):
                _note_remote_directory_problem(
                    diagnostics,
                    instance_id=peer_instance,
                    host=host,
                    problem="directory_degraded",
                    detail=f"/protocol/directory reported {directory_state}",
                    directory_state=directory_state,
                    error_code=str(directory.get("error_code") or ""),
                )
            return [
                str(agent.get("agent_name") or agent.get("name") or agent.get("id") or "").strip().lower()
                for agent in body.get("agents", [])
                if agent.get("is_active", True) and str(agent.get("agent_name") or agent.get("name") or agent.get("id") or "").strip()
            ]
        except HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            payload = _read_http_error_body(exc)
            error_code = str(
                payload.get("error_code") or payload.get("error") or ""
            )
            if status == 503 and error_code == "directory_unavailable":
                # The peer answered, but it cannot read its own directory.
                # Falling back to /protocol/agents would return the same empty
                # truth, so stop here and report the real cause upwards.
                _note_remote_directory_problem(
                    diagnostics,
                    instance_id=peer_instance,
                    host=host,
                    problem="directory_unavailable",
                    detail="remote agent directory is not readable",
                    directory_state=str(payload.get("directory_state") or ""),
                    error_code=str(payload.get("directory_error_code") or ""),
                    status_code=status,
                )
                return []
            if status != 404:
                _note_remote_directory_problem(
                    diagnostics,
                    instance_id=peer_instance,
                    host=host,
                    problem="directory_request_failed",
                    detail=f"HTTP {status}",
                    status_code=status,
                )
        except Exception as exc:
            _note_remote_directory_problem(
                diagnostics,
                instance_id=instance_id or str(instance_info.get("instance_id") or ""),
                host=host,
                problem="directory_request_failed",
                detail=type(exc).__name__,
            )
    url = f"http://{host}:{int(remote_port)}/protocol/agents"
    try:
        headers = {}
        if shared_token:
            cfg = _load_config()
            source_instance = _normalize_instance_id(_get_instance_id(cfg))
            headers = build_client_auth_headers(
                url=url,
                method="GET",
                data=b"",
                token=None,
                shared_token=shared_token,
                from_instance=source_instance,
                normalize_instance=_normalize_instance_id,
            )
        req = urllib_request.Request(url, headers=headers, method="GET")
        with urllib_request.urlopen(req, timeout=3) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []
    return [
        str(agent.get("agent_name") or "").strip().lower()
        for agent in body.get("agents", [])
        if agent.get("is_active", True) and str(agent.get("agent_name") or "").strip()
    ]


def _load_remote_agents_workbench(
    instance_id: str,
    instance_info: dict,
) -> list[str]:
    wb_port = instance_info.get("workbench_port")
    if not wb_port:
        return []
    host = _preferred_host(instance_info)
    if not _probe_workbench_health(host, int(wb_port), instance_id):
        return []
    for path in ("/api/agents", "/api/health"):
        url = f"http://{host}:{int(wb_port)}{path}"
        try:
            req = urllib_request.Request(url, method="GET")
            with urllib_request.urlopen(req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except Exception:
            continue
        if path == "/api/agents":
            return [
                str(agent.get("name") or agent.get("id") or "").strip().lower()
                for agent in body.get("agents") or []
                if str(agent.get("name") or agent.get("id") or "").strip()
                and agent.get("online", agent.get("is_active", True)) is not False
            ]
        return [
            str(agent).strip().lower()
            for agent in body.get("agents") or []
            if str(agent).strip()
        ]
    return []


def _remote_agent_names(
    instance_id: str,
    instance_info: dict,
    *,
    diagnostics: list[dict] | None = None,
) -> list[str]:
    return (
        _load_remote_agents_live(
            instance_info, instance_id=instance_id, diagnostics=diagnostics
        )
        or _load_remote_agents_workbench(instance_id, instance_info)
        or _load_remote_agents(instance_id, instance_info)
    )


def _is_loopback_host(value: str | None) -> bool:
    host = str(value or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _ordered_candidate_hosts(*values: str | None) -> list[str]:
    preferred: list[str] = []
    fallbacks: list[str] = []
    for value in values:
        host = str(value or "").strip()
        if not host:
            continue
        bucket = fallbacks if _is_loopback_host(host) else preferred
        if host not in bucket and host not in preferred and host not in fallbacks:
            bucket.append(host)
    return preferred + fallbacks


def _instance_host_candidates(instance_info: dict, *, for_remote: bool = False) -> list[str]:
    if for_remote:
        return _ordered_candidate_hosts(
            instance_info.get("host"),
            instance_info.get("lan_ip"),
            instance_info.get("tailscale_ip"),
            instance_info.get("internet_host"),
            instance_info.get("api_host"),
            instance_info.get("same_host_loopback"),
        )
    return _ordered_candidate_hosts(
        instance_info.get("host"),
        instance_info.get("api_host"),
        instance_info.get("lan_ip"),
        instance_info.get("tailscale_ip"),
        instance_info.get("internet_host"),
        instance_info.get("same_host_loopback"),
    )


def _preferred_host(instance_info: dict, *, for_remote: bool = False) -> str:
    for value in _instance_host_candidates(instance_info, for_remote=for_remote):
        if value:
            return value
    return "127.0.0.1"


def _probe_http(url: str, timeout: int = 3) -> bool:
    try:
        req = urllib_request.Request(url, method="GET")
        kwargs = {"timeout": timeout}
        if url.startswith("https://"):
            kwargs["context"] = ssl._create_unverified_context()
        urllib_request.urlopen(req, **kwargs)
        return True
    except HTTPError:
        return True
    except URLError:
        return False
    except Exception:
        return False


def _read_http_json(url: str, timeout: int = 3) -> dict | None:
    try:
        req = urllib_request.Request(url, method="GET")
        kwargs = {"timeout": timeout}
        if url.startswith("https://"):
            kwargs["context"] = ssl._create_unverified_context()
        with urllib_request.urlopen(req, **kwargs) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def _probe_workbench_health(
    host: str,
    port: int,
    expected_instance: str,
) -> bool:
    health = _read_http_json(f"http://{host}:{port}/api/health")
    if not health or health.get("ok") is not True:
        return False
    expected = _normalize_instance_id(expected_instance)
    actual = _normalize_instance_id(health.get("instance_id"))
    endpoint = health.get("workbench_endpoint") or {}
    endpoint_owner = _normalize_instance_id(
        endpoint.get("instance_id") if isinstance(endpoint, dict) else None
    )
    return bool(expected and actual == expected and endpoint_owner in {None, expected})


def _workbench_supports_message_freshness(host: str, port: int) -> bool:
    health = _read_http_json(f"http://{host}:{port}/api/health")
    capabilities = {
        str(value) for value in (health or {}).get("capabilities") or ()
    }
    return bool(
        isinstance(health, dict)
        and {
            "message_freshness_v1",
            "hchat_delivery_status_v1",
        }
        <= capabilities
    )


def _probe_workbench(host: str, port: int, expected_instance: str) -> bool:
    return _probe_workbench_health(host, port, expected_instance)


def _probe_remote_http(host: str, port: int, expected_instance: str) -> bool:
    health = _read_http_json(f"http://{host}:{port}/health")
    instance = health.get("instance") if isinstance(health, dict) else None
    actual = _normalize_instance_id(
        instance.get("instance_id") if isinstance(instance, dict) else None
    )
    return bool(
        health
        and health.get("ok") is True
        and actual == _normalize_instance_id(expected_instance)
    )


def _first_reachable_workbench(
    hosts: list[str],
    port: int,
    expected_instance: str,
) -> str | None:
    for host in hosts:
        if _probe_workbench_health(host, port, expected_instance):
            return host
    return None


def _unique_hosts(*values: str | None) -> list[str]:
    hosts = []
    for value in values:
        host = str(value or "").strip()
        if not host or host in hosts:
            continue
        hosts.append(host)
    return hosts


def _local_workbench_hosts(cfg: dict) -> list[str]:
    configured = str(cfg.get("global", {}).get("api_host") or "").strip()
    endpoint = _published_local_workbench(cfg)
    return _unique_hosts(
        endpoint.host if endpoint is not None else None,
        configured,
        *discover_local_hosts(),
    )


def _send_via_local_workbench(
    cfg: dict,
    port: int,
    to_agent: str,
    from_agent: str,
    text: str,
    source_instance: str,
    reply_route: dict | None = None,
    private_credential_ids: list[str] | tuple[str, ...] | None = None,
    authorization_resources: list[str] | tuple[str, ...] | None = None,
    message_id: str | None = None,
    originated_at: str | None = None,
    idempotency_key: str | None = None,
    conversation_id: str | None = None,
    message_type: str = "agent_message",
    in_reply_to: str | None = None,
    reply_policy: str | None = None,
) -> bool:
    expected_instance = _get_instance_id(cfg)
    for host in _local_workbench_hosts(cfg):
        if not _probe_workbench_health(host, port, expected_instance):
            continue
        if _send_via_workbench(
            host,
            port,
            to_agent,
            from_agent,
            text,
            source_instance,
            reply_route,
            expected_instance=expected_instance,
            private_credential_ids=private_credential_ids,
            authorization_resources=authorization_resources,
            message_id=message_id,
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            conversation_id=conversation_id,
            message_type=message_type,
            in_reply_to=in_reply_to,
            reply_policy=reply_policy,
        ):
            return True
    return record_hchat_failure(reason="route_unavailable", phase="scope", preserve=True)


def _workbench_hosts_for_route(route: dict) -> list[str]:
    return _ordered_candidate_hosts(
        route.get("host"),
        route.get("api_host"),
        route.get("lan_ip"),
        route.get("tailscale_ip"),
        route.get("internet_host"),
        route.get("same_host_loopback"),
    )


def _remote_urls(host: str, port: int) -> list[str]:
    return [
        f"https://{host}:{port}/hchat",
        f"http://{host}:{port}/hchat",
    ]


def _probe_remote(
    host: str,
    port: int,
    expected_instance: str,
) -> str | None:
    for scheme in ("https", "http"):
        url = f"{scheme}://{host}:{port}/health"
        health = _read_http_json(url)
        instance = health.get("instance") if isinstance(health, dict) else None
        actual = _normalize_instance_id(
            instance.get("instance_id") if isinstance(instance, dict) else None
        )
        if (
            health
            and health.get("ok") is True
            and actual == _normalize_instance_id(expected_instance)
        ):
            return scheme
    return None


def _find_remote_instance(
    target_agent: str,
    local_instance_id: str,
    target_instance: str | None = None,
    *,
    diagnostics: list[dict] | None = None,
) -> dict | None:
    instances = _load_instances()
    candidates = []

    for inst_id, inst_info in instances.items():
        if inst_id.upper() == local_instance_id.upper():
            continue
        if not inst_info.get("active", False):
            continue
        if target_instance and inst_id.upper() != target_instance.upper():
            continue

        wb_port = inst_info.get("workbench_port")
        if not wb_port:
            continue

        if diagnostics is None:
            agents = _remote_agent_names(inst_id, inst_info)
        else:
            agents = _remote_agent_names(inst_id, inst_info, diagnostics=diagnostics)
        matches = target_agent.lower() in agents

        if not matches:
            continue

        candidates.append(
            {
                "instance_id": inst_info.get("instance_id", inst_id).upper(),
                "host": _preferred_host(inst_info),
                "same_host_loopback": inst_info.get("same_host_loopback"),
                "api_host": inst_info.get("api_host"),
                "lan_ip": inst_info.get("lan_ip"),
                "tailscale_ip": inst_info.get("tailscale_ip"),
                "internet_host": inst_info.get("internet_host"),
                "wb_port": wb_port,
                "remote_host": _preferred_host(inst_info, for_remote=True),
                "remote_port": inst_info.get("remote_port", DEFAULT_REMOTE_PORT),
            }
        )

    if not candidates:
        return None

    for candidate in candidates:
        if _probe_workbench(
            candidate["host"],
            candidate["wb_port"],
            candidate["instance_id"],
        ):
            return candidate

    return candidates[0]


def _build_reply_route(cfg: dict) -> dict:
    instance_id = _get_instance_id(cfg)
    instances = _load_instances()
    our_inst = instances.get(instance_id.lower(), {})
    host = _preferred_host(our_inst, for_remote=True)
    if host == "127.0.0.1":
        host = cfg.get("global", {}).get("api_host", "127.0.0.1")
    return {
        "instance_id": instance_id,
        "host": host,
        "port": our_inst.get("remote_port", cfg.get("global", {}).get("remote_port", DEFAULT_REMOTE_PORT)),
        "wb_port": _get_workbench_port(cfg),
        "ttl": DEFAULT_TTL,
    }


def _register_hchat_outbound_correlation(
    cfg: dict,
    *,
    message_id: str,
    conversation_id: str,
    source_instance: str,
    from_agent: str,
    target_instance: str,
    to_agent: str,
    reply_policy: str | None = None,
) -> bool:
    """Durably bind one logical HChat before any fallback transport sends it.

    The record also keeps the reply policy this sender chose.  A reply answers a
    message *we* sent, so the receiver of that reply reads the policy from here
    instead of trusting a field on the answer itself.
    """

    payload = {
        "message_id": message_id,
        "conversation_id": conversation_id,
        "from_instance": source_instance,
        "from_agent": from_agent,
        "to_instance": target_instance,
        "to_agent": to_agent,
    }
    if reply_policy:
        payload["reply_policy"] = reply_policy
    try:
        from remote.protocol_outbound import get_outbound_correlation
        from tools.protocol_send import (
            _local_sidecar_base_url,
            _record_outbound_correlation,
        )

        _record_outbound_correlation(
            payload,
            state="sending",
            sidecar_base_url=_local_sidecar_base_url(
                source_instance,
                cfg,
                _load_instances(),
            ),
        )
        registered = get_outbound_correlation(
            message_id,
            local_instance=source_instance,
        )
        expected = {
            "conversation_id": conversation_id,
            "from_instance": source_instance,
            "from_agent": from_agent,
            "to_instance": target_instance,
            "to_agent": to_agent,
        }
        if not isinstance(registered, dict) or any(
            str(registered.get(key) or "").strip().casefold()
            != str(value or "").strip().casefold()
            for key, value in expected.items()
        ):
            raise ValueError("outbound correlation verification failed")
        return True
    except Exception as exc:
        print(
            "❌ HChat delivery-status correlation could not be registered: "
            f"{exc}",
            file=sys.stderr,
        )
        return record_hchat_failure(exc, reason="correlation_failed" if isinstance(exc, ValueError) else None, phase="persist")


def _configured_exchange_instance(cfg: dict, instances: dict) -> str | None:
    global_cfg = cfg.get("global", {}) if isinstance(cfg, dict) else {}
    explicit = _normalize_instance_id(global_cfg.get("hchat_exchange_instance"))
    if explicit:
        return explicit
    for inst_id, inst_info in instances.items():
        if isinstance(inst_info, dict) and inst_info.get("hchat_exchange") is True:
            return _normalize_instance_id(inst_info.get("instance_id") or inst_id)
    return None


def _find_exchange_instance(
    local_instance_id: str,
    exchange_instance_id: str | None = None,
) -> dict | None:
    instances = _load_instances()
    exchange_instance_id = (
        _normalize_instance_id(exchange_instance_id)
        or _configured_exchange_instance(_load_config(), instances)
    )
    if not exchange_instance_id or exchange_instance_id == _normalize_instance_id(local_instance_id):
        return None
    for inst_id, inst_info in instances.items():
        if _normalize_instance_id(inst_info.get("instance_id", inst_id)) != exchange_instance_id:
            continue
        if not inst_info.get("active", False):
            continue
        exchange_host = _ordered_candidate_hosts(
            inst_info.get("exchange_host"),
            inst_info.get("host"),
            inst_info.get("lan_ip"),
            inst_info.get("tailscale_ip"),
            inst_info.get("internet_host"),
            inst_info.get("api_host"),
            inst_info.get("same_host_loopback"),
        )
        return {
            "instance_id": exchange_instance_id,
            "host": exchange_host[0] if exchange_host else _preferred_host(inst_info, for_remote=True),
            "workbench_port": inst_info.get("workbench_port"),
            "remote_port": inst_info.get("remote_port", DEFAULT_REMOTE_PORT),
        }
    return None


def _shared_token_for_protocol() -> str | None:
    try:
        from remote.security.shared_token import load_shared_token

        return load_shared_token(ROOT)
    except Exception:
        return None


def _local_exchange_sidecar_url(cfg: dict) -> str | None:
    instance_id = _normalize_instance_id(_get_instance_id(cfg))
    instances = _load_instances()
    entry = instances.get(str(instance_id or "").lower())
    remote_port = (
        entry.get("remote_port")
        if isinstance(entry, dict)
        else None
    )
    if remote_port is None:
        remote_port = (cfg.get("global") or {}).get(
            "remote_port",
            DEFAULT_REMOTE_PORT,
        )
    try:
        port = int(remote_port)
    except (TypeError, ValueError):
        return None
    if port <= 0:
        return None
    scheme = _probe_remote(
        "127.0.0.1",
        port,
        str(instance_id or ""),
    )
    if scheme is None:
        return None
    return f"{scheme}://127.0.0.1:{port}"


def _local_exchange_request(
    cfg: dict,
    *,
    path: str,
    payload: dict | None = None,
    timeout: int = 12,
) -> tuple[int, dict]:
    shared_token = _shared_token_for_protocol()
    base_url = _local_exchange_sidecar_url(cfg)
    if not shared_token or not base_url:
        if payload is not None:
            record_hchat_failure(reason="authentication_rejected" if not shared_token else "route_unavailable", phase="configuration")
        return 503, {
            "ok": False,
            "code": "LOCAL_EXCHANGE_AUTH_UNAVAILABLE",
        }
    method = "POST" if payload is not None else "GET"
    data = (
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if payload is not None
        else b""
    )
    url = f"{base_url}{path}"
    phase = "prepare"
    try:
        headers = build_client_auth_headers(
            url=url,
            method=method,
            data=data,
            token=None,
            shared_token=shared_token,
            from_instance=_get_instance_id(cfg),
            normalize_instance=_normalize_instance_id,
        )
        request = urllib_request.Request(
            url,
            data=data if payload is not None else None,
            headers=headers,
            method=method,
        )
        request_options = {"timeout": timeout}
        if url.startswith("https://"):
            # This is the authenticated loopback hop to HASHI's own Remote
            # sidecar, whose optional certificate may be locally generated.
            request_options["context"] = ssl._create_unverified_context()
        phase = "request"
        if payload is not None:
            begin_hchat_dispatch()
        with urllib_request.urlopen(request, **request_options) as response:
            phase = "read"
            result = json.loads(response.read().decode("utf-8"))
            return int(getattr(response, "status", 200)), (
                result if isinstance(result, dict) else {}
            )
    except HTTPError as exc:
        try:
            result = json.loads(exc.read().decode("utf-8"))
        except Exception:
            result = {"ok": False, "code": f"HTTP_{exc.code}"}
        return int(exc.code), result if isinstance(result, dict) else {}
    except Exception as exc:
        if payload is not None:
            if phase == "prepare":
                record_hchat_failure(exc, phase=phase)
            elif isinstance(exc, (ValueError, UnicodeError)):
                record_hchat_failure(reason="response_invalid", phase=phase, accepted=None)
            else:
                record_hchat_transport_failure(exc, phase=phase)
        return 503, {"ok": False, "code": "LOCAL_EXCHANGE_UNAVAILABLE"}


def _send_via_exchange_transport(
    cfg: dict,
    *,
    destination: PublicAddress,
    from_agent: str,
    source_instance: str,
    text: str,
    message_id: str | None,
    conversation_id: str | None,
    message_type: str,
    in_reply_to: str | None,
    originated_at: str | None = None,
    idempotency_key: str | None = None,
    reply_policy: str | None = None,
) -> bool:
    if wire_reply_policy(reply_policy):
        # Exchange v1 delivery frames are validated by the Exchange authority,
        # which is not part of this repository, and they have no field for the
        # reply policy.  Accepting the message here would silently downgrade an
        # explicit mode into "receipt", so refuse instead.
        print(
            "❌ The independent Exchange route cannot carry a reply policy; "
            "only the default receipt mode is supported there.",
            file=sys.stderr,
        )
        return record_hchat_failure(reason="capability_missing", phase="validate")
    payload = {
        "from_instance": source_instance,
        "from_agent": from_agent.lower(),
        "to_address": destination.canonical,
        "text": text,
        "message_id": message_id,
        "originated_at": originated_at,
        "idempotency_key": idempotency_key,
        "conversation_id": conversation_id,
        "message_type": message_type,
        "in_reply_to": in_reply_to,
        "expires_in_seconds": 600,
        "authorization_resources": [],
        "private_authorization_proofs": [],
    }
    status, result = _local_exchange_request(
        cfg,
        path="/exchange/message",
        payload=payload,
    )
    state = str(result.get("state") or "")
    if status < 300 and result.get("ok") and state in {"accepted", "delivered"}:
        record_hchat_response(result)
        _print_hchat_queue_receipt(
            "independent Exchange",
            from_agent,
            destination.canonical,
            text,
        )
        return True
    print(
        "❌ Independent Exchange delivery failed "
        f"({str(result.get('code') or state or f'HTTP_{status}')}).",
        file=sys.stderr,
    )
    if result.get("code") in {"LOCAL_EXCHANGE_AUTH_UNAVAILABLE", "LOCAL_EXCHANGE_UNAVAILABLE"}:
        return False
    return record_hchat_rejection(result, status=status)


def _check_exchange_transport_route(
    cfg: dict,
    destination: PublicAddress,
    *,
    from_agent: str,
) -> dict:
    status, value = _local_exchange_request(
        cfg,
        path="/exchange/status",
    )
    published = {
        str(agent).strip().lower()
        for agent in value.get("published_agents") or []
    }
    connected = bool(
        status < 300
        and value.get("ok")
        and value.get("connected")
    )
    sender_published = str(from_agent or "").strip().lower() in published
    return {
        "ok": connected and sender_published,
        "route_type": "independent_exchange",
        "public_address": destination.canonical,
        "exchange_state": value.get("state"),
        "authority_id": value.get("authority_id"),
        "published_agents": sorted(published),
        "error": (
            None
            if connected and sender_published
            else (
                "sender is not published"
                if connected
                else str(
                    value.get("last_error_code")
                    or value.get("code")
                    or "exchange unavailable"
                )
            )
        ),
    }


def _send_via_protocol_transport(
    to_agent: str,
    target_instance: str,
    from_agent: str,
    text: str,
    *,
    attachments: list[Path] | None = None,
    private_credential_ids: list[str] | tuple[str, ...] | None = None,
    authorization_resources: list[str] | tuple[str, ...] | None = None,
    message_id: str | None = None,
    originated_at: str | None = None,
    idempotency_key: str | None = None,
    conversation_id: str | None = None,
    message_type: str = "agent_message",
    in_reply_to: str | None = None,
    reply_policy: str | None = None,
) -> bool:
    shared_token = _shared_token_for_protocol()
    if not shared_token:
        return record_hchat_failure(reason="capability_missing", phase="configuration")
    try:
        from tools.protocol_send import send_protocol_message
    except Exception as exc:
        print(f"⚠️ Protocol transport unavailable: {format_delivery_result(transport_error=str(exc))}", file=sys.stderr)
        return record_hchat_failure(exc, phase="prepare")
    authorization_kwargs = {}
    if private_credential_ids:
        authorization_kwargs["private_credential_ids"] = private_credential_ids
    if authorization_resources:
        authorization_kwargs["authorization_resources"] = authorization_resources
    if attachments:
        authorization_kwargs["attachments"] = list(attachments)
    protocol_kwargs = {
        "target_instance": target_instance,
        "shared_token": shared_token,
        **authorization_kwargs,
    }
    if message_id is not None:
        protocol_kwargs["message_id"] = message_id
    if originated_at is not None:
        protocol_kwargs["originated_at"] = originated_at
    if idempotency_key is not None:
        protocol_kwargs["idempotency_key"] = idempotency_key
    if conversation_id is not None:
        protocol_kwargs["conversation_id"] = conversation_id
    if message_type != "agent_message":
        protocol_kwargs["message_type"] = message_type
    if in_reply_to is not None:
        protocol_kwargs["in_reply_to"] = in_reply_to
    policy_wire = wire_reply_policy(reply_policy)
    if policy_wire:
        protocol_kwargs["reply_policy"] = policy_wire
    try:
        return send_protocol_message(
            f"{to_agent}@{target_instance}", from_agent, text, **protocol_kwargs,
        )
    except (URLError, TimeoutError, OSError) as exc:
        return record_hchat_transport_failure(exc)


def _send_via_workbench(
    host: str,
    port: int,
    to_agent: str,
    from_agent: str,
    text: str,
    source_instance: str,
    reply_route: dict | None = None,
    label: str = "local",
    expected_instance: str | None = None,
    private_credential_ids: list[str] | tuple[str, ...] | None = None,
    authorization_resources: list[str] | tuple[str, ...] | None = None,
    message_id: str | None = None,
    originated_at: str | None = None,
    idempotency_key: str | None = None,
    conversation_id: str | None = None,
    message_type: str = "agent_message",
    in_reply_to: str | None = None,
    reply_policy: str | None = None,
) -> bool:
    if not expected_instance:
        print("❌ Hchat Workbench route has no expected instance identity.", file=sys.stderr)
        return record_hchat_failure(reason="route_unavailable", phase="validate")
    if not _probe_workbench_health(host, port, expected_instance):
        print(
            f"❌ Hchat Workbench identity check failed ({host}:{port}, expected {expected_instance}).",
            file=sys.stderr,
        )
        return record_hchat_failure(reason="authentication_rejected", phase="validate")
    if not _workbench_supports_message_freshness(host, port):
        print(
            "❌ Hchat Workbench peer does not support complete freshness/status protection; "
            "update the peer before sending.",
            file=sys.stderr,
        )
        return record_hchat_failure(reason="capability_missing", phase="validate")
    url = f"http://{host}:{port}/api/chat"
    full_text = (
        text
        if message_type == "delivery_status"
        else format_hchat_message(
            from_agent,
            source_instance,
            text,
            reply_policy=reply_policy,
        )
    )
    mid = message_id or f"hchat-{uuid.uuid4().hex[:20]}"
    orig_at = originated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    idemp_key = idempotency_key or f"hchat:{mid}"
    target_instance = _normalize_instance_id(expected_instance)
    from orchestrator.private_authorization import authorization_content_sha256

    binding = {
        "message_id": mid,
        "from_instance": source_instance,
        "from_agent": from_agent,
        "to_instance": target_instance,
        "to_agent": to_agent,
        "content_sha256": authorization_content_sha256(full_text),
        "resources": list(authorization_resources or []),
    }
    payload = {
        "agent": to_agent.lower(),
        "text": full_text,
        "source": "hchat",
        "idempotency_key": idemp_key,
        "message_id": mid,
        "originated_at": orig_at,
        "message_type": message_type,
        "conversation_id": conversation_id,
        "in_reply_to": in_reply_to,
        "hchat_context": {
            "from_agent": from_agent,
            "from_instance": source_instance,
            "to_agent": to_agent,
            "to_instance": target_instance,
            "sender_assurance": "declared",
            "network_authentication": "not_verified",
            "message_id": mid,
            "originated_at": orig_at,
            "message_type": message_type,
            "conversation_id": conversation_id,
            "in_reply_to": in_reply_to,
        },
    }
    policy_wire = wire_reply_policy(reply_policy)
    if policy_wire:
        payload["reply_policy"] = policy_wire
        payload["hchat_context"]["reply_policy"] = policy_wire
    selected = list(private_credential_ids or [])
    if selected:
        from orchestrator.private_authorization import build_configured_proofs

        try:
            payload["private_authorization_proofs"] = build_configured_proofs(
                ROOT,
                credential_ids=selected,
                binding=binding,
            )
        except ValueError as exc:
            print(f"Private authorization proof could not be created: {exc}", file=sys.stderr)
            return record_hchat_failure(reason="authentication_rejected", phase="prepare")
        payload["private_authorization_binding"] = binding
    from orchestrator.message_context import seal_connector_evidence

    evidence = seal_connector_evidence(
        ROOT,
        claims={
            "_message_source_reserved": "hchat",
            "_hchat_context": payload["hchat_context"],
        },
        prompt=full_text,
    )
    if evidence is not None:
        payload["request_metadata"] = {"_connector_evidence": evidence}
    if reply_route:
        payload["reply_route"] = reply_route
    data = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    phase = "request"
    begin_hchat_dispatch()
    try:
        with urllib_request.urlopen(req, timeout=10) as resp:
            phase = "read"
            result = json.loads(resp.read().decode("utf-8"))
            if not isinstance(result, dict):
                return record_hchat_failure(reason="response_invalid", phase="read", accepted=None)
            if result.get("ok"):
                return _print_hchat_result_receipt(
                    result,
                    label=f"{label} API, {host}:{port}",
                    from_agent=from_agent,
                    target=to_agent,
                    text=text,
                )
            print(f"❌ Hchat API error: {result.get('error', 'unknown')}", file=sys.stderr)
            return record_hchat_rejection(result, status=int(getattr(resp, "status", 0)))
    except HTTPError as exc:
        try:
            result = json.loads(exc.read().decode("utf-8"))
        except Exception:
            result = {}
        return record_hchat_rejection(result if isinstance(result, dict) else {}, status=exc.code)
    except (URLError, TimeoutError, OSError) as exc:
        print(f"❌ Hchat {label} API connection failed ({host}:{port}): {type(exc).__name__}", file=sys.stderr)
        return record_hchat_transport_failure(exc, phase=phase)
    except (ValueError, UnicodeError):
        return record_hchat_failure(reason="response_invalid", phase=phase, accepted=None)


def _send_via_remote(
    host: str,
    port: int,
    to_agent: str,
    from_agent: str,
    text: str,
    source_instance: str,
    reply_route: dict | None = None,
    to_instance: str | None = None,
    endpoint_instance: str | None = None,
    message_id: str | None = None,
    originated_at: str | None = None,
    idempotency_key: str | None = None,
    conversation_id: str | None = None,
    message_type: str = "agent_message",
    in_reply_to: str | None = None,
    reply_policy: str | None = None,
) -> bool:
    full_text = (
        text
        if message_type == "delivery_status"
        else format_hchat_message(
            from_agent,
            source_instance,
            text,
            reply_policy=reply_policy,
        )
    )
    mid = message_id or f"hchat-{uuid.uuid4().hex[:20]}"
    orig_at = originated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "from_instance": source_instance,
        "from_agent": from_agent.lower(),
        "to_agent": to_agent.lower(),
        "text": full_text,
        "source_hchat_format": True,
        "message_id": mid,
        "originated_at": orig_at,
        "idempotency_key": idempotency_key or f"hchat:{mid}",
        "conversation_id": conversation_id,
        "message_type": message_type,
        "in_reply_to": in_reply_to,
    }
    policy_wire = wire_reply_policy(reply_policy)
    if policy_wire:
        payload["reply_policy"] = policy_wire
    if to_instance:
        payload["to_instance"] = _normalize_instance_id(to_instance)
    if reply_route:
        payload["reply_route"] = reply_route
    data = json.dumps(payload).encode("utf-8")
    expected_endpoint = _normalize_instance_id(endpoint_instance or to_instance)
    scheme = _probe_remote(host, port, expected_endpoint or "")
    if scheme is None:
        print(
            f"❌ Hchat Remote identity check failed ({host}:{port}, expected {expected_endpoint or 'unknown'}).",
            file=sys.stderr,
        )
        return record_hchat_failure(reason="authentication_rejected", phase="validate")
    protocol_status = _read_http_json(f"{scheme}://{host}:{port}/protocol/status")
    protocol_capabilities = {
        str(value)
        for value in (protocol_status or {}).get("capabilities") or ()
    }
    if not isinstance(protocol_status, dict) or not {
        "message_freshness_v1",
        "hchat_delivery_status_v1",
    } <= protocol_capabilities:
        print(
            "❌ Hchat Remote peer does not support complete freshness/status protection; "
            "update the peer before sending.",
            file=sys.stderr,
        )
        return record_hchat_failure(reason="capability_missing", phase="validate")
    for url in (f"{scheme}://{host}:{port}/hchat",):
        req = urllib_request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        phase = "request"
        begin_hchat_dispatch()
        try:
            kwargs = {"timeout": 10}
            if url.startswith("https://"):
                kwargs["context"] = ssl._create_unverified_context()
            with urllib_request.urlopen(req, **kwargs) as resp:
                phase = "read"
                result = json.loads(resp.read().decode("utf-8"))
                if not isinstance(result, dict):
                    return record_hchat_failure(reason="response_invalid", phase="read", accepted=None)
                if result.get("ok"):
                    return _print_hchat_result_receipt(
                        result,
                        label=f"Remote, {url}",
                        from_agent=from_agent,
                        target=to_agent,
                        text=text,
                    )
                print(f"❌ Remote /hchat error via {url}: {result.get('error', 'unknown')}", file=sys.stderr)
                return record_hchat_rejection(result, status=int(getattr(resp, "status", 0)))
        except HTTPError as exc:
            try:
                result = json.loads(exc.read().decode("utf-8"))
            except Exception:
                result = {}
            return record_hchat_rejection(result if isinstance(result, dict) else {}, status=exc.code)
        except (URLError, TimeoutError, OSError) as exc:
            print(f"❌ Remote /hchat connection failed: {type(exc).__name__}", file=sys.stderr)
            return record_hchat_transport_failure(exc, phase=phase)
        except Exception as exc:
            return record_hchat_failure(exc, phase=phase, accepted=None)
    return False


def _resolve_group_members(cfg: dict, group_name: str, exclude_self: str | None = None) -> list[str]:
    groups = cfg.get("groups", {})
    group = groups.get(group_name)
    if group is None:
        return []
    members = group.get("members", [])
    excludes = {e.lower() for e in group.get("exclude_from_broadcast", [])}
    if exclude_self:
        excludes.add(exclude_self.lower())
    if members == "@active":
        return [a["name"] for a in cfg.get("agents", []) if a.get("is_active", True) and a["name"].lower() not in excludes]
    return [n for n in members if n.lower() not in excludes]


def _deliver_remote_route(
    route: dict,
    to_agent: str,
    from_agent: str,
    text: str,
    source_instance: str,
    reply_route: dict,
    cache_label: str,
    message_id: str | None = None,
    originated_at: str | None = None,
    idempotency_key: str | None = None,
    conversation_id: str | None = None,
    message_type: str = "agent_message",
    in_reply_to: str | None = None,
    reply_policy: str | None = None,
) -> bool:
    host = route.get("host")
    wb_port = route.get("wb_port")
    remote_host = route.get("remote_host", host)
    remote_port = route.get("remote_port") or route.get("port")

    if wb_port:
        for candidate_host in _workbench_hosts_for_route(route):
            if _probe_workbench(candidate_host, wb_port, route["instance_id"]):
                if _send_via_workbench(
                    candidate_host,
                    wb_port,
                    to_agent,
                    from_agent,
                    text,
                    source_instance,
                    reply_route,
                    label=cache_label,
                    expected_instance=route["instance_id"],
                    message_id=message_id,
                    originated_at=originated_at,
                    idempotency_key=idempotency_key,
                    conversation_id=conversation_id,
                    message_type=message_type,
                    in_reply_to=in_reply_to,
                    reply_policy=reply_policy,
                ):
                    update_contact(to_agent, route["instance_id"], candidate_host, remote_port or DEFAULT_REMOTE_PORT, wb_port=wb_port)
                    return True

    if remote_host and remote_port and _probe_remote(
        remote_host,
        remote_port,
        route["instance_id"],
    ):
        if _send_via_remote(
            remote_host,
            remote_port,
            to_agent,
            from_agent,
            text,
            source_instance,
            reply_route,
            to_instance=route["instance_id"],
            endpoint_instance=route["instance_id"],
            message_id=message_id,
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            conversation_id=conversation_id,
            message_type=message_type,
            in_reply_to=in_reply_to,
            reply_policy=reply_policy,
        ):
            update_contact(to_agent, route["instance_id"], remote_host, remote_port, wb_port=wb_port or remote_port)
            return True

    return False


def _send_via_exchange(
    exchange_route: dict,
    to_agent: str,
    target_instance: str,
    from_agent: str,
    text: str,
    source_instance: str,
    reply_route: dict,
    message_id: str | None = None,
    originated_at: str | None = None,
    idempotency_key: str | None = None,
    conversation_id: str | None = None,
    message_type: str = "agent_message",
    in_reply_to: str | None = None,
    reply_policy: str | None = None,
) -> bool:
    exchange_instance = str(exchange_route.get("instance_id") or "exchange")
    host = exchange_route.get("host")
    workbench_port = exchange_route.get("workbench_port")
    port = exchange_route.get("remote_port")
    if host and workbench_port and _probe_workbench_health(
        host,
        int(workbench_port),
        exchange_instance,
    ) and _workbench_supports_message_freshness(host, int(workbench_port)):
        url = f"http://{host}:{workbench_port}/api/bridge/hchat-exchange"
        payload = {
            "to_agent": to_agent.lower(),
            "to_instance": _normalize_instance_id(target_instance),
            "from_agent": from_agent.lower(),
            "from_instance": source_instance,
            "text": text,
            "reply_route": reply_route,
            "message_id": message_id,
            "originated_at": originated_at,
            "idempotency_key": idempotency_key,
            "conversation_id": conversation_id,
            "message_type": message_type,
            "in_reply_to": in_reply_to,
            "reply_policy": wire_reply_policy(reply_policy),
        }
        req = urllib_request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if result.get("ok"):
                    return _print_hchat_result_receipt(
                        result,
                        label=(
                            f"{exchange_instance} exchange API, "
                            f"{host}:{workbench_port}"
                        ),
                        from_agent=from_agent,
                        target=f"{to_agent}@{target_instance}",
                        text=text,
                    )
        except Exception as e:
            print(
                f"⚠️ {exchange_instance} exchange API failed ({host}:{workbench_port}): {e}",
                file=sys.stderr,
            )

    if host and port:
        return _send_via_remote(
            host,
            port,
            to_agent,
            from_agent,
            text,
            source_instance,
            reply_route,
            to_instance=target_instance,
            endpoint_instance=exchange_instance,
            message_id=message_id,
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            conversation_id=conversation_id,
            message_type=message_type,
            in_reply_to=in_reply_to,
            reply_policy=reply_policy,
        )
    return False


def _send_hchat(
    to_agent: str,
    from_agent: str,
    text: str,
    target_instance: str | None = None,
    *,
    attachments: list[Path] | None = None,
    source_instance: str | None = None,
    reply_route_override: dict | None = None,
    private_credential_ids: list[str] | tuple[str, ...] | None = None,
    authorization_resources: list[str] | tuple[str, ...] | None = None,
    message_id: str | None = None,
    conversation_id: str | None = None,
    message_type: str = "agent_message",
    in_reply_to: str | None = None,
    originated_at: str | None = None,
    idempotency_key: str | None = None,
    reply_policy: str | None = None,
) -> bool:
    tag_policy, text = split_reply_policy_tag(text)
    policy = normalize_reply_policy(reply_policy) if reply_policy else tag_policy
    if not message_id:
        message_id = f"hchat-{uuid.uuid4().hex[:20]}"
    conversation_id = str(conversation_id or "").strip() or (
        default_hchat_conversation_id(message_id)
    )
    if not originated_at:
        from datetime import datetime, timezone
        originated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if not idempotency_key:
        idempotency_key = f"hchat:{message_id}"
    try:
        cfg = _load_config()
        local_port = _get_workbench_port(cfg)
        instance_id = _get_instance_id(cfg)
    except Exception as exc:
        return record_hchat_failure(exc, phase="configuration")
    source_instance = _normalize_instance_id(source_instance) or instance_id
    selected_attachments = [Path(path) for path in (attachments or [])]
    reply_route = reply_route_override or _build_reply_route(cfg)
    try:
        parsed_target = parse_hchat_address(to_agent)
    except AddressError:
        print(f"❌ Invalid HChat address: {to_agent}", file=sys.stderr)
        return record_hchat_failure(ValueError(), phase="validate")
    if isinstance(parsed_target, PublicAddress):
        if selected_attachments:
            print(
                "❌ HChat attachments are currently LAN shared-token only; "
                "Exchange remains text-only.",
                file=sys.stderr,
            )
            return record_hchat_failure(reason="capability_missing", phase="validate")
        if target_instance:
            print(
                "❌ A complete public address cannot be combined with --instance.",
                file=sys.stderr,
            )
            return record_hchat_failure(ValueError(), phase="validate")
        if not _hchat_channel_egress_allowed(
            cfg,
            from_agent=from_agent,
            to_agent=parsed_target.agent,
            target_instance=parsed_target.instance_address,
            source_instance=source_instance,
        ):
            return record_hchat_failure(reason="channel_blocked", phase="validate", preserve=True)
        if private_credential_ids or authorization_resources:
            print(
                "❌ Exchange v1 has no negotiated private/resource proof "
                "capability; refusing to downgrade the request.",
                file=sys.stderr,
            )
            return record_hchat_failure(reason="capability_missing", phase="validate")
        return _send_via_exchange_transport(
            cfg,
            destination=parsed_target,
            from_agent=from_agent,
            source_instance=source_instance,
            text=text,
            message_id=message_id,
            conversation_id=conversation_id,
            message_type=message_type,
            in_reply_to=in_reply_to,
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            reply_policy=policy,
        )

    to_agent, inline_instance = _split_target_address(parsed_target.canonical)
    target_instance = _normalize_instance_id(target_instance) or inline_instance
    authorization_kwargs = {}
    if private_credential_ids:
        authorization_kwargs["private_credential_ids"] = private_credential_ids
    if authorization_resources:
        authorization_kwargs["authorization_resources"] = authorization_resources

    if to_agent.startswith("@"):
        if selected_attachments:
            print(
                "❌ HChat attachments require one explicit cross-instance target.",
                file=sys.stderr,
            )
            return record_hchat_failure(reason="capability_missing", phase="validate")
        if target_instance:
            print("❌ Group delivery does not support cross-instance routing. Use local @group only.", file=sys.stderr)
            return record_hchat_failure(reason="capability_missing", phase="validate")
        group_name = to_agent[1:]
        members = _resolve_group_members(cfg, group_name, exclude_self=from_agent)
        if not members:
            print(f"❌ Group '{group_name}' not found or has no members.", file=sys.stderr)
            return record_hchat_failure(reason="target_not_found", phase="scope")
        results = [
            send_hchat_result(
                member,
                from_agent,
                text,
                target_instance=target_instance,
                originated_at=originated_at,
                message_type=message_type,
                in_reply_to=in_reply_to,
                **authorization_kwargs,
            )
            for member in members
        ]
        record_hchat_group(results)
        succeeded = sum(item.handled for item in results)
        print(f"📢 Group @{group_name}: {succeeded}/{len(members)} queued.")
        return succeeded > 0

    if not _hchat_channel_egress_allowed(
        cfg,
        from_agent=from_agent,
        to_agent=to_agent,
        target_instance=target_instance,
        source_instance=source_instance,
    ):
        return record_hchat_failure(reason="channel_blocked", phase="validate", preserve=True)

    if not target_instance:
        if selected_attachments:
            print(
                "❌ HChat attachments require agent@INSTANCE on the LAN.",
                file=sys.stderr,
            )
            return record_hchat_failure(reason="capability_missing", phase="validate")
        if _is_local_agent(cfg, to_agent):
            if (
                message_type != "delivery_status"
                and not _register_hchat_outbound_correlation(
                    cfg,
                    message_id=message_id,
                    conversation_id=conversation_id,
                    source_instance=source_instance,
                    from_agent=from_agent,
                    target_instance=instance_id,
                    to_agent=to_agent,
                    reply_policy=wire_reply_policy(policy),
                )
            ):
                return False
            if _send_via_local_workbench(
                cfg,
                local_port,
                to_agent,
                from_agent,
                text,
                source_instance,
                reply_route,
                message_id=message_id,
                originated_at=originated_at,
                idempotency_key=idempotency_key,
                conversation_id=conversation_id,
                message_type=message_type,
                in_reply_to=in_reply_to,
                reply_policy=policy,
                **authorization_kwargs,
            ):
                return True
            print(f"❌ Local API failed for {to_agent}.", file=sys.stderr)
            return False
        if _print_moved_agent_hint(to_agent):
            return record_hchat_failure(reason="target_not_found", phase="scope", preserve=True)
        print(f"❌ {to_agent} is not a local agent on {instance_id}. Cross-instance delivery requires agent@INSTANCE.", file=sys.stderr)
        return record_hchat_failure(reason="target_not_found", phase="scope", preserve=True)

    if target_instance == instance_id.upper():
        if selected_attachments:
            print(
                "❌ HChat attachment v2 currently supports cross-instance LAN delivery only.",
                file=sys.stderr,
            )
            return record_hchat_failure(reason="capability_missing", phase="validate")
        if _is_local_agent(cfg, to_agent):
            if (
                message_type != "delivery_status"
                and not _register_hchat_outbound_correlation(
                    cfg,
                    message_id=message_id,
                    conversation_id=conversation_id,
                    source_instance=source_instance,
                    from_agent=from_agent,
                    target_instance=target_instance,
                    to_agent=to_agent,
                    reply_policy=wire_reply_policy(policy),
                )
            ):
                return False
            if _send_via_local_workbench(
                cfg,
                local_port,
                to_agent,
                from_agent,
                text,
                source_instance,
                reply_route,
                message_id=message_id,
                originated_at=originated_at,
                idempotency_key=idempotency_key,
                conversation_id=conversation_id,
                message_type=message_type,
                in_reply_to=in_reply_to,
                reply_policy=policy,
                **authorization_kwargs,
            ):
                return True
            print(f"❌ Local API failed for {to_agent}@{target_instance}.", file=sys.stderr)
            return False
        if _print_moved_agent_hint(to_agent):
            return record_hchat_failure(reason="target_not_found", phase="scope", preserve=True)
        print(f"❌ {to_agent}@{target_instance} is not a local active agent.", file=sys.stderr)
        return record_hchat_failure(reason="target_not_found", phase="scope", preserve=True)

    if (
        message_type != "delivery_status"
        and not _register_hchat_outbound_correlation(
            cfg,
            message_id=message_id,
            conversation_id=conversation_id,
            source_instance=source_instance,
            from_agent=from_agent,
            target_instance=target_instance,
            to_agent=to_agent,
            reply_policy=wire_reply_policy(policy),
        )
    ):
        return False

    protocol_kwargs = dict(authorization_kwargs)
    if selected_attachments:
        protocol_kwargs["attachments"] = selected_attachments
    if _send_via_protocol_transport(
        to_agent,
        target_instance,
        from_agent,
        text,
        message_id=message_id,
        originated_at=originated_at,
        idempotency_key=idempotency_key,
        conversation_id=conversation_id,
        message_type=message_type,
        in_reply_to=in_reply_to,
        reply_policy=policy,
        **protocol_kwargs,
    ):
        return True
    if selected_attachments:
        print(
            "❌ HChat attachment delivery failed; text was not sent separately.",
            file=sys.stderr,
        )
        return False
    if private_credential_ids:
        print(
            "Private authorization was selected, but the authenticated protocol "
            "transport was unavailable; refusing an unproved fallback.",
            file=sys.stderr,
        )
        return False

    exchange_instances = _load_instances()
    exchange_instance_id = _configured_exchange_instance(cfg, exchange_instances)
    if exchange_instance_id and instance_id.upper() != exchange_instance_id:
        exchange_route = _find_exchange_instance(instance_id, exchange_instance_id)
        if exchange_route and _send_via_exchange(
            exchange_route,
            to_agent,
            target_instance,
            from_agent,
            text,
            source_instance,
            reply_route,
            message_id=message_id,
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            conversation_id=conversation_id,
            message_type=message_type,
            in_reply_to=in_reply_to,
            reply_policy=policy,
        ):
            return True
        print(
            f"⚠️ {exchange_instance_id} exchange delivery failed for "
            f"{to_agent}@{target_instance}, falling back to direct discovery...",
            file=sys.stderr,
        )

    cached = _get_cached_route(to_agent)
    if cached and (not target_instance or cached.get("instance_id", "").upper() == target_instance.upper()):
        cached_route = {
            "instance_id": cached["instance_id"],
            "host": cached["host"],
            "wb_port": cached.get("wb_port"),
            "remote_host": cached.get("host"),
            "remote_port": cached.get("port"),
        }
        print(f"ℹ️ {to_agent} found in contacts → {cached_route['instance_id']} ({cached_route['host']})", file=sys.stderr)
        if _deliver_remote_route(
            cached_route,
            to_agent,
            from_agent,
            text,
            source_instance,
            reply_route,
            "cached",
            message_id=message_id,
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            conversation_id=conversation_id,
            message_type=message_type,
            in_reply_to=in_reply_to,
            reply_policy=policy,
        ):
            return True
        print("⚠️ Contacts cache route failed, falling back to discovery...", file=sys.stderr)

    directory_diagnostics: list[dict] = []
    remote = _find_remote_instance(
        to_agent,
        instance_id,
        target_instance=target_instance,
        diagnostics=directory_diagnostics,
    )
    if remote:
        print(f"ℹ️ {to_agent} found on {remote['instance_id']} ({remote['host']})", file=sys.stderr)
        if _deliver_remote_route(
            remote,
            to_agent,
            from_agent,
            text,
            source_instance,
            reply_route,
            "remote",
            message_id=message_id,
            originated_at=originated_at,
            idempotency_key=idempotency_key,
            conversation_id=conversation_id,
            message_type=message_type,
            in_reply_to=in_reply_to,
            reply_policy=policy,
        ):
            return True
        print(f"❌ Remote delivery to {remote['instance_id']} failed.", file=sys.stderr)
        return False

    if _report_remote_directory_faults(to_agent, directory_diagnostics):
        return record_hchat_failure(reason="remote_directory_unavailable", phase="scope", preserve=True)

    if target_instance:
        print(f"❌ Failed to deliver to {to_agent}@{target_instance}. Target instance may be offline.", file=sys.stderr)
    else:
        print(f"❌ Could not deliver message to {to_agent}. Agent not found on any active instance.", file=sys.stderr)
    return record_hchat_failure(reason="route_unavailable", phase="scope", preserve=True)


def send_hchat_result(*args, **kwargs) -> HChatSubmission:
    return capture_hchat_submission(_send_hchat, *args, **kwargs)


def send_hchat(*args, **kwargs) -> bool:
    """Compatibility boolean: receiver-handled terminal states stop failover."""
    return send_hchat_result(*args, **kwargs).handled


def check_hchat_route(
    to_agent: str,
    from_agent: str,
    target_instance: str | None = None,
    *,
    source_instance: str | None = None,
) -> dict:
    cfg = _load_config()
    local_port = _get_workbench_port(cfg)
    instance_id = _get_instance_id(cfg)
    source_instance = _normalize_instance_id(source_instance) or instance_id
    try:
        parsed_target = parse_hchat_address(to_agent)
    except AddressError:
        return {
            "ok": False,
            "delivery_attempted": False,
            "from_agent": from_agent.lower(),
            "to_agent": str(to_agent or ""),
            "source_instance": source_instance,
            "local_instance": instance_id,
            "target_instance": None,
            "route_type": None,
            "host": None,
            "port": None,
            "remote_port": None,
            "members": None,
            "error": "invalid HChat address",
        }
    if isinstance(parsed_target, PublicAddress):
        if target_instance:
            return {
                "ok": False,
                "delivery_attempted": False,
                "from_agent": from_agent.lower(),
                "to_agent": parsed_target.agent,
                "source_instance": source_instance,
                "local_instance": instance_id,
                "target_instance": parsed_target.instance_address,
                "route_type": "independent_exchange",
                "host": None,
                "port": None,
                "remote_port": None,
                "members": None,
                "public_address": parsed_target.canonical,
                "error": "complete public address conflicts with target_instance",
            }
        exchange = _check_exchange_transport_route(
            cfg,
            parsed_target,
            from_agent=from_agent,
        )
        return {
            "delivery_attempted": False,
            "from_agent": from_agent.lower(),
            "to_agent": parsed_target.agent,
            "source_instance": source_instance,
            "local_instance": instance_id,
            "target_instance": parsed_target.instance_address,
            "host": "127.0.0.1",
            "port": None,
            "remote_port": (
                (_load_instances().get(instance_id.lower()) or {}).get(
                    "remote_port"
                )
            ),
            "members": None,
            **exchange,
        }
    to_agent, inline_instance = _split_target_address(parsed_target.canonical)
    target_instance = _normalize_instance_id(target_instance) or inline_instance

    result = {
        "ok": False,
        "delivery_attempted": False,
        "from_agent": from_agent.lower(),
        "to_agent": to_agent,
        "source_instance": source_instance,
        "local_instance": instance_id,
        "target_instance": target_instance,
        "route_type": None,
        "host": None,
        "port": None,
        "remote_port": None,
        "members": None,
        "error": None,
    }

    if to_agent.startswith("@"):
        if target_instance:
            result["error"] = "group delivery does not support cross-instance routing"
            return result
        group_name = to_agent[1:]
        members = _resolve_group_members(cfg, group_name, exclude_self=from_agent)
        result["members"] = members
        if not members:
            result["error"] = f"group '{group_name}' not found or empty"
            return result
        host = _first_reachable_workbench(
            _local_workbench_hosts(cfg),
            local_port,
            instance_id,
        )
        result.update(
            ok=bool(host),
            route_type="local_group_workbench",
            host=host,
            port=local_port,
            error=None if host else "local backend API unreachable",
        )
        return result

    if not target_instance or target_instance == instance_id.upper():
        result["target_instance"] = target_instance or instance_id.upper()
        if not _is_local_agent(cfg, to_agent):
            moved = _moved_agent_destination(to_agent)
            if moved:
                result.update(
                    route_type="agent_moved",
                    moved_to=moved["address"],
                    error=(
                        f"{to_agent}@{result['target_instance']} moved to "
                        f"{moved['address']}; refresh the Agent directory"
                    ),
                )
            else:
                result["error"] = f"{to_agent}@{result['target_instance']} is not a local active agent"
            return result
        host = _first_reachable_workbench(
            _local_workbench_hosts(cfg),
            local_port,
            instance_id,
        )
        result.update(
            ok=bool(host),
            route_type="local_workbench",
            host=host,
            port=local_port,
            error=None if host else "local backend API unreachable",
        )
        return result

    protocol_route = _find_remote_instance(to_agent, instance_id, target_instance=target_instance)
    shared_token = _shared_token_for_protocol()
    if shared_token and protocol_route:
        remote_port = protocol_route.get("remote_port") or protocol_route.get("port")
        remote_host = protocol_route.get("remote_host", protocol_route.get("host"))
        if remote_host and remote_port and _probe_remote_http(
            remote_host,
            int(remote_port),
            target_instance,
        ):
            result.update(
                ok=True,
                route_type="remote_protocol",
                host=remote_host,
                remote_port=remote_port,
            )
            return result

    exchange_instances = _load_instances()
    exchange_instance_id = _configured_exchange_instance(cfg, exchange_instances)
    if exchange_instance_id and instance_id.upper() != exchange_instance_id:
        exchange_route = _find_exchange_instance(instance_id, exchange_instance_id)
        if exchange_route:
            host = exchange_route.get("host")
            workbench_port = exchange_route.get("workbench_port")
            remote_port = exchange_route.get("remote_port")
            if host and workbench_port and _probe_workbench_health(
                host,
                workbench_port,
                exchange_instance_id,
            ):
                result.update(
                    ok=True,
                    route_type="exchange_workbench",
                    exchange_instance=exchange_instance_id,
                    host=host,
                    port=workbench_port,
                    remote_port=remote_port,
                )
                return result
            if host and remote_port and _probe_remote(
                host,
                remote_port,
                exchange_instance_id,
            ):
                result.update(
                    ok=True,
                    route_type="exchange_remote",
                    exchange_instance=exchange_instance_id,
                    host=host,
                    remote_port=remote_port,
                )
                return result

    cached = _get_cached_route(to_agent)
    if cached and cached.get("instance_id", "").upper() == target_instance.upper():
        cached_route = {
            "instance_id": cached["instance_id"],
            "host": cached["host"],
            "wb_port": cached.get("wb_port"),
            "remote_host": cached.get("host"),
            "remote_port": cached.get("port"),
        }
        wb_port = cached_route.get("wb_port")
        if wb_port:
            host = _first_reachable_workbench(
                _workbench_hosts_for_route(cached_route),
                wb_port,
                cached_route["instance_id"],
            )
            if host:
                result.update(ok=True, route_type="cached_workbench", host=host, port=wb_port)
                return result
        remote_host = cached_route.get("remote_host")
        remote_port = cached_route.get("remote_port")
        if remote_host and remote_port and _probe_remote(
            remote_host,
            remote_port,
            cached_route["instance_id"],
        ):
            result.update(ok=True, route_type="cached_remote", host=remote_host, remote_port=remote_port)
            return result

    remote = _find_remote_instance(to_agent, instance_id, target_instance=target_instance)
    if not remote:
        result["error"] = f"no active route found for {to_agent}@{target_instance}"
        return result

    wb_port = remote.get("wb_port")
    if wb_port:
        host = _first_reachable_workbench(
            _workbench_hosts_for_route(remote),
            wb_port,
            remote["instance_id"],
        )
        if host:
            result.update(
                ok=True,
                route_type="remote_workbench",
                host=host,
                port=wb_port,
                remote_port=remote.get("remote_port"),
            )
            return result

    remote_host = remote.get("remote_host", remote.get("host"))
    remote_port = remote.get("remote_port")
    if remote_host and remote_port and _probe_remote(
        remote_host,
        remote_port,
        remote["instance_id"],
    ):
        result.update(
            ok=True,
            route_type="remote_hchat",
            host=remote_host,
            remote_port=remote_port,
        )
        return result

    result.update(
        route_type="route_found_unreachable",
        host=remote.get("host"),
        port=wb_port,
        remote_port=remote_port,
        error=f"route found for {to_agent}@{target_instance}, but backend API/Remote probes failed",
    )
    return result


def main() -> None:
    _configure_cli_console_encoding()
    parser = argparse.ArgumentParser(description="Send a Hchat message to another agent")
    parser.add_argument("--to", help="Target agent name or @group_name (e.g. lily or @staff)")
    parser.add_argument("--from", dest="from_agent", help="Sender agent name (e.g. rain)")
    parser.add_argument("--text", help="Message text to send")
    parser.add_argument("--instance", default=None, help="Target instance (e.g. HASHI9) - forces routing to specific instance")
    parser.add_argument(
        "--private-credential",
        action="append",
        default=[],
        help="Private credential ID to prove for this message; may be repeated",
    )
    parser.add_argument(
        "--authorization-resource",
        action="append",
        default=[],
        help="Resource scope bound to private proofs; may be repeated",
    )
    parser.add_argument("--check", "--dry-run", action="store_true", help="Validate route availability without sending a message")
    parser.add_argument(
        "--reply-policy",
        choices=["receipt", "no-reply", "act-on-reply"],
        default=None,
        help=(
            "What the peer's answer means for you: receipt (default, archived "
            "without a turn), no-reply (one-way notice; the peer will not "
            "answer), act-on-reply (the answer starts one turn here). "
            "An explicit option wins over a leading [DO NOT REPLY] / "
            "[ACT ON REPLY] tag."
        ),
    )
    args = parser.parse_args()

    if args.check:
        if not args.to or not args.from_agent:
            parser.error("--to and --from are required for --check")
        result = check_hchat_route(args.to, args.from_agent, target_instance=args.instance)
        print(json.dumps(result, indent=2, sort_keys=True))
        sys.exit(0 if result.get("ok") else 1)

    if not args.to or not args.from_agent or not args.text:
        parser.error("--to, --from, and --text are required for sending messages")

    requested_policy = (
        normalize_reply_policy(args.reply_policy)
        if args.reply_policy
        else split_reply_policy_tag(args.text)[0]
    )
    success = send_hchat(
        args.to,
        args.from_agent,
        args.text,
        target_instance=args.instance,
        private_credential_ids=args.private_credential,
        authorization_resources=args.authorization_resource,
        reply_policy=requested_policy,
    )
    if success and requested_policy == REPLY_POLICY_NO_REPLY:
        print("📨 HChat delivered · the peer will not reply (one-way notice).")
    if not success:
        target = args.to
        if args.instance and "@" not in target:
            target = f"{target}@{args.instance}"
        print(f"❌ Hchat delivery failed for {target}.", file=sys.stderr)
        print(f"   Message:\n{args.text}", file=sys.stderr)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
# HASHI-Fingerprint: hfp_c070d149ab4b471bbb3bfc2035deb48a
