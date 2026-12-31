from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from adapters.base import BaseBackend, BackendCapabilities, BackendResponse
from adapters.stream_io import iter_stream_lines
from adapters.stream_events import (
    KIND_ERROR,
    KIND_FILE_READ,
    KIND_FILE_EDIT,
    KIND_PROGRESS,
    KIND_SHELL_EXEC,
    KIND_TEXT_DELTA,
    KIND_THINKING,
    KIND_TOOL_END,
    KIND_TOOL_START,
    StreamCallback,
    StreamEvent,
)
from orchestrator.process_execution import (
    process_group_kwargs,
    resolve_argv_invocation,
)


class GrokCLIAdapter(BaseBackend):
    MAX_PROMPT_ARG_CHARS = 24000
    DEFAULT_IDLE_TIMEOUT_SEC = 60 * 60
    SUPPORTED_REASONING_EFFORTS = frozenset({"low", "medium", "high"})
    DEFAULT_REASONING_EFFORT = "medium"

    def _define_capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            supports_sessions=True,
            supports_files=True,
            supports_tool_use=True,
            supports_thinking_stream=True,
            supports_headless_mode=True,
            supports_progress_stream=True,
            supports_tool_stream=True,
            supports_answer_stream=True,
        )

    def __init__(self, agent_config, global_config, api_key: str = None):
        super().__init__(agent_config, global_config, api_key)
        self.logger = logging.getLogger(f"Backend.Grok.{self.config.name}")
        self.current_proc = None
        self._active_read_tasks: list[asyncio.Task] = []
        self.cmd_base = getattr(self.global_config, "grok_cmd", "grok")
        self._session_id: str | None = None
        self._session_mode: bool = bool((self.config.extra or {}).get("session_mode", False))
        requested_effort = self._extra_str("effort", self.DEFAULT_REASONING_EFFORT).lower()
        self.effort = (
            requested_effort
            if requested_effort in self.SUPPORTED_REASONING_EFFORTS
            else self.DEFAULT_REASONING_EFFORT
        )

    def _extra_bool(self, key: str, default: bool) -> bool:
        extra = getattr(self.config, "extra", {}) or {}
        value = extra.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _extra_str(self, key: str, default: str = "") -> str:
        extra = getattr(self.config, "extra", {}) or {}
        value = extra.get(key, default)
        return str(value or "").strip()

    async def initialize(self) -> bool:
        self.logger.info("Initializing Grok CLI backend...")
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
                self.logger.error(f"Grok CLI version check failed: {err}")
                return False
            version = stdout.decode(errors="replace").strip()
            self.logger.info(f"Grok CLI version: {version}")
            return True
        except Exception as exc:
            self.logger.error(f"Grok CLI not accessible: {exc}")
            return False

    async def handle_new_session(self) -> bool:
        old_id = self._session_id
        self._session_id = None
        self.logger.info(f"Grok session reset (previous session_id={old_id}).")
        return True

    def set_session_mode(self, enabled: bool) -> None:
        self._session_mode = bool(enabled)
        self._session_id = None
        self.logger.info("Session mode set to %s", "ON" if enabled else "OFF")

    async def shutdown(self):
        proc = self.current_proc
        if proc and proc.returncode is None:
            self.logger.warning("Terminating active Grok subprocess during shutdown")
            await self.force_kill_process_tree(proc, self.logger, reason="grok shutdown")
        self.current_proc = None
        for task in self._active_read_tasks:
            if not task.done():
                task.cancel()
        if self._active_read_tasks:
            await asyncio.gather(*self._active_read_tasks, return_exceptions=True)
        self._active_read_tasks = []

    def _build_cmd(self, prompt: str, *, prompt_file: Path | None = None) -> list[str]:
        permission_mode = self._extra_str("grok_permission_mode", "bypassPermissions")
        cmd = [
            self.cmd_base,
            "--no-auto-update",
            "--no-alt-screen",
            "--cwd",
            str(self.effective_workdir),
            "-m",
            self.config.model,
            "--output-format",
            "streaming-json",
            "--no-wait-for-background",
            "--reasoning-effort",
            self.effort,
        ]
        if permission_mode:
            cmd.extend(["--permission-mode", permission_mode])
        if self._extra_bool("grok_always_approve", True):
            cmd.append("--always-approve")
        if self._extra_bool("grok_check", False):
            cmd.append("--check")
        sandbox = self._extra_str("grok_sandbox")
        if sandbox:
            cmd.extend(["--sandbox", sandbox])
        for option_key, flag in (
            ("grok_tools", "--tools"),
            ("grok_disallowed_tools", "--disallowed-tools"),
            ("grok_allow", "--allow"),
            ("grok_deny", "--deny"),
            ("grok_rules", "--rules"),
        ):
            option_value = self._extra_str(option_key)
            if option_value:
                cmd.extend([flag, option_value])
        if self._session_mode and self._session_id:
            cmd.extend(["--resume", self._session_id])
        if prompt_file is not None:
            cmd.extend(["--prompt-file", str(prompt_file)])
        else:
            # Bind the prompt to the option in one argv entry. Grok CLI 0.2.117
            # rejects a separate `-p` value when the prompt starts with `-`.
            cmd.append(f"--single={prompt}")
        return cmd

    def _extract_content_text(self, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts = []
            for item in value:
                parts.append(self._extract_content_text(item))
            return "".join(parts)
        if isinstance(value, dict):
            for key in ("text", "content", "data", "value", "message"):
                text = self._extract_content_text(value.get(key))
                if text:
                    return text
        return ""

    _THINKING_TEXT_FIELDS = ("content", "text", "data", "message", "input", "args", "summary")

    def _extract_thinking_text(self, event: dict[str, Any]) -> str:
        """Reasoning body of a thought event, from whichever field carries it.

        Real content wins over ``summary`` so a present-but-unusable summary
        (an empty string, a number) cannot hide the delta that came with it.
        Only empty strings are skipped: blank lines belong to the provider's
        own text.
        """
        for key in self._THINKING_TEXT_FIELDS:
            text = self._extract_content_text(event.get(key))
            if text:
                return text
        return ""

    def _extract_delta_text(self, event: dict[str, Any]) -> str:
        etype = str(event.get("type") or event.get("event") or "").lower()
        update = str(event.get("sessionUpdate") or event.get("session_update") or "").lower()
        if update == "agent_message_chunk":
            return self._extract_content_text(event.get("content"))
        if etype == "text":
            return self._extract_content_text(event.get("data") or event.get("content") or event.get("text"))
        if any(marker in etype for marker in ("delta", "chunk", "text_delta", "assistant_delta")):
            for key in ("content", "data", "delta", "text", "chunk", "message"):
                text = self._extract_content_text(event.get(key))
                if text:
                    return text
        delta = event.get("delta")
        if isinstance(delta, dict):
            return self._extract_content_text(delta.get("content") or delta.get("text"))
        return ""

    def _extract_final_text(self, event: dict[str, Any]) -> str:
        etype = str(event.get("type") or event.get("event") or "").lower()
        if any(marker in etype for marker in ("final", "result", "complete", "completed")):
            for key in ("text", "content", "message", "result", "output"):
                text = self._extract_content_text(event.get(key))
                if text:
                    return text
        result = event.get("result")
        if isinstance(result, dict):
            return self._extract_content_text(result.get("text") or result.get("output") or result.get("content"))
        return ""

    def _extract_session_id(self, event: dict[str, Any]) -> str | None:
        for key in ("session_id", "sessionId", "session", "conversation_id", "conversationId"):
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _extract_tool_name(self, event: dict[str, Any]) -> str:
        for key in ("tool_name", "toolName", "name", "tool", "command", "cmd"):
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        data = event.get("data")
        if isinstance(data, dict):
            for key in ("tool_name", "toolName", "name", "tool", "command", "cmd"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    def _event_preview(self, event: dict[str, Any], limit: int = 600) -> str:
        try:
            text = json.dumps(event, ensure_ascii=False, sort_keys=True)
        except Exception:
            text = repr(event)
        return text[:limit]

    def _stream_event_from_grok_event(self, event: dict[str, Any]) -> StreamEvent | None:
        etype = str(event.get("type") or event.get("event") or "").lower()
        tool_name = self._extract_tool_name(event)
        tool_key = tool_name.lower()
        summary = self._extract_content_text(
            event.get("summary")
            or event.get("message")
            or event.get("text")
            or event.get("data")
            or event.get("input")
            or event.get("args")
        )
        detail = self._event_preview(event)
        file_path = ""
        for key in ("file_path", "filePath", "path", "filename"):
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                file_path = value.strip()
                break

        if "error" in etype and summary:
            return StreamEvent(kind=KIND_ERROR, summary=summary[:300], detail=detail)
        if etype == "thought" or "thinking" in etype or "reasoning" in etype:
            raw_thought = self._extract_thinking_text(event)
            if not raw_thought:
                return None
            # Pass the exact provider delta through: the runtime concatenates
            # raw_delta verbatim, so Grok's streamed reasoning is never split
            # and re-joined by the legacy 200-char summary fallback.
            return StreamEvent(
                kind=KIND_THINKING,
                summary=raw_thought[:300],
                raw_delta=raw_thought,
                detail=detail,
            )

        action_markers = ("tool", "shell", "exec", "command", "file", "edit", "write", "patch", "read", "glob", "grep")
        is_action = any(marker in etype for marker in action_markers) or bool(tool_name)
        if not is_action:
            if summary:
                return StreamEvent(kind=KIND_PROGRESS, summary=summary[:300], detail=detail)
            return None

        if any(marker in tool_key or marker in etype for marker in ("shell", "bash", "exec", "command")):
            return StreamEvent(
                kind=KIND_SHELL_EXEC,
                summary=summary[:300] or f"Grok ran {tool_name or 'a command'}",
                detail=detail,
                tool_name=tool_name or "Shell",
            )
        if any(marker in tool_key or marker in etype for marker in ("write", "edit", "patch", "create", "multi_edit")):
            return StreamEvent(
                kind=KIND_FILE_EDIT,
                summary=summary[:300] or f"Grok changed files with {tool_name or 'a file tool'}",
                detail=detail,
                tool_name=tool_name or "FileEdit",
                file_path=file_path,
            )
        if any(marker in tool_key or marker in etype for marker in ("read", "glob", "grep", "search", "ls", "list")):
            return StreamEvent(
                kind=KIND_FILE_READ,
                summary=summary[:300] or f"Grok inspected files with {tool_name or 'a read tool'}",
                detail=detail,
                tool_name=tool_name or "Read",
                file_path=file_path,
            )
        if "end" in etype or "result" in etype or "done" in etype:
            return StreamEvent(
                kind=KIND_TOOL_END,
                summary=summary[:300] or f"Grok tool finished: {tool_name or 'tool'}",
                detail=detail,
                tool_name=tool_name,
                file_path=file_path,
            )
        return StreamEvent(
            kind=KIND_TOOL_START,
            summary=summary[:300] or f"Grok tool started: {tool_name or 'tool'}",
            detail=detail,
            tool_name=tool_name,
            file_path=file_path,
        )

    async def _emit(self, on_stream_event: StreamCallback, event: StreamEvent | None) -> None:
        if on_stream_event is not None and event is not None:
            await on_stream_event(event)

    async def _handle_stream_json_line(
        self,
        raw_line: str,
        on_stream_event: StreamCallback,
        deltas: list[str],
        action_events: list[StreamEvent] | None = None,
    ) -> str:
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            return ""
        if not isinstance(event, dict):
            return ""

        session_id = self._extract_session_id(event)
        if self._session_mode and session_id and self._session_id is None:
            self._session_id = session_id

        delta = self._extract_delta_text(event)
        if delta:
            deltas.append(delta)
            await self._emit(on_stream_event, StreamEvent(kind=KIND_TEXT_DELTA, summary=delta))
            return ""

        stream_event = self._stream_event_from_grok_event(event)
        if stream_event is not None:
            if stream_event.kind in {KIND_TOOL_START, KIND_TOOL_END, KIND_FILE_READ, KIND_FILE_EDIT, KIND_SHELL_EXEC}:
                if action_events is not None:
                    action_events.append(stream_event)
            await self._emit(on_stream_event, stream_event)

        return self._extract_final_text(event)

    async def generate_response(
        self,
        prompt: str,
        request_id: str,
        is_retry: bool = False,
        silent: bool = False,
        on_stream_event: StreamCallback = None,
    ) -> BackendResponse:
        started = time.perf_counter()
        prompt_file: Path | None = None
        if (
            os.name == "nt"
            or "\n" in prompt
            or "\r" in prompt
            or len(prompt) > self.MAX_PROMPT_ARG_CHARS
        ):
            # Grok exposes a native prompt-file transport. Use it for long or
            # multiline requests so neither Windows cmd.exe nor POSIX argv
            # limits can truncate the task. The file is closed before spawn,
            # which is required on Windows, and removed in ``finally``.
            Path(self.config.workspace_dir).mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix=".grok_prompt_",
                suffix=".txt",
                dir=str(self.config.workspace_dir),
                delete=False,
            )
            try:
                handle.write(prompt)
                prompt_file = Path(handle.name)
            finally:
                handle.close()
        cmd = self._build_cmd(prompt, prompt_file=prompt_file)
        stdout_lines: list[str] = []
        stderr_chunks: list[bytes] = []
        deltas: list[str] = []
        action_events: list[StreamEvent] = []
        final_text = ""
        plain_lines: list[str] = []

        try:
            invocation = resolve_argv_invocation(cmd)
            self.current_proc = await asyncio.create_subprocess_exec(
                *invocation.argv,
                cwd=str(self.effective_workdir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **process_group_kwargs(),
            )
            proc = self.current_proc
            self.logger.info(f"Grok subprocess started for {request_id} (pid={proc.pid})")
            self._touch_activity()

            async def _read_stdout():
                nonlocal final_text
                async for line in iter_stream_lines(proc.stdout):
                    self._touch_activity()
                    decoded = line.decode(errors="replace")
                    stdout_lines.append(decoded)
                    parsed_final = await self._handle_stream_json_line(decoded, on_stream_event, deltas, action_events)
                    if parsed_final:
                        final_text = parsed_final
                    elif not decoded.lstrip().startswith("{"):
                        plain_lines.append(decoded)

            async def _read_stderr():
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        break
                    self._touch_activity()
                    stderr_chunks.append(chunk)

            stdout_task = asyncio.create_task(_read_stdout())
            stderr_task = asyncio.create_task(_read_stderr())
            wait_task = asyncio.create_task(proc.wait())
            self._active_read_tasks = [stdout_task, stderr_task]
            timeout_kind = await self._wait_for_task_with_timeouts(
                wait_task,
                started_monotonic=started,
            )
            if timeout_kind is not None:
                diagnostic = self._timeout_diagnostic(
                    timeout_kind,
                    started_monotonic=started,
                )
                self.logger.error(
                    f"Grok request {request_id} {timeout_kind}-timed out "
                    f"(pid={proc.pid}, {diagnostic})"
                )
                await self.force_kill_process_tree(
                    proc,
                    self.logger,
                    reason=f"grok {timeout_kind} timeout",
                )
                await asyncio.gather(
                    wait_task,
                    stdout_task,
                    stderr_task,
                    return_exceptions=True,
                )
                error = f"Grok CLI was idle for {self.IDLE_TIMEOUT_SEC}s with no output."
                return BackendResponse(
                    text="",
                    error=error,
                    is_success=False,
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
            await wait_task
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

            stderr = b"".join(stderr_chunks).decode(errors="replace").strip()
            response_text = final_text or "".join(deltas).strip() or "".join(plain_lines).strip()
            if proc.returncode != 0:
                error = stderr or f"Grok CLI exited with code {proc.returncode}"
                return BackendResponse(
                    text=response_text,
                    error=error,
                    is_success=False,
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
            if not response_text:
                response_text = self._extract_last_text_from_stdout(stdout_lines)
            if not response_text:
                empty_pattern = self._classify_empty_stdout(stdout_lines)
                if (
                    not is_retry
                    and proc.returncode == 0
                    and empty_pattern == "thought_end_no_text"
                ):
                    self.logger.warning(
                        "Retrying Grok request %s once after thought/end with no answer text.",
                        request_id,
                    )
                    self._session_id = None
                    retry_response = await self.generate_response(
                        self._build_empty_answer_retry_prompt(prompt),
                        request_id,
                        is_retry=True,
                        silent=silent,
                        on_stream_event=on_stream_event,
                    )
                    retry_metadata = dict(retry_response.stream_metadata or {})
                    retry_metadata["grok_empty_answer_retry_attempted"] = True
                    retry_metadata["grok_empty_answer_retry_succeeded"] = retry_response.is_success
                    retry_metadata["grok_empty_answer_pattern"] = empty_pattern
                    retry_response.stream_metadata = retry_metadata
                    if retry_response.is_success and retry_response.text:
                        return retry_response
                    diagnostic = self._summarize_empty_response(stdout_lines, stderr, empty_pattern)
                    retry_error = retry_response.error or "retry returned no answer text"
                    self.logger.warning(
                        "Grok request %s empty-answer retry failed: %s",
                        request_id,
                        retry_error,
                    )
                    return BackendResponse(
                        text="",
                        error=(
                            f"Grok CLI returned no answer text after one retry. "
                            f"{diagnostic}; retry_error={retry_error}"
                        ),
                        is_success=False,
                        duration_ms=(time.perf_counter() - started) * 1000,
                        stream_metadata=retry_metadata,
                    )
                diagnostic = self._summarize_empty_response(stdout_lines, stderr, empty_pattern)
                self.logger.warning("Grok request %s returned no answer text: %s", request_id, diagnostic)
                return BackendResponse(
                    text="",
                    error=f"Grok CLI returned no answer text. {diagnostic}",
                    is_success=False,
                    duration_ms=(time.perf_counter() - started) * 1000,
                    stream_metadata={
                        "grok_text_delta_count": len(deltas),
                        "grok_action_event_count": len(action_events),
                        "grok_empty_answer_pattern": empty_pattern,
                    },
                    tool_call_count=len(action_events),
                )
            return BackendResponse(
                text=response_text,
                duration_ms=(time.perf_counter() - started) * 1000,
                tool_call_count=len(action_events),
                stream_metadata={
                    "grok_text_delta_count": len(deltas),
                    "grok_action_event_count": len(action_events),
                },
            )
        except asyncio.CancelledError:
            self.logger.warning(f"Grok request {request_id} cancelled; cleaning up subprocess tree.")
            for task in list(self._active_read_tasks):
                if not task.done():
                    task.cancel()
            if self.current_proc is not None:
                try:
                    await asyncio.shield(
                        self.force_kill_process_tree(
                            self.current_proc,
                            self.logger,
                            reason=f"grok cancelled:{request_id}",
                        )
                    )
                except Exception:
                    pass
            if self._active_read_tasks:
                await asyncio.gather(*self._active_read_tasks, return_exceptions=True)
            raise
        except Exception as exc:
            self.logger.exception(f"Grok request {request_id} failed")
            return BackendResponse(
                text="",
                error=str(exc),
                is_success=False,
                duration_ms=(time.perf_counter() - started) * 1000,
            )
        finally:
            for task in list(self._active_read_tasks):
                if not task.done():
                    task.cancel()
            proc = self.current_proc
            if proc is not None and getattr(proc, "returncode", None) is None:
                try:
                    await self.force_kill_process_tree(
                        proc,
                        self.logger,
                        reason=f"grok finally cleanup:{request_id}",
                    )
                except Exception:
                    pass
            self.current_proc = None
            self._active_read_tasks = []
            if prompt_file is not None:
                prompt_file.unlink(missing_ok=True)

    def _extract_last_text_from_stdout(self, stdout_lines: list[str]) -> str:
        for line in reversed(stdout_lines):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                text = self._extract_final_text(event) or self._extract_delta_text(event)
                if text:
                    return text
        return ""

    @staticmethod
    def _build_empty_answer_retry_prompt(original_prompt: str) -> str:
        return (
            "Your previous Grok CLI response ended without any answer text. "
            "Reply with only the final answer to the following request:\n\n"
            f"{original_prompt}"
        )

    def _classify_empty_stdout(self, stdout_lines: list[str]) -> str:
        saw_thought = False
        saw_end = False
        saw_text = False
        saw_side_effect_event = False
        for line in stdout_lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            etype = str(event.get("type") or event.get("event") or "").lower()
            if self._extract_delta_text(event) or self._extract_final_text(event):
                saw_text = True
            if etype == "thought" or "thinking" in etype or "reasoning" in etype:
                saw_thought = True
            if etype == "end" or "complete" in etype or "completed" in etype:
                saw_end = True
            if any(
                marker in etype
                for marker in (
                    "tool",
                    "shell",
                    "exec",
                    "command",
                    "file",
                    "edit",
                    "write",
                    "patch",
                )
            ):
                saw_side_effect_event = True
        if saw_text:
            return "no_text_extracted"
        if saw_side_effect_event:
            return "side_effect_events_no_text"
        if saw_thought and saw_end:
            return "thought_end_no_text"
        if saw_end:
            return "end_no_text"
        return "no_answer_events"

    def _summarize_empty_response(
        self,
        stdout_lines: list[str],
        stderr: str,
        empty_pattern: str | None = None,
    ) -> str:
        event_types: list[str] = []
        stop_reason = None
        session_id = None
        for line in stdout_lines[-8:]:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                event_types.append("plain")
                continue
            if not isinstance(event, dict):
                event_types.append(type(event).__name__)
                continue
            etype = event.get("type") or event.get("event") or event.get("sessionUpdate") or "unknown"
            event_types.append(str(etype))
            if str(event.get("type") or "").lower() == "end":
                stop_reason = event.get("stopReason") or event.get("stop_reason") or stop_reason
            session_id = self._extract_session_id(event) or session_id
        parts = [
            f"stdout_lines={len(stdout_lines)}",
            f"recent_events={event_types or ['none']}",
            f"empty_answer_pattern={empty_pattern or self._classify_empty_stdout(stdout_lines)}",
        ]
        if stop_reason:
            parts.append(f"stop_reason={stop_reason}")
        if session_id:
            parts.append(f"session_id={session_id}")
        if stderr:
            parts.append(f"stderr={self._preview_text(stderr, 300)}")
        return "; ".join(parts)
