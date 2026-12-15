from __future__ import annotations
import os
import json
import time
import asyncio
import hashlib
import logging
import sqlite3
import threading
from collections.abc import Mapping
from pathlib import Path

import adapters.stream_events as stream_event_types
from adapters.base import BaseBackend, BackendCapabilities, BackendResponse, TokenUsage
from adapters.codex_app_server import CodexAppServerToolBridge, disabled_mcp_override
from adapters.codex_errors import CodexFailure, parse_codex_failure
from adapters.codex_event_log import (
    DEFAULT_BACKUP_COUNT,
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_EVENT_BYTES,
    CodexEventLogWriter,
)
from adapters.codex_usage import (
    CodexUsageCheckpoints,
    cumulative_usage,
    last_logged_usage,
)
from adapters.stream_io import iter_stream_lines
from adapters.stream_events import (
    StreamCallback, StreamEvent,
    KIND_TOOL_END, KIND_TOOL_START,
    KIND_FILE_EDIT, KIND_SHELL_EXEC, KIND_PROGRESS,
)
from orchestrator.multimodal_contract import (
    local_fallback_attachment_text,
    media_failure_code,
    MultimodalContractError,
    normalize_request_content,
    request_content_has_media,
    route_request_content,
    routing_decisions_payload,
    validate_authorized_media_references,
)
from orchestrator.process_execution import (
    process_group_kwargs,
    resolve_argv_invocation,
)
from adapters.hashi_mcp import current_hashi_mcp_invocation, prepare_hashi_mcp

_CODEX_REQUEST_REASONING_EFFORTS = frozenset(
    {"none", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}
)
# OpenAI's GPT-6 Astra model page documents a 1,050,000-token context
# window, a 922,000-token maximum input, and 128,000 maximum output tokens.
HASHI_MODEL_CAPACITY_PROFILES = {
    "gpt-6-astra": {
        "context_window_tokens": 1_050_000,
        "response_headroom_tokens": 128_000,
        "capacity_provenance": "official_openai_model_docs_2026-09-07",
    },
}
_CODEX_TOOL_ITEM_TYPES = frozenset(
    {
        "collab_tool_call",
        "command_execution",
        "computer_use",
        "dynamic_tool_call",
        "file_change",
        "function_call",
        "image_generation",
        "mcp_tool_call",
        "tool_call",
        "web_search",
    }
)
_CODEX_SIDE_EFFECT_ITEM_TYPES = _CODEX_TOOL_ITEM_TYPES - {"web_search"}
# Stated in the receipt when a turn ran without the interactive question channel.
CODEX_QUESTION_DEGRADED_NOTE = (
    "[HASHI] Interactive questions were unavailable for this turn: the question "
    "database write lock stayed busy. The work reported above ran normally "
    "without them."
)


class CodexCLIAdapter(BaseBackend):
    LONG_PROMPT_STDIN_THRESHOLD = 24000
    DEFAULT_IDLE_TIMEOUT_SEC = 60 * 60
    POST_TURN_COMPLETION_GRACE_SEC = 15
    MAX_STDERR_CAPTURE_BYTES = 256 * 1024
    MCP_INVENTORY_TIMEOUT_SEC = 30
    MCP_INVENTORY_MAX_ATTEMPTS = 2
    WORKSPACE_PREFLIGHT_MAX_ENTRIES = 4096

    def _define_capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            supports_sessions=True,
            supports_files=True,
            supports_tool_use=True,
            supports_thinking_stream=False,
            supports_headless_mode=True,
            supports_commentary_stream=True,
            supports_progress_stream=True,
            supports_tool_stream=True,
            supports_answer_stream=False,
        )

    def __init__(self, agent_config, global_config, api_key: str = None):
        super().__init__(agent_config, global_config, api_key)
        self.logger = logging.getLogger(f"Backend.Codex.{self.config.name}")
        self.current_proc = None
        # Codex adapters carry process/session/usage state.  Serialize direct
        # callers as a final safety boundary even when an upstream pool also
        # leases adapters exclusively.
        self._request_lock = asyncio.Lock()
        self._active_read_tasks: list[asyncio.Task] = []
        self._external_tool_processes: set[object] = set()
        self._active_app_server_bridge: CodexAppServerToolBridge | None = None
        self._external_mcp_server_names: tuple[str, ...] | None = None
        self._external_mcp_server_transport_types: dict[str, str] = {}
        self.effort = ((self.config.extra or {}).get("effort") or "medium").lower()
        self.cmd_base = self.global_config.codex_cmd
        self.access_root = str(self.config.resolve_access_root())
        self.events_log_path = self.config.workspace_dir / "codex_exec_events.jsonl"
        self._usage_checkpoints = CodexUsageCheckpoints(
            self.config.workspace_dir / "backend_state" / "codex_cli" / "usage.sqlite3"
        )
        extra = dict(self.config.extra or {})

        def configured_int(key: str, default: int, *, minimum: int) -> int:
            raw = extra.get(key)
            if raw is None:
                return default
            try:
                parsed = int(raw)
            except (TypeError, ValueError):
                self.logger.warning(
                    "Invalid %s=%r; using default %s",
                    key,
                    raw,
                    default,
                )
                return default
            if parsed < minimum:
                self.logger.warning(
                    "Invalid %s=%s; minimum is %s, using default %s",
                    key,
                    parsed,
                    minimum,
                    default,
                )
                return default
            return parsed

        self.events_log_max_bytes = configured_int(
            "codex_event_log_max_bytes",
            DEFAULT_MAX_BYTES,
            minimum=64 * 1024,
        )
        self.events_log_backup_count = configured_int(
            "codex_event_log_backups",
            DEFAULT_BACKUP_COUNT,
            minimum=0,
        )
        self.events_log_max_event_bytes = configured_int(
            "codex_event_log_max_event_bytes",
            DEFAULT_MAX_EVENT_BYTES,
            minimum=1024,
        )
        # Persistent session state
        self._session_id: str | None = None
        self._session_mode: bool = bool((self.config.extra or {}).get("session_mode", False))
        # Real token usage captured from turn.completed events
        self._last_usage: TokenUsage | None = None
        self._last_cumulative_usage: TokenUsage | None = None
        self.tool_registry = None
        self._hashi_mcp_enabled = False
        self._native_hook_supported = False
        # One request's question decision, resolved before its Gateway is
        # written and consumed by the turn's own execution.
        self._question_channels: dict[str, dict] = {}
        self._question_channel_lock = threading.Lock()

    def _should_use_stdin_transport(self, prompt: str) -> bool:
        if (
            "\n" in prompt
            or "\r" in prompt
            or len(prompt) > self.LONG_PROMPT_STDIN_THRESHOLD
        ):
            return True
        if os.name != "nt":
            return False
        try:
            invocation = resolve_argv_invocation((self.cmd_base,))
        except (OSError, ValueError):
            return False
        if invocation.launcher != "cmd":
            return False
        # Windows .cmd launch goes through cmd.exe. Always use stdin to avoid
        # the 8191-char cmd.exe limit and quoting inflation from special characters.
        return True

    async def initialize(self) -> bool:
        self.logger.info("Initializing Codex CLI backend...")
        self.config.workspace_dir.mkdir(parents=True, exist_ok=True)
        try:
            invocation = resolve_argv_invocation((self.cmd_base, "--version"))
            proc = await asyncio.create_subprocess_exec(
                *invocation.argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **process_group_kwargs(),
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                err = stderr.decode(errors="replace").strip()
                self.logger.error(f"Codex CLI version check failed: {err}")
                return False
            version = stdout.decode(errors="replace").strip()
            self.logger.info(f"Codex CLI version: {version}")
            import re
            match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", version)
            self._native_hook_supported = bool(match and tuple(map(int, match.groups())) >= (0, 160, 0))
            if not self._native_hook_supported:
                self.logger.warning("Codex native process guard requires the qualified CLI 0.160.0 or newer; unavailable for %s", version)
            descriptor = prepare_hashi_mcp(self, backend="codex-cli")
            if descriptor is not None:
                descriptor.close()
            return True
        except Exception as e:
            self.logger.error(f"Codex CLI not accessible: {e}")
            return False

    async def _discover_mcp_servers(self) -> tuple[str, ...]:
        """Inventory standalone MCP servers with execution's plugin state."""
        # force_kill_process_tree() terminates subprocess trees. The inventory
        # process must never inherit HASHI's own process group.
        extra_kwargs: dict[str, object] = process_group_kwargs()
        for attempt in range(1, self.MCP_INVENTORY_MAX_ATTEMPTS + 1):
            invocation = resolve_argv_invocation(
                (self.cmd_base, "--disable", "plugins", "mcp", "list", "--json")
            )
            proc = await asyncio.create_subprocess_exec(
                *invocation.argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.effective_workdir),
                **extra_kwargs,
            )
            self._external_tool_processes.add(proc)
            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=self.MCP_INVENTORY_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                await self.force_kill_process_tree(
                    proc,
                    logger=self.logger,
                    reason="codex-mcp-isolation-preflight-timeout",
                )
                if attempt >= self.MCP_INVENTORY_MAX_ATTEMPTS:
                    raise RuntimeError(
                        "codex mcp list timed out after "
                        f"{attempt} attempts "
                        f"({self.MCP_INVENTORY_TIMEOUT_SEC}s each)"
                    )
                self.logger.warning(
                    "Codex MCP inventory timed out after %ss; retrying (%s/%s).",
                    self.MCP_INVENTORY_TIMEOUT_SEC,
                    attempt + 1,
                    self.MCP_INVENTORY_MAX_ATTEMPTS,
                )
                continue
            except asyncio.CancelledError:
                await self.force_kill_process_tree(
                    proc,
                    logger=self.logger,
                    reason="codex-mcp-isolation-preflight-cancelled",
                )
                raise
            finally:
                self._external_tool_processes.discard(proc)
            break
        if proc.returncode != 0:
            detail = stderr.decode(errors="replace").strip()
            raise RuntimeError(detail or "codex mcp list failed")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("codex mcp list returned invalid JSON") from exc
        if not isinstance(payload, list):
            raise RuntimeError("codex mcp list returned an unexpected payload")
        names = {
            str(item.get("name") or "").strip()
            for item in payload
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        }
        self._external_mcp_server_transport_types = {
            str(item.get("name") or "").strip(): str(item["transport"].get("type") or "")
            for item in payload
            if isinstance(item, dict)
            and str(item.get("name") or "").strip()
            and isinstance(item.get("transport"), dict)
        }
        return tuple(sorted(names))

    def supports_external_tool_passthrough(self, model: str | None = None) -> bool:
        """Codex app-server dynamic tools back caller-owned function calls."""
        return bool(str(model or self.config.model or "").strip())

    def supports_structured_conversation(self, model: str | None = None) -> bool:
        """Codex app-server accepts ordered text/image conversation parts."""
        return bool(str(model or self.config.model or "").strip())

    def _request_reasoning_effort(
        self,
        *,
        request_options: Mapping | None = None,
        reasoning_effort: str | None = None,
    ) -> str | None:
        """Resolve one request without mutating the pooled adapter default."""

        configured = reasoning_effort
        if configured is None and isinstance(request_options, Mapping):
            configured = request_options.get("reasoning_effort")
        if configured is None:
            configured = self.effort
        if configured is None:
            return None
        if not isinstance(configured, str) or not configured.strip():
            raise ValueError("Codex reasoning_effort must be a non-empty string")
        normalized = configured.strip().casefold()
        if normalized not in _CODEX_REQUEST_REASONING_EFFORTS:
            raise ValueError(
                "Codex reasoning_effort must be one of: "
                + ", ".join(sorted(_CODEX_REQUEST_REASONING_EFFORTS))
            )
        return normalized

    async def generate_external_tool_response(
        self,
        messages: list[dict],
        tools: list[dict],
        request_id: str,
        *,
        tool_choice=None,
        parallel_tool_calls: bool | None = None,
        use_streaming: bool = False,
        request_options: dict | None = None,
        on_stream_event=None,
        model: str | None = None,
    ) -> BackendResponse:
        """Capture one Codex dynamic-tool batch without executing caller tools."""
        async with self._request_lock:
            return await self._generate_external_tool_response(
                messages,
                tools,
                request_id,
                tool_choice=tool_choice,
                parallel_tool_calls=parallel_tool_calls,
                use_streaming=use_streaming,
                request_options=request_options,
                on_stream_event=on_stream_event,
                model=model,
            )

    async def _generate_external_tool_response(
        self,
        messages: list[dict],
        tools: list[dict],
        request_id: str,
        *,
        tool_choice=None,
        parallel_tool_calls: bool | None = None,
        use_streaming: bool = False,
        request_options: dict | None = None,
        on_stream_event=None,
        model: str | None = None,
    ) -> BackendResponse:
        selected_effort = self._request_reasoning_effort(
            request_options=request_options,
        )
        tool_workspace: Path | None = None
        if isinstance(request_options, Mapping):
            raw_workspace = request_options.get(
                "_hashi_internal_tool_workspace"
            )
            if raw_workspace:
                tool_workspace = Path(str(raw_workspace))
        try:
            # Refresh on every request so an MCP server added after adapter
            # initialization can never escape the isolated tool-call boundary.
            self._external_mcp_server_names = await self._discover_mcp_servers()
        except Exception as exc:
            return BackendResponse(
                text="",
                duration_ms=0,
                error=(
                    "Codex API tool-call isolation is unavailable because "
                    f"configured MCP servers could not be inventoried: {exc}"
                ),
                is_success=False,
            )

        selected_model = str(model or self.config.model or "").strip()

        async def force_kill(proc, reason: str) -> None:
            await self.force_kill_process_tree(
                proc,
                logger=self.logger,
                reason=reason,
            )

        bridge = CodexAppServerToolBridge(
            command=self.cmd_base,
            model=selected_model,
            effort=selected_effort or "medium",
            idle_timeout_sec=self.IDLE_TIMEOUT_SEC,
            disabled_mcp_servers=self._external_mcp_server_names,
            logger=self.logger,
            on_process_started=self._external_tool_processes.add,
            on_process_stopped=self._external_tool_processes.discard,
            force_kill=force_kill,
        )
        self._active_app_server_bridge = bridge
        try:
            return await bridge.run(
                messages,
                tools,
                request_id,
                tool_choice=tool_choice,
                parallel_tool_calls=parallel_tool_calls,
                use_streaming=use_streaming,
                on_stream_event=on_stream_event,
                workspace_dir=tool_workspace,
            )
        finally:
            if self._active_app_server_bridge is bridge:
                self._active_app_server_bridge = None

    async def steer_active(
        self,
        direction: str,
        *,
        request_id: str = "",
    ) -> dict | None:
        """Steer the live app-server turn in place when that transport is active."""

        bridge = self._active_app_server_bridge
        if bridge is None:
            return None
        return await bridge.steer_active(direction, request_id=request_id)

    async def generate_structured_response(
        self,
        messages: list[dict],
        request_id: str,
        *,
        use_streaming: bool = False,
        request_options: dict | None = None,
        on_stream_event=None,
        model: str | None = None,
    ) -> BackendResponse:
        """Run multipart conversation input without entering caller-tool mode."""

        return await self.generate_external_tool_response(
            messages,
            [],
            request_id,
            tool_choice="none",
            parallel_tool_calls=False,
            use_streaming=use_streaming,
            request_options=request_options,
            on_stream_event=on_stream_event,
            model=model,
        )

    async def handle_new_session(self) -> bool:
        """Clear session ID so the next request starts a fresh codex session."""
        async with self._request_lock:
            old_id = self._session_id
            self._session_id = None
            if old_id:
                self.logger.info(
                    f"Codex session cleared (was {old_id[:8]}…). "
                    "Next request starts fresh."
                )
            else:
                self.logger.info(
                    "Codex handle_new_session: no active session, nothing to clear."
                )
        return True

    def set_session_mode(self, enabled: bool) -> None:
        self._session_mode = bool(enabled)
        self._session_id = None
        self.logger.info("Session mode set to %s", "ON" if enabled else "OFF")

    def should_bootstrap_on_startup(self) -> bool:
        return False

    def _sanitize_for_codex(self, prompt: str) -> str:
        """Preserve caller prompts verbatim without mangling Markdown or diffs."""
        return prompt

    def _emit_stream_event(self, event: StreamEvent | None, on_stream_event: StreamCallback) -> None:
        self._schedule_stream_event(on_stream_event, event)

    def _command_text(self, item: dict) -> str:
        raw_cmd = item.get("command")
        if isinstance(raw_cmd, list):
            cmd = " ".join(str(part) for part in raw_cmd if part)
        else:
            cmd = str(raw_cmd or "").strip()
        return " ".join(cmd.split())

    def _summarize_command(self, item: dict) -> str:
        cmd = self._command_text(item)
        if not cmd:
            return "Running command"
        return f"Running: {cmd[:100]}"

    @staticmethod
    def _mcp_completion_outcome(item: Mapping[str, object]) -> str:
        """Classify only typed MCP terminal evidence; never inspect result text."""

        status = str(item.get("status") or "").strip().casefold()
        result = item.get("result")
        result_is_error = (
            result.get("is_error") if isinstance(result, Mapping) else None
        )
        error = item.get("error")
        if (
            result_is_error is True
            or error not in (None, "", {}, [])
            or status
            in {
                "failed",
                "failure",
                "error",
                "declined",
                "cancelled",
                "canceled",
            }
        ):
            return "failed"
        if result_is_error is False or status in {
            "completed",
            "complete",
            "success",
            "succeeded",
        }:
            return "success"
        return "unknown"

    def _summarize_file_change(self, item: dict) -> tuple[str, str, tuple[str, ...]]:
        changes = item.get("changes")
        if isinstance(changes, list) and changes:
            paths = []
            for change in changes:
                if not isinstance(change, dict):
                    continue
                path = str(change.get("path") or "").strip()
                if path:
                    paths.append(path)
            if paths:
                if len(paths) == 1:
                    return (f"Edited: {paths[0]}", paths[0], tuple(paths))
                preview = ", ".join(paths[:2])
                if len(paths) > 2:
                    preview += ", ..."
                return (
                    f"Edited {len(paths)} files: {preview}",
                    paths[0],
                    tuple(paths),
                )
        path = str(item.get("file_path") or "").strip() or "unknown"
        paths = () if path == "unknown" else (path,)
        return (f"Edited: {path}", path, paths)

    def _flush_pending_agent_message(
        self,
        pending_agent_message: dict | None,
        on_stream_event: StreamCallback,
    ) -> None:
        if on_stream_event is None or not pending_agent_message:
            return
        text = str(pending_agent_message.get("text") or "").strip()
        if not text:
            return
        self._emit_stream_event(
            # Resolve through the module at emission time so a running bridge
            # can load a newly introduced event kind in the same hot restart.
            StreamEvent(kind=stream_event_types.KIND_COMMENTARY, summary=text),
            on_stream_event,
        )

    def _parse_codex_event(
        self,
        raw_line: str,
        on_stream_event: StreamCallback,
        pending_agent_message: dict | None = None,
    ) -> dict | None:
        """Parse a single Codex JSONL line and emit stream events when possible."""
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            return pending_agent_message
        if not isinstance(event, Mapping):
            return pending_agent_message

        etype = event.get("type", "")
        item = event.get("item") or {}
        if not isinstance(item, Mapping):
            item = {}
        item_type = item.get("type", "")

        if etype == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict):
                try:
                    self._last_cumulative_usage = cumulative_usage(usage)
                except (TypeError, ValueError) as exc:
                    self.logger.warning("Invalid Codex cumulative usage: %s", exc)
            return None

        if pending_agent_message:
            # Codex uses `agent_message` for intermediate progress updates as well as
            # the final answer. Hold the latest one until another event arrives; if
            # anything except `turn.completed` follows, it was model-authored interim
            # commentary. `turn.completed` is handled above so the held final answer
            # is not duplicated in the thinking channel.
            self._flush_pending_agent_message(pending_agent_message, on_stream_event)
            pending_agent_message = None

        se: StreamEvent | None = None

        if etype == "turn.started":
            se = StreamEvent(kind=KIND_PROGRESS, summary="Codex started reasoning")
        elif etype == "item.started" and item_type == "command_execution":
            se = StreamEvent(
                kind=KIND_SHELL_EXEC,
                summary=self._summarize_command(item),
                tool_name="Bash",
                metadata={"command": self._command_text(item)},
            )
        elif etype == "item.completed" and item_type == "command_execution":
            exit_code = item.get("exit_code", "?")
            se = StreamEvent(
                kind=KIND_TOOL_END,
                summary=f"Command exited ({exit_code})",
                tool_name="Bash",
                metadata={
                    "command": self._command_text(item),
                    "exit_code": exit_code,
                },
            )
        elif (
            etype in {"item.started", "item.completed"}
            and item_type == "mcp_tool_call"
        ):
            raw_server = item.get("server")
            raw_tool = item.get("tool") or item.get("name")
            server_name = (
                " ".join(raw_server.split())[:80]
                if isinstance(raw_server, str)
                else ""
            )
            tool_name = (
                " ".join(raw_tool.split())[:160]
                if isinstance(raw_tool, str)
                else ""
            )
            display_name = tool_name or "MCP tool"
            server_suffix = f" via {server_name}" if server_name else ""
            phase = "start" if etype == "item.started" else "end"
            raw_item_id = item.get("id")
            item_id = raw_item_id.strip() if isinstance(raw_item_id, str) else ""
            event_id = (
                "codex:mcp:"
                f"{hashlib.sha256(item_id.encode('utf-8')).hexdigest()[:24]}:{phase}"
                if item_id
                else ""
            )
            outcome = (
                self._mcp_completion_outcome(item)
                if etype == "item.completed"
                else ""
            )
            if outcome == "failed":
                summary = f"Failed {display_name}{server_suffix}"
            elif outcome == "success":
                summary = f"Completed {display_name}{server_suffix}"
            elif outcome == "unknown":
                summary = f"Finished {display_name}{server_suffix} (outcome unknown)"
            else:
                summary = f"Calling {display_name}{server_suffix}"
            metadata = {
                key: value
                for key, value in (
                    ("server", server_name),
                    ("tool", tool_name),
                    ("outcome", outcome),
                )
                if value
            }
            if outcome in {"success", "failed"}:
                metadata["is_error"] = outcome == "failed"
            se = StreamEvent(
                kind=(KIND_TOOL_START if etype == "item.started" else KIND_TOOL_END),
                summary=summary,
                tool_name=tool_name or "MCP",
                event_id=event_id,
                origin="codex-cli:mcp",
                phase="execution",
                provenance="provider_returned",
                metadata=metadata,
            )
        elif etype == "item.completed" and item_type == "file_change":
            summary, path, paths = self._summarize_file_change(item)
            se = StreamEvent(
                kind=KIND_FILE_EDIT,
                summary=summary,
                file_path=path,
                metadata={"file_paths": paths},
            )
        elif etype == "item.started" and item_type == "todo_list":
            se = StreamEvent(kind=KIND_PROGRESS, summary="Updated task list")
        elif etype == "item.completed" and item_type == "agent_message":
            pending_agent_message = {"text": item.get("text") or ""}

        self._emit_stream_event(se, on_stream_event)
        return pending_agent_message

    def _build_cmd(
        self,
        prompt_arg: str,
        output_path: Path,
        *,
        reasoning_effort: str | None = None,
        image_paths: tuple[Path, ...] = (),
        native_hook_receipt: Path | None = None,
    ) -> list[str]:
        """Build the codex exec command. Uses 'resume' sub-command if a session exists.

        Note: 'codex exec resume' supports fewer flags than 'codex exec' — notably
        it does NOT support --add-dir (the session already has the access root from
        the original exec call that created it).
        """
        base_flags = [
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            "--json",
            "--output-last-message", str(output_path),
        ]
        if self.config.model and self.config.model != "default":
            base_flags += ["--model", self.config.model]
        selected_effort = self._request_reasoning_effort(
            reasoning_effort=reasoning_effort,
        )
        if selected_effort:
            base_flags += ["-c", f'model_reasoning_effort="{selected_effort}"']
        for image_path in image_paths:
            base_flags += ["--image", str(image_path)]
        descriptor = None
        if self._hashi_mcp_enabled:
            descriptor = current_hashi_mcp_invocation(self)
            if descriptor is None:
                raise RuntimeError(
                    "Codex Fixed Tool Gateway request-scoped invocation is missing"
                )
        if descriptor:
            # A Fixed CLI request must expose exactly the request-scoped HASHI
            # Gateway plus Codex's ordinary local coding surface. Disable every
            # MCP server visible through user or project config before enabling
            # our gateway, and turn off other optional external tool surfaces.
            for feature in (
                "apps",
                "plugins",
                "multi_agent",
                "browser_use",
                "computer_use",
                "image_generation",
            ):
                base_flags += ["--disable", feature]
            base_flags += ["-c", 'web_search="disabled"']
            for server_name in self._external_mcp_server_names or ():
                transport_type = None
                if native_hook_receipt is not None:
                    transport_type = self._external_mcp_server_transport_types.get(server_name)
                    if transport_type not in {"stdio", "streamable_http"}:
                        raise RuntimeError("configured MCP transport cannot be safely isolated")
                base_flags += ["-c", disabled_mcp_override(server_name, transport_type=transport_type)]
            command_value = json.dumps(str(descriptor["command"]), ensure_ascii=False)
            args_value = json.dumps(list(descriptor["args"]), ensure_ascii=False)
            cwd_value = json.dumps(str(descriptor["cwd"]), ensure_ascii=False)
            server_name = str(descriptor["name"])
            mcp_value = (
                f"mcp_servers.{server_name}={{command={command_value},"
                f"args={args_value},cwd={cwd_value},enabled=true,required=true}}"
            )
            base_flags += [
                "-c",
                mcp_value,
            ]

        if native_hook_receipt is not None:
            from orchestrator.codex_native_hooks import hook_overrides
            base_flags += hook_overrides(receipt_path=native_hook_receipt)
        else:
            base_flags += ["--disable", "hooks"]

        if self._session_mode and self._session_id:
            # Resume existing session — access root already set in session, no --add-dir needed
            cmd = [self.cmd_base, "exec", "resume", self._session_id] + base_flags
        else:
            # First turn: start a new persistent session (no --ephemeral) and
            # bind every active Workzone as an exact writable directory.
            add_dir_flags: list[str] = []
            for directory in self.effective_add_dirs:
                add_dir_flags.extend(["--add-dir", str(directory)])
            cmd = [self.cmd_base, "exec", *add_dir_flags] + base_flags

        audit = getattr(getattr(self, "tool_registry", None), "audit_context", None) or {}
        if audit.get("request_source") == "browser:native-cli" and not descriptor:
            cmd.insert(1, "--search")
        cmd += ["--", prompt_arg]
        return cmd

    def _extract_response_text(self, output_path: Path, fallback: str = "") -> str:
        response = ""
        if output_path.exists():
            response = output_path.read_text(encoding="utf-8").strip()
            output_path.unlink(missing_ok=True)

        if response:
            return response
        return str(fallback or "").strip()

    def _question_store(self):
        """Return the authoritative Store for this process, not a per-turn copy.

        A Store rebuilt for every turn starts with no schema-ready marker, so the
        same DDL transaction was replayed per turn and could fail on a writer
        that the runtime would have waited for.  The runtime-bound Store already
        exists (``ensure_store``); reusing it keeps one setup per process and
        reads the same database the Run identity check needs.
        """
        from orchestrator.session_store import SessionStore
        runtime = getattr(self.config, "_hashi_runtime", None)
        if runtime is not None:
            from orchestrator import runtime_session
            return runtime_session.ensure_store(runtime)
        return SessionStore.from_global_config(self.global_config)

    def _run_question_service(self, request_id):
        """Interactive transport is only meaningful for a canonical, active PAO Run.

        Provider-only callers retain exec semantics. Questions cannot be attached
        to an invented Session or to a different Agent's task.
        """
        if not self._hashi_mcp_enabled:
            return None
        from orchestrator.session_store import SessionNotFound
        from orchestrator.run_questions import RunQuestions
        store = self._question_store()
        try:
            run = store.get_run_by_request(request_id)
        except SessionNotFound:
            return None
        if run['agent_id'] != str(self.config.name).lower() or run['state'] != 'running':
            raise ValueError('Codex question Run scope is not active')
        return RunQuestions(store)

    def _question_channel_cache(self) -> dict[str, dict]:
        cache = getattr(self, "_question_channels", None)
        if cache is None:
            cache = {}
            self._question_channels = cache
            self._question_channel_lock = threading.Lock()
        return cache

    def _take_question_channel(self, request_id):
        key = str(request_id or "")
        cache = self._question_channel_cache()
        lock = getattr(self, "_question_channel_lock", None)
        if lock is None:
            return cache.pop(key, None) if key else None
        with lock:
            return cache.pop(key, None) if key else None

    def reserve_question_channel(self, request_id):
        """Resolve one turn's question capability before its Gateway is written.

        The request-scoped HASHI Gateway is built before the provider starts, so
        a turn that must run without interactive questions has to be known then:
        its tool list must not offer ask_user/get_user_answer at all.
        """
        key = str(request_id or "")
        cache = self._question_channel_cache()
        lock = getattr(self, "_question_channel_lock", None)
        cached = None
        if key:
            cached = cache.get(key) if lock is None else None
            if lock is not None:
                with lock:
                    cached = cache.get(key)
        return cached if cached is not None else self._probe_question_channel(key)

    def _probe_question_channel(self, request_id):
        """Probe the question database once; never let the probe kill the turn."""
        from orchestrator.frontend_database import DatabaseWorkBusy
        from orchestrator.run_questions import prepare_schema_in_background
        key = str(request_id or "")
        try:
            state = {"service": self._run_question_service(key),
                     "degradation": None, "error": None}
        except DatabaseWorkBusy as exc:
            # A busy question database costs this turn its question channel and
            # nothing else; the work itself is unaffected.
            self.logger.warning(
                "Codex interactive questions degraded for %s: %s", request_id, exc
            )
            # The one-time migration keeps the Store budget, but only off the
            # request path, so a later turn can ask again.
            try:
                prepare_schema_in_background(self._question_store(), log=self.logger)
            except Exception as setup_exc:  # noqa: BLE001 - degradation is not fatal
                self.logger.warning(
                    "Codex question schema preparation could not start: %s", setup_exc
                )
            state = {
                "service": None,
                "degradation": {
                    "reason": "question_storage_busy",
                    "detail": str(exc) or "question write reservation busy",
                },
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001 - re-raised at the turn's own entry
            # A scope failure is a genuine error, not storage pressure. It is
            # carried, not raised here, so the turn still fails at its own call.
            state = {"service": None, "degradation": None, "error": exc}
        cache = self._question_channel_cache()
        lock = getattr(self, "_question_channel_lock", None)
        if key:
            if lock is None:
                cache[key] = state
            else:
                with lock:
                    if len(cache) > 64:
                        cache.clear()
                    cache[key] = state
        return state

    def _question_service_for_turn(self, request_id):
        """Consume this turn's question decision, or probe it when unprepared.

        Only the write-reservation phase reaches the busy branch: a granted
        reservation never raises DatabaseWorkBusy, so an executed or committed
        effect still surfaces through its own exception unchanged.

        A busy question database must not kill the turn: the work is unaffected
        by the missing question channel, so the turn degrades to the ordinary
        exec path and reports the degradation instead of dying.
        """
        state = self._take_question_channel(request_id)
        if state is None:
            state = self._probe_question_channel(request_id)
        if state.get("error") is not None:
            raise state["error"]
        return state.get("service"), state.get("degradation")

    def _event_log_writer(self) -> CodexEventLogWriter:
        return CodexEventLogWriter(
            self.events_log_path,
            max_bytes=self.events_log_max_bytes,
            backup_count=self.events_log_backup_count,
            max_event_bytes=self.events_log_max_event_bytes,
            logger=self.logger,
        )

    def _error_with_last_message(self, prefix: str, response: str) -> str:
        response = (response or "").strip()
        if not response:
            return prefix
        return f"{prefix}\n\nLast Codex message before exit:\n{response}"

    @classmethod
    def _workspace_preflight_failure(
        cls,
        workspace: Path,
    ) -> tuple[str, str] | None:
        """Inspect only top-level link health before launching Codex.

        The preflight never walks ordinary directories or reads target file
        content.  It follows a top-level link only far enough to stat its
        target, which catches the broken project aliases that otherwise make a
        coding turn fail after tool activity has already begun.
        """

        try:
            with os.scandir(workspace) as entries:
                for index, entry in enumerate(entries):
                    if index >= cls.WORKSPACE_PREFLIGHT_MAX_ENTRIES:
                        return (
                            "CODEX_WORKSPACE_PREFLIGHT_FAILED",
                            "Codex workspace preflight exceeded the bounded "
                            f"top-level entry limit ({cls.WORKSPACE_PREFLIGHT_MAX_ENTRIES}); "
                            "reduce the workspace root entry count before retrying.",
                        )
                    try:
                        linked = entry.is_symlink()
                        if not linked and os.name == "nt":
                            junction_check = getattr(Path(entry.path), "is_junction", None)
                            linked = bool(
                                callable(junction_check) and junction_check()
                            )
                        if not linked:
                            continue
                        entry.stat(follow_symlinks=True)
                    except OSError as exc:
                        return (
                            "CODEX_WORKSPACE_LINK_UNAVAILABLE",
                            "Codex workspace link "
                            f"{entry.name!r} is unavailable ({type(exc).__name__}); "
                            "repair or remove the link before starting this coding session.",
                        )
        except OSError as exc:
            return (
                "CODEX_WORKSPACE_PREFLIGHT_FAILED",
                "Codex workspace preflight could not inspect the configured "
                f"workspace root ({type(exc).__name__}); verify workspace permissions "
                "and availability before retrying.",
            )
        return None

    def _failure_response(
        self,
        failure: CodexFailure,
        *,
        duration_ms: float,
        last_message: str = "",
        tool_item_ids: set[str] | None = None,
        side_effect_item_ids: set[str] | None = None,
        provider_activity_observed: bool = False,
        unobserved_effects_possible: bool = False,
        completion_without_content: bool = False,
        process_exit_code: int | None = None,
        last_tool: Mapping[str, object] | None = None,
    ) -> BackendResponse:
        tool_ids = set(tool_item_ids or ())
        side_effect_ids = set(side_effect_item_ids or ())
        stream_metadata: dict[str, object] = {
            "provider_failure_description": failure.description,
            "provider_activity_observed": bool(
                provider_activity_observed or tool_ids or last_message
            ),
            "codex_tool_item_ids": sorted(tool_ids),
            "codex_side_effect_item_ids": sorted(side_effect_ids),
        }
        if completion_without_content:
            # The CLI finished an authoritative turn without assistant text.
            # Whether that is acceptable depends on the request: a one-way
            # HChat notice asked for exactly this.  Record the fact and let the
            # runtime decide, instead of inventing an upstream 502 here.
            stream_metadata["completion_without_content"] = True
        if process_exit_code is not None:
            stream_metadata["codex_process_exit_code"] = int(process_exit_code)
        if last_tool:
            stream_metadata["codex_last_tool"] = dict(last_tool)
        return BackendResponse(
            text="",
            duration_ms=duration_ms,
            error=self._error_with_last_message(failure.message, last_message),
            is_success=False,
            usage=self._last_usage,
            tool_call_count=len(tool_ids),
            error_code=failure.code,
            error_retryable=failure.retryable,
            http_status=failure.http_status,
            provider_request_id=failure.provider_request_id,
            retry_after_s=failure.retry_after_s,
            side_effects_possible=bool(side_effect_ids or unobserved_effects_possible),
            stream_metadata=stream_metadata,
        )

    async def generate_response(
        self, prompt: str, request_id: str, is_retry: bool = False, silent: bool = False,
        on_stream_event: StreamCallback = None,
        reasoning_effort: str | None = None,
        request_content: Mapping | None = None,
    ) -> BackendResponse:
        async with self._request_lock:
            return await self._generate_response(
                prompt,
                request_id,
                is_retry=is_retry,
                silent=silent,
                on_stream_event=on_stream_event,
                reasoning_effort=reasoning_effort,
                request_content=request_content,
            )

    async def _generate_response(
        self, prompt: str, request_id: str, is_retry: bool = False, silent: bool = False,
        on_stream_event: StreamCallback = None,
        reasoning_effort: str | None = None,
        request_content: Mapping | None = None,
    ) -> BackendResponse:
        # Reset per-request usage tracking
        self._last_usage = None
        self._last_cumulative_usage = None
        interactive = None

        try:
            normalized_request_content = normalize_request_content(request_content)
        except MultimodalContractError as exc:
            return BackendResponse(
                text="",
                duration_ms=0,
                error=str(exc),
                is_success=False,
                error_code=exc.code,
                error_retryable=False,
                stream_metadata={"attachment_id": exc.attachment_id or None},
            )
        media_routing: tuple[dict, ...] = ()
        native_image_paths: tuple[Path, ...] = ()
        native_image_refs: tuple[str, ...] = ()
        local_fallback_descriptors: tuple[str, ...] = ()

        def with_media_metadata(response: BackendResponse) -> BackendResponse:
            if interactive is not None:
                response.stream_metadata = {**dict(response.stream_metadata or {}),
                    'codex_transport': 'app-server', 'native_shell': 'disabled_managed_gateway_only'}
            if media_routing:
                metadata = dict(response.stream_metadata or {})
                metadata["multimodal_routing"] = list(media_routing)
                response.stream_metadata = metadata
            return response

        if request_content_has_media(normalized_request_content):
            capability = self.resolve_input_capability()
            try:
                resolved_paths = validate_authorized_media_references(
                    normalized_request_content,
                    authorized_roots=self.authorized_media_roots(),
                )
            except MultimodalContractError as exc:
                return BackendResponse(
                    text="",
                    duration_ms=0,
                    error=str(exc),
                    is_success=False,
                    error_code=exc.code,
                    error_retryable=False,
                    stream_metadata={"attachment_id": exc.attachment_id or None},
                )
            decisions = route_request_content(
                normalized_request_content,
                capability,
                # Codex's established local CLI path can read ordinary
                # documents named in the prompt.  This compatibility signal is
                # intentionally limited to documents and does not grant native
                # audio/video understanding.
                fallback_modalities={"document"},
                transport_preferences={"image": ("local_path",)},
            )
            media_routing = routing_decisions_payload(decisions)
            unsupported = [item for item in decisions if item.route == "unsupported"]
            if unsupported:
                first = unsupported[0]
                return with_media_metadata(
                    BackendResponse(
                        text="",
                        duration_ms=0,
                        error=(
                            f"{capability.provider}/{capability.model} cannot consume "
                            f"{first.modality} attachment {first.attachment_id!r}"
                        ),
                        is_success=False,
                        error_code=media_failure_code(first.reason),
                        error_retryable=False,
                        stream_metadata={"attachment_id": first.attachment_id},
                    )
                )
            native_image_paths = tuple(
                resolved_paths[item.attachment_id]
                for item in decisions
                if item.route == "native" and item.modality == "image"
            )
            native_ids = {
                item.attachment_id
                for item in decisions
                if item.route == "native" and item.modality == "image"
            }
            native_image_refs = tuple(
                str(part.get("local_ref") or "")
                for part in normalized_request_content["parts"]
                if part.get("type") == "media"
                and str(part.get("attachment_id") or "") in native_ids
                and str(part.get("local_ref") or "")
            )
            fallback_ids = {
                item.attachment_id
                for item in decisions
                if item.route == "local_fallback"
            }
            local_fallback_descriptors = tuple(
                local_fallback_attachment_text(part)
                for part in normalized_request_content["parts"]
                if part.get("type") == "media"
                and str(part.get("attachment_id") or "") in fallback_ids
            )
            if any(
                item.route == "native" and item.modality != "image"
                for item in decisions
            ):
                first = next(
                    item
                    for item in decisions
                    if item.route == "native" and item.modality != "image"
                )
                return with_media_metadata(
                    BackendResponse(
                        text="",
                        duration_ms=0,
                        error=(
                            "Codex CLI has no registered native command transport for "
                            f"{first.modality} attachment {first.attachment_id!r}"
                        ),
                        is_success=False,
                        error_code="MEDIA_TRANSPORT_UNSUPPORTED",
                        error_retryable=False,
                        stream_metadata={"attachment_id": first.attachment_id},
                    )
                )

        started = time.perf_counter()
        if (
            self._hashi_mcp_enabled
            and current_hashi_mcp_invocation(self) is None
        ):
            return with_media_metadata(
                BackendResponse(
                    text="",
                    duration_ms=round((time.perf_counter() - started) * 1000, 2),
                    error=(
                        "Codex Fixed Tool Gateway is unavailable because its "
                        "request-scoped invocation is missing."
                    ),
                    is_success=False,
                    error_code="CODEX_TOOL_GATEWAY_UNAVAILABLE",
                    error_retryable=False,
                    side_effects_possible=False,
                    stream_metadata={"provider_activity_observed": False},
                )
            )

        workspace_preflight = self._workspace_preflight_failure(
            self.effective_workdir
        )
        if workspace_preflight is not None:
            error_code, error_message = workspace_preflight
            return with_media_metadata(
                BackendResponse(
                    text="",
                    duration_ms=round((time.perf_counter() - started) * 1000, 2),
                    error=error_message,
                    is_success=False,
                    error_code=error_code,
                    error_retryable=False,
                    side_effects_possible=False,
                    stream_metadata={"provider_activity_observed": False},
                )
            )
        output_path = self.config.workspace_dir / f".codex_last_{request_id}.txt"
        if output_path.exists():
            output_path.unlink()

        # Prompt size selects a transport, never a content ceiling. Long input
        # is streamed over stdin unchanged on Linux and Windows.
        prompt_for_codex = str(prompt or "")
        for local_ref in native_image_refs:
            replacement = "[image supplied through Codex native attachment input]"
            prompt_for_codex = prompt_for_codex.replace(local_ref, replacement)
            # JSON receipts escape Windows separators.  Scrub that spelling as
            # well so the model cannot take a second local-tool route merely
            # because the same native image path appeared in context.
            escaped_ref = json.dumps(local_ref, ensure_ascii=False)[1:-1]
            if escaped_ref != local_ref:
                prompt_for_codex = prompt_for_codex.replace(
                    escaped_ref,
                    replacement,
                )
        if local_fallback_descriptors:
            prompt_for_codex = "\n\n".join(
                [prompt_for_codex, *local_fallback_descriptors]
            )
        built_prompt = self._sanitize_for_codex(prompt_for_codex)
        stdin_data = None
        prompt_arg = built_prompt
        if self._should_use_stdin_transport(built_prompt):
            prompt_arg = "-"
            stdin_data = built_prompt.encode("utf-8")
            self.logger.info(
                f"Prompt for {request_id} requires stdin transport; sending full prompt via stdin."
            )

        if self._hashi_mcp_enabled:
            try:
                # Refresh for every invocation so an MCP server added after
                # adapter initialization cannot escape the request boundary.
                self._external_mcp_server_names = await self._discover_mcp_servers()
            except Exception as exc:
                return with_media_metadata(
                    BackendResponse(
                        text="",
                        duration_ms=round((time.perf_counter() - started) * 1000, 2),
                        error=(
                            "Codex Fixed Tool Gateway isolation is unavailable because "
                            f"configured MCP servers could not be inventoried: {exc}"
                        ),
                        is_success=False,
                    )
                )

        native_hook_receipt = None
        if self._native_hook_supported:
            from orchestrator.request_diagnostics import safe_request_id
            native_hook_receipt = self.config.workspace_dir / "backend_state" / "native_shell_guard" / (safe_request_id(request_id) + ".json")
            native_hook_receipt.unlink(missing_ok=True)
        cmd = self._build_cmd(
            prompt_arg,
            output_path,
            reasoning_effort=reasoning_effort,
            image_paths=native_image_paths,
            native_hook_receipt=native_hook_receipt,
        )
        # The question database is never touched on the event loop: a busy
        # writer must cost this turn its question channel, not stall it.
        question_service, question_degradation = await asyncio.to_thread(
            self._question_service_for_turn, request_id
        )
        if question_service is not None:
            from adapters.codex_interactive import InteractiveTurn, app_server_command
            interactive = InteractiveTurn(self, question_service, request_id, built_prompt, native_image_paths)
            cmd = app_server_command(cmd)
            # app-server has no invocation-scoped hook trust. Native shell is
            # disabled there; the managed Gateway enforces process protection.
            native_hook_receipt = None
            stdin_data = None
        session_mode = "resume" if self._session_id else "new"
        resumed_thread_id = self._session_id if self._session_mode else None
        logged_usage_baseline = None
        if resumed_thread_id:
            try:
                if not self._usage_checkpoints.has_snapshot(resumed_thread_id):
                    # The existing bounded event log can seed a thread that
                    # predates this checkpoint store.  Read it before writing
                    # the current turn's events to avoid self-subtraction.
                    logged_usage_baseline = last_logged_usage(
                        self.events_log_path,
                        resumed_thread_id,
                        backup_count=self.events_log_backup_count,
                    )
            except (OSError, sqlite3.Error) as exc:
                self.logger.warning(
                    "Codex usage baseline unavailable for %s: %s: %s",
                    request_id, type(exc).__name__, exc,
                )
        effective_workdir = self.effective_workdir
        proc = None
        stdout_task: asyncio.Task | None = None
        stderr_task: asyncio.Task | None = None
        event_log: CodexEventLogWriter | None = None
        stderr_buffer = bytearray()
        stdout_line_count = 0
        pending_agent_message: dict | None = None
        captured_thread_id: str | None = None
        last_agent_message = ""
        last_error_event: Mapping | None = None
        terminal_failure: CodexFailure | None = None
        terminal_event_type: str | None = None
        terminal_event_at: float | None = None
        terminal_event_seen = asyncio.Event()
        forced_terminal = False
        tool_item_ids: set[str] = set()
        side_effect_item_ids: set[str] = set()
        provider_activity_observed = False
        last_tool_receipt: dict[str, object] | None = None

        try:
            try:
                event_log = self._event_log_writer()
                event_log.__enter__()
            except Exception as log_exc:
                if event_log is not None:
                    try:
                        event_log.close()
                    except OSError as close_exc:
                        self.logger.warning(
                            "Codex event log cleanup after open failure also failed "
                            "for %s: %s",
                            request_id,
                            close_exc,
                        )
                event_log = None
                self.logger.error(
                    "Codex event log unavailable for %s: %s: %s",
                    request_id,
                    type(log_exc).__name__,
                    log_exc,
                )
            self.logger.info(
                f"Launching Codex request {request_id} "
                f"(session={session_mode}, session_id={self._session_id or 'none'}, "
                f"retry={is_retry}, stdin={stdin_data is not None}, "
                f"prompt_len={len(built_prompt)}, cwd={effective_workdir})"
            )
            invocation = resolve_argv_invocation(cmd)
            self.current_proc = await asyncio.create_subprocess_exec(
                *invocation.argv,
                stdin=asyncio.subprocess.PIPE if stdin_data is not None or interactive is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
                cwd=str(effective_workdir),
                **process_group_kwargs(),
            )
            # Capture local ref to avoid race with shutdown() nulling self.current_proc
            proc = self.current_proc
            self.logger.info(
                f"Codex subprocess started for {request_id} "
                f"(pid={proc.pid}, argv_count={len(cmd)}, "
                f"prompt_transport={'stdin' if stdin_data is not None else 'argv'})"
            )
            self._touch_activity()  # mark process launch as initial activity
            timeout_kind: str | None = None

            async def _read_stdout():
                nonlocal event_log
                nonlocal last_agent_message
                nonlocal last_error_event
                nonlocal pending_agent_message
                nonlocal captured_thread_id
                nonlocal provider_activity_observed
                nonlocal stdout_line_count
                nonlocal terminal_event_at
                nonlocal terminal_event_type
                nonlocal terminal_failure
                nonlocal last_tool_receipt
                lines = (interactive.lines(proc, self._request_reasoning_effort(reasoning_effort=reasoning_effort))
                         if interactive is not None else iter_stream_lines(proc.stdout))
                async for line in lines:
                    self._touch_activity()
                    decoded = line.decode(errors="replace")
                    stdout_line_count += 1
                    if event_log is not None:
                        try:
                            event_log.append(decoded)
                        except Exception as log_exc:
                            self.logger.error(
                                "Codex event log write failed for %s: %s: %s",
                                request_id,
                                type(log_exc).__name__,
                                log_exc,
                            )
                            event_log.close()
                            event_log = None
                    try:
                        event = json.loads(decoded)
                    except json.JSONDecodeError:
                        event = None
                    if isinstance(event, Mapping):
                        event_type = str(event.get("type") or "")
                        if (
                            captured_thread_id is None
                            and event_type == "thread.started"
                            and event.get("thread_id")
                        ):
                            captured_thread_id = str(event["thread_id"])
                        item = event.get("item")
                        if isinstance(item, Mapping):
                            item_type = str(item.get("type") or "")
                            item_id = str(item.get("id") or "").strip()
                            if not item_id:
                                item_id = f"line-{stdout_line_count}:{item_type}"
                            if item_type == "agent_message" and item.get("text"):
                                last_agent_message = str(item.get("text") or "").strip()
                                provider_activity_observed = True
                            tool_item = (
                                item_type in _CODEX_TOOL_ITEM_TYPES
                                or item_type.endswith("_tool_call")
                            )
                            side_effect_item = (
                                item_type in _CODEX_SIDE_EFFECT_ITEM_TYPES
                                or (
                                    item_type.endswith("_tool_call")
                                    and item_type != "web_search"
                                )
                            )
                            if (
                                event_type in {"item.started", "item.completed"}
                                and tool_item
                            ):
                                tool_item_ids.add(item_id)
                                provider_activity_observed = True
                                raw_command = item.get("command")
                                if raw_command in (None, ""):
                                    command_text = ""
                                elif isinstance(raw_command, str):
                                    command_text = raw_command
                                else:
                                    command_text = json.dumps(
                                        raw_command,
                                        ensure_ascii=False,
                                        sort_keys=True,
                                        separators=(",", ":"),
                                    )
                                last_tool_receipt = {
                                    "event_type": event_type,
                                    "item_id": item_id,
                                    "item_type": item_type,
                                    "status": str(item.get("status") or ""),
                                    "exit_code": item.get("exit_code"),
                                    "command_sha256": (
                                        hashlib.sha256(
                                            command_text.encode(
                                                "utf-8", errors="replace"
                                            )
                                        ).hexdigest()
                                        if command_text
                                        else None
                                    ),
                                    "command_chars": len(command_text),
                                }
                            if (
                                event_type in {"item.started", "item.completed"}
                                and side_effect_item
                            ):
                                side_effect_item_ids.add(item_id)
                            item_error = str(item.get("message") or "").casefold()
                            if (
                                item_type == "error"
                                and "dropped" in item_error
                                and "event" in item_error
                            ):
                                # A dropped provider event can hide a command or
                                # file mutation.  Record conservative evidence so
                                # no recovery layer blindly replays the turn.
                                side_effect_item_ids.add(f"event-gap:{item_id}")
                                provider_activity_observed = True
                        if event_type == "error":
                            last_error_event = event
                        elif event_type == "turn.completed":
                            terminal_event_type = event_type
                            terminal_event_at = time.perf_counter()
                            terminal_event_seen.set()
                        elif event_type == "turn.failed":
                            terminal_event_type = event_type
                            terminal_event_at = time.perf_counter()
                            terminal_failure = parse_codex_failure(event)
                            terminal_event_seen.set()
                    pending_agent_message = self._parse_codex_event(
                        decoded,
                        on_stream_event,
                        pending_agent_message=pending_agent_message,
                    )

            stdout_task = asyncio.create_task(_read_stdout())

            async def _read_stderr():
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        break
                    self._touch_activity()
                    stderr_buffer.extend(chunk)
                    overflow = len(stderr_buffer) - self.MAX_STDERR_CAPTURE_BYTES
                    if overflow > 0:
                        del stderr_buffer[:overflow]

            stderr_task = asyncio.create_task(_read_stderr())
            self._active_read_tasks = [stdout_task, stderr_task]
            if stdin_data is not None and proc.stdin is not None:
                proc.stdin.write(stdin_data)
                await proc.stdin.drain()
                proc.stdin.close()

            while timeout_kind is None:
                pending_readers = [
                    task
                    for task in (stdout_task, stderr_task)
                    if not task.done()
                ]
                if proc.returncode is not None and not pending_readers:
                    break

                now_perf = time.perf_counter()
                idle_for = self._last_activity_age()
                if idle_for >= self.IDLE_TIMEOUT_SEC:
                    timeout_kind = "idle"
                    break
                wait_slice = min(
                    5.0,
                    max(0.1, self.IDLE_TIMEOUT_SEC - idle_for),
                )
                if terminal_event_at is not None:
                    remaining_turn = (
                        terminal_event_at + self.POST_TURN_COMPLETION_GRACE_SEC
                    ) - now_perf
                    if remaining_turn <= 0:
                        forced_terminal = True
                        break
                    wait_slice = min(wait_slice, max(0.1, remaining_turn))
                if proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=wait_slice)
                    except asyncio.TimeoutError:
                        continue
                else:
                    terminal_wait_task: asyncio.Task | None = None
                    waiters = set(pending_readers)
                    if terminal_event_at is None:
                        terminal_wait_task = asyncio.create_task(
                            terminal_event_seen.wait()
                        )
                        waiters.add(terminal_wait_task)
                    try:
                        await asyncio.wait(
                            waiters,
                            timeout=wait_slice,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if (
                            terminal_wait_task is not None
                            and not terminal_wait_task.done()
                        ):
                            terminal_wait_task.cancel()
                            await asyncio.gather(
                                terminal_wait_task,
                                return_exceptions=True,
                            )

            if timeout_kind is not None:
                duration_ms = round((time.perf_counter() - started) * 1000, 2)
                diagnostic = self._timeout_diagnostic(
                    timeout_kind,
                    started_monotonic=started,
                )
                self.logger.error(
                    f"Codex request {request_id} {timeout_kind}-timed out "
                    f"(pid={proc.pid}, duration_ms={duration_ms}, {diagnostic})"
                )
                await self.force_kill_process_tree(
                    proc, logger=self.logger,
                    reason=f"{timeout_kind}-timeout:{request_id}",
                )
                await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                self._active_read_tasks = []
                response = self._extract_response_text(
                    output_path,
                    last_agent_message,
                )
                error_text = (
                    f"Codex CLI was idle for {self.IDLE_TIMEOUT_SEC}s with no output "
                    "and timed out."
                )
                failure = parse_codex_failure(
                    fallback_message=error_text,
                )
                return with_media_metadata(
                    self._failure_response(
                        failure,
                        duration_ms=duration_ms,
                        last_message=response,
                        tool_item_ids=tool_item_ids,
                        side_effect_item_ids=side_effect_item_ids,
                        provider_activity_observed=provider_activity_observed,
                    )
                )

            if forced_terminal:
                terminal_label = terminal_event_type or "terminal event"
                if proc.returncode is None:
                    self.logger.warning(
                        f"Codex request {request_id} produced {terminal_label} but the subprocess "
                        f"did not exit within {self.POST_TURN_COMPLETION_GRACE_SEC}s; forcing shutdown."
                    )
                    await self.force_kill_process_tree(
                        proc,
                        logger=self.logger,
                        reason=f"{terminal_label.replace('.', '-')}-grace-expired:{request_id}",
                    )
                else:
                    self.logger.warning(
                        f"Codex request {request_id} produced {terminal_label} and exited, but its "
                        f"output pipes did not close within {self.POST_TURN_COMPLETION_GRACE_SEC}s; "
                        "stopping the lingering readers."
                    )
                lingering_readers = [
                    task
                    for task in (stdout_task, stderr_task)
                    if not task.done()
                ]
                for task in lingering_readers:
                    task.cancel()
                if lingering_readers:
                    await asyncio.gather(
                        *lingering_readers,
                        return_exceptions=True,
                    )

            read_results = await asyncio.gather(
                stdout_task,
                stderr_task,
                return_exceptions=True,
            )
            for reader_name, result in zip(("stdout", "stderr"), read_results):
                if isinstance(result, Exception):
                    self.logger.error(
                        "Codex %s reader failed for %s: %s: %s",
                        reader_name,
                        request_id,
                        type(result).__name__,
                        result,
                    )
            self._active_read_tasks = []
            if proc.returncode is None:
                await proc.wait()
            await self._drain_stream_event_tasks()
            returncode = proc.returncode
            duration_ms = round((time.perf_counter() - started) * 1000, 2)

            self.logger.info(
                f"Codex request {request_id} exited "
                f"(returncode={returncode}, duration_ms={duration_ms}, "
                f"stdout_lines={stdout_line_count}, stderr_bytes={len(stderr_buffer)}, "
                f"terminal={terminal_event_type or 'none'}, tools={len(tool_item_ids)}, "
                f"side_effects={bool(side_effect_item_ids)})"
            )

            response = self._extract_response_text(
                output_path,
                last_agent_message,
            )

            # A thread can be created before a provider failure.  Preserve it
            # for transient failures so a retry continues the same turn.  A
            # context-capacity rejection is the exception: resuming the full
            # provider thread would simply replay the same oversized history.
            if (
                self._session_mode
                and captured_thread_id
                and captured_thread_id != self._session_id
            ):
                self.logger.info(
                    f"Codex session established: {captured_thread_id} "
                    f"(was: {self._session_id or 'none'})"
                )
                self._session_id = captured_thread_id
            elif not self._session_mode:
                self._session_id = None

            if terminal_event_type == "turn.completed" and self._last_cumulative_usage:
                usage_thread_id = captured_thread_id or resumed_thread_id
                if usage_thread_id:
                    try:
                        self._last_usage = self._usage_checkpoints.record_turn(
                            usage_thread_id,
                            self._last_cumulative_usage,
                            new_thread=usage_thread_id != resumed_thread_id,
                            logged_baseline=(
                                logged_usage_baseline
                                if usage_thread_id == resumed_thread_id else None
                            ),
                        )
                    except (OSError, sqlite3.Error, ValueError) as exc:
                        self.logger.error(
                            "Codex turn usage could not be normalized for %s: %s: %s",
                            request_id, type(exc).__name__, exc,
                        )
                if self._last_usage is None:
                    self.logger.warning(
                        "Codex turn usage for %s has no safe cumulative baseline; "
                        "using estimated usage instead of charging prior turns",
                        request_id,
                    )

            if native_hook_receipt is not None and terminal_event_type == "turn.completed":
                try:
                    loaded = json.loads(native_hook_receipt.read_text(encoding="utf-8"))
                    guard_loaded = loaded.get("type") == "hashi.native-shell-guard" and loaded.get("version") == 1 and loaded.get("loaded") is True
                except (OSError, ValueError, AttributeError):
                    guard_loaded = False
                if not guard_loaded:
                    return with_media_metadata(BackendResponse(
                        text="", duration_ms=round((time.perf_counter() - started) * 1000, 2), is_success=False,
                        error="Codex native process protection did not load; the result cannot be accepted. Check completed operations before repeating this request.",
                        error_code="CODEX_NATIVE_GUARD_UNAVAILABLE", error_retryable=False,
                        tool_call_count=len(tool_item_ids), side_effects_possible=bool(side_effect_item_ids),
                        stream_metadata={"native_process_guard":{"loaded":False}, "provider_activity_observed":provider_activity_observed},
                    ))

            if terminal_failure is not None:
                if (
                    terminal_failure.code == "CONTEXT_CAPACITY_REJECTED"
                    and self._session_mode
                    and self._session_id is not None
                ):
                    rejected_session = self._session_id
                    self._session_id = None
                    self.logger.warning(
                        "Cleared Codex session %s after context-capacity rejection "
                        "for %s; the typed recovery retry will start a new thread.",
                        rejected_session,
                        request_id,
                    )
                self.logger.error(
                    "Codex request %s failed code=%s retryable=%s status=%s "
                    "provider_request_id=%s tools=%s side_effects=%s",
                    request_id,
                    terminal_failure.code,
                    terminal_failure.retryable,
                    terminal_failure.http_status,
                    terminal_failure.provider_request_id or "none",
                    len(tool_item_ids),
                    bool(side_effect_item_ids),
                )
                return with_media_metadata(
                    self._failure_response(
                        terminal_failure,
                        duration_ms=duration_ms,
                        last_message=response,
                        tool_item_ids=tool_item_ids,
                        side_effect_item_ids=side_effect_item_ids,
                        provider_activity_observed=provider_activity_observed,
                    )
                )

            if returncode != 0 and terminal_event_type != "turn.completed":
                err_msg = stderr_buffer.decode(errors="replace").strip()
                failure = parse_codex_failure(
                    last_error_event,
                    fallback_message=err_msg,
                )
                if failure.code == "PROVIDER_UNKNOWN":
                    diagnostic = (
                        f" Diagnostic stderr: {err_msg[:500]}" if err_msg else ""
                    )
                    failure = CodexFailure(
                        message=(
                            "Codex CLI exited before reporting a completed or failed "
                            f"turn (exit code {returncode}). The outcome of any "
                            "unreported actions is unknown; inspect request "
                            f"diagnostics before retrying.{diagnostic}"
                        ),
                        code="CODEX_PROCESS_EXIT_UNCONFIRMED",
                        retryable=False,
                        description=(
                            "The Codex subprocess exited without a terminal JSONL "
                            "turn event; side effects cannot be ruled out."
                        ),
                    )
                self.logger.error(
                    "Codex request %s exited non-zero without turn.failed "
                    "code=%s retryable=%s returncode=%s tools=%s side_effects=%s",
                    request_id,
                    failure.code,
                    failure.retryable,
                    returncode,
                    len(tool_item_ids),
                    bool(side_effect_item_ids),
                )
                return with_media_metadata(
                    self._failure_response(
                        failure,
                        duration_ms=duration_ms,
                        last_message=response,
                        tool_item_ids=tool_item_ids,
                        side_effect_item_ids=side_effect_item_ids,
                        provider_activity_observed=provider_activity_observed,
                        unobserved_effects_possible=True,
                        process_exit_code=returncode,
                        last_tool=last_tool_receipt,
                    )
                )
            if returncode != 0 and terminal_event_type == "turn.completed":
                self.logger.warning(
                    "Codex request %s completed authoritatively before subprocess "
                    "exit returncode=%s; accepting the completed turn.",
                    request_id,
                    returncode,
                )

            if not response:
                # An authoritative turn that raised no error event and produced
                # no text is what a one-way notice looks like in practice: the
                # CLI completed and the model was told not to answer.  Mark it
                # so the runtime can settle it as silence, and keep the failure
                # for every other empty completion.
                completion_without_content = (
                    last_error_event is None
                    and terminal_event_type == "turn.completed"
                )
                failure = (
                    parse_codex_failure(last_error_event)
                    if last_error_event is not None
                    else CodexFailure(
                        message=(
                            "Codex CLI completed without a final assistant message."
                        ),
                        code="PROVIDER_EMPTY_RESPONSE",
                        retryable=True,
                        # An authoritative completion is not an
                        # upstream HTTP error: only a real error
                        # event may report a status, so a silent
                        # one-way completion records none.
                        http_status=(
                            None if completion_without_content else 502
                        ),
                        description=(
                            "Codex completed without deliverable assistant content."
                        ),
                    )
                )
                return with_media_metadata(
                    self._failure_response(
                        failure,
                        duration_ms=duration_ms,
                        tool_item_ids=tool_item_ids,
                        side_effect_item_ids=side_effect_item_ids,
                        provider_activity_observed=provider_activity_observed,
                        completion_without_content=completion_without_content,
                    )
                )

            stream_metadata = {
                "provider_activity_observed": bool(
                    provider_activity_observed or tool_item_ids
                ),
                "codex_tool_item_ids": sorted(tool_item_ids),
                "codex_side_effect_item_ids": sorted(side_effect_item_ids),
            }
            answer = response
            if question_degradation is not None:
                # Receipts must show the controlled degradation; a turn that
                # ran without questions is not a silent success.
                stream_metadata["question_service_degraded"] = dict(
                    question_degradation
                )
                answer = (
                    answer + "\n\n" + CODEX_QUESTION_DEGRADED_NOTE
                    if str(answer or "").strip()
                    else CODEX_QUESTION_DEGRADED_NOTE
                )
            return with_media_metadata(
                BackendResponse(
                    text=answer,
                    duration_ms=duration_ms,
                    is_success=True,
                    usage=self._last_usage,
                    tool_call_count=len(tool_item_ids),
                    side_effects_possible=bool(side_effect_item_ids),
                    stream_metadata=stream_metadata,
                )
            )

        except asyncio.CancelledError:
            self.logger.warning(f"Generation cancelled for {request_id}")
            if proc is not None and proc.returncode is None:
                await self.force_kill_process_tree(
                    proc,
                    logger=self.logger,
                    reason=f"cancelled:{request_id}",
                )
            raise
        except Exception as e:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            self.logger.exception(
                "Unexpected Codex adapter failure for %s after %sms",
                request_id,
                duration_ms,
            )
            if proc is not None and proc.returncode is None:
                await self.force_kill_process_tree(
                    proc,
                    logger=self.logger,
                    reason=f"adapter-exception:{request_id}",
                )
            failure = parse_codex_failure(fallback_message=str(e))
            return with_media_metadata(
                self._failure_response(
                    failure,
                    duration_ms=duration_ms,
                    last_message=last_agent_message,
                    tool_item_ids=tool_item_ids,
                    side_effect_item_ids=side_effect_item_ids,
                    provider_activity_observed=provider_activity_observed,
                )
            )
        finally:
            if proc is not None and proc.returncode is None:
                self.logger.error(
                    "Codex process still running during final cleanup for %s; "
                    "forcing shutdown.",
                    request_id,
                )
                await self.force_kill_process_tree(
                    proc,
                    logger=self.logger,
                    reason=f"final-cleanup:{request_id}",
                )
            readers = [
                task
                for task in (stdout_task, stderr_task)
                if task is not None and not task.done()
            ]
            for task in readers:
                task.cancel()
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)
            if self.current_proc is proc:
                self.current_proc = None
            self._active_read_tasks = []
            if event_log is not None:
                try:
                    event_log.close()
                except OSError as close_exc:
                    self.logger.warning(
                        "Codex event log close failed for %s: %s",
                        request_id,
                        close_exc,
                    )
            try:
                output_path.unlink(missing_ok=True)
            except OSError as unlink_exc:
                self.logger.warning(
                    "Codex output cleanup failed for %s: %s",
                    request_id,
                    unlink_exc,
                )

    async def shutdown(self):
        if self.current_proc:
            await self.force_kill_process_tree(
                self.current_proc,
                logger=self.logger,
                reason="backend_shutdown",
            )
            self.current_proc = None
        for proc in list(self._external_tool_processes):
            await self.force_kill_process_tree(
                proc,
                logger=self.logger,
                reason="backend_shutdown_external_tool_bridge",
            )
            self._external_tool_processes.discard(proc)
        for task in self._active_read_tasks:
            if not task.done():
                task.cancel()
        self._active_read_tasks = []
# HASHI-Fingerprint: hfp_f275565037e04f9ba13b53c9a5c3787c
