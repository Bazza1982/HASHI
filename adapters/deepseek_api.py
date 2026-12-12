"""
DeepSeek API adapter — OpenAI-compatible, inherits from OpenRouterAdapter.

Differences from OpenRouter:
  - Endpoint: https://api.deepseek.com/v1/chat/completions
  - No OpenRouter-specific headers (HTTP-Referer, X-Title)
  - Reasoning content field: "reasoning_content" (not "reasoning")
  - Current model IDs include deepseek-flash (V4.1 Flash), deepseek-v4-pro,
    and temporary previous-generation aliases
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

import httpx

from adapters.deepseek_tool_protocol import (
    DeepSeekTextToolInspection,
    DeepSeekToolMarkupStreamGate,
    inspect_deepseek_text_tool_calls,
)
from adapters.openrouter_api import (
    OpenRouterAdapter,
    _APIResult,
    _annotate_stream_exception,
    _assistant_content_text,
    _decode_provider_json,
    _iter_provider_stream_lines,
    _message_structured_data,
    _presend_connect_timeout_s,
    _provider_request_id,
    _read_http_error_body,
    _request_wire_evidence,
    _response_wire_evidence,
    _stream_error_exception,
    _tool_call_protocol_summary,
)
from adapters.stream_events import KIND_TEXT_DELTA, KIND_THINKING, StreamEvent
from orchestrator.multimodal_contract import (
    DEEPSEEK_MAX_IMAGES_PER_REQUEST,
    DEEPSEEK_MAX_INLINE_IMAGE_BYTES,
    DEEPSEEK_MAX_REQUEST_BODY_BYTES,
    DEEPSEEK_MAX_TOTAL_IMAGE_BYTES,
    MultimodalContractError,
    validate_inline_image_data_url,
)

_DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
_DEEPSEEK_IMAGE_MIME_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)


HASHI_COMPACTION_CAPABILITIES = {
    "prompt_isolation": True,
    "tool_disablement": True,
    "semantic_reasoning": True,
    "local_or_slow": False,
}
HASHI_MODEL_CAPACITY_PROFILES = {
    "deepseek-flash": {
        "context_window_tokens": 1_000_000,
        "capacity_provenance": "official_deepseek_api_docs_2026-09-10",
    },
    "deepseek-v4-flash-vision-exp": {
        "context_window_tokens": 1_000_000,
        "capacity_provenance": "official_deepseek_api_docs_2026-08-21",
    },
    "deepseek-v4-flash": {
        "context_window_tokens": 1_000_000,
        "capacity_provenance": "official_deepseek_api_docs_2026-08-22",
    },
    "deepseek-v4-pro": {
        "context_window_tokens": 1_000_000,
        "capacity_provenance": "official_deepseek_api_docs_2026-08-22",
    },
}

_TEXT_TOOL_REPAIR_MARKER = "HASHI_DEEPSEEK_TEXT_TOOL_REPAIR"


def _tool_output_text(output: Any) -> str:
    """Unwrap Smart Tool envelopes without exposing their serialized shell."""

    if isinstance(output, Mapping):
        parsed = output
        raw = str(output)
    else:
        raw = str(output or "")
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
    if isinstance(parsed, Mapping) and isinstance(parsed.get("data"), str):
        return str(parsed["data"])
    return raw


def _structured_tool_media(
    content: list[dict[str, Any]] | None,
) -> tuple[list[str], list[str]]:
    texts: list[str] = []
    urls: list[str] = []
    for raw_part in content or []:
        if not isinstance(raw_part, Mapping):
            continue
        part = dict(raw_part)
        kind = str(part.get("type") or "").strip().casefold()
        if kind == "text" and isinstance(part.get("text"), str):
            text = str(part["text"]).strip()
            if text:
                texts.append(text)
            continue
        if kind == "image":
            mime_type = str(
                part.get("mimeType") or part.get("mime_type") or ""
            ).strip().casefold()
            payload = part.get("data")
            if mime_type not in _DEEPSEEK_IMAGE_MIME_TYPES or not isinstance(payload, str):
                raise MultimodalContractError(
                    "DeepSeek Tool image has an unsupported MIME type or missing data",
                    code="PROVIDER_MODALITY_UNSUPPORTED",
                )
            urls.append(f"data:{mime_type};base64,{payload}")
            continue
        if kind == "image_url":
            image_url = part.get("image_url")
            if isinstance(image_url, Mapping):
                url = image_url.get("url")
            else:
                url = image_url
            if not isinstance(url, str):
                raise MultimodalContractError(
                    "DeepSeek Tool image URL is missing", code="MEDIA_UNAVAILABLE"
                )
            if url.casefold().startswith("data:image/"):
                urls.append(url)
            else:
                from urllib.parse import urlsplit

                try:
                    parsed = urlsplit(url)
                    valid = (
                        len(url) <= 8192 and parsed.scheme.casefold() in {"http", "https"}
                        and bool(parsed.hostname) and not parsed.username
                        and not parsed.password and parsed.port != 0
                        and not any(c.isspace() for c in url)
                    )
                except ValueError:
                    valid = False
                if not valid:
                    raise MultimodalContractError(
                        "DeepSeek Tool image URL must be a valid HTTP(S) URL of at most 8192 characters",
                        code="MEDIA_UNAVAILABLE",
                    )
                urls.append(url)
    return texts, urls


def _validate_deepseek_payload(payload: Mapping[str, Any]) -> None:
    """Enforce DeepSeek's published Vision limits on the actual wire body."""

    image_count = 0
    total_image_bytes = 0
    for message in payload.get("messages") or []:
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            # Ordinary text is never decoded, reclassified, or rejected on
            # the basis of a string that looks like an image.
            continue
        for part in content:
            if not isinstance(part, Mapping):
                continue
            kind = str(part.get("type") or "").strip().casefold()
            if kind != "image_url":
                continue
            if message.get("role") == "assistant":
                raise MultimodalContractError(
                    "DeepSeek does not accept images in assistant messages",
                    code="INVALID_MULTIMODAL_CONTENT",
                )
            image_count += 1
            image_url = part.get("image_url")
            url = image_url.get("url") if isinstance(image_url, Mapping) else image_url
            if not isinstance(url, str) or not url.casefold().startswith("data:"):
                continue
            mime_type, image_bytes = validate_inline_image_data_url(
                url,
                max_bytes=DEEPSEEK_MAX_INLINE_IMAGE_BYTES,
            )
            if mime_type not in _DEEPSEEK_IMAGE_MIME_TYPES:
                raise MultimodalContractError(
                    f"DeepSeek does not accept inline image format {mime_type!r}",
                    code="MEDIA_SIGNATURE_UNVERIFIED",
                )
            total_image_bytes += image_bytes

    if image_count > DEEPSEEK_MAX_IMAGES_PER_REQUEST:
        raise MultimodalContractError(
            "DeepSeek request exceeds the official 600-image limit",
            code="MEDIA_LIMIT_EXCEEDED",
        )
    if total_image_bytes > DEEPSEEK_MAX_TOTAL_IMAGE_BYTES:
        raise MultimodalContractError(
            "DeepSeek request exceeds the official 64 MiB aggregate image limit",
            code="MEDIA_LIMIT_EXCEEDED",
        )
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(serialized) > DEEPSEEK_MAX_REQUEST_BODY_BYTES:
        raise MultimodalContractError(
            "DeepSeek request exceeds the official 48 MiB request-body limit",
            code="MEDIA_LIMIT_EXCEEDED",
        )


def _with_reasoning_content(result: _APIResult, reasoning_content: str) -> _APIResult:
    # Keep provider augmentation explicit at the adapter boundary.
    result.reasoning_content = reasoning_content
    return result


def _optional_usage_int(usage: Mapping[str, object], key: str) -> int | None:
    value = usage.get(key)
    if value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _with_deepseek_cache_usage(
    result: _APIResult,
    usage: Mapping[str, object],
) -> _APIResult:
    """Attach official DeepSeek prompt-cache counters."""
    result.prompt_cache_hit_tokens = _optional_usage_int(
        usage, "prompt_cache_hit_tokens"
    )
    result.prompt_cache_miss_tokens = _optional_usage_int(
        usage, "prompt_cache_miss_tokens"
    )
    return result


class DeepSeekAdapter(OpenRouterAdapter):
    # DeepSeek's long-running tool conversations can occasionally lose the
    # current SSE call after earlier tool results have already been committed.
    # Retry only that unfinished HTTP call; the base adapter never replays the
    # completed tool loops.
    TRANSIENT_PROVIDER_CALL_RETRIES = 3
    # DeepSeek thinking mode requires reasoning_content to be sent back on
    # subsequent tool-call turns within the same turn (omitting it returns 400).
    _PRESERVE_INTRA_TURN_REASONING = True

    def _provider_evidence_url(self) -> str:
        return _DEEPSEEK_URL

    def _request_headers(self) -> dict[str, str]:
        return self._deepseek_headers()

    def _augment_assistant_tool_message(
        self,
        assistant_msg: dict,
        result: _APIResult,
    ) -> None:
        # DeepSeek thinking-mode tool histories require non-null assistant
        # content even when the Provider returned no visible text.
        assistant_msg.setdefault("content", "")
        reasoning_content = getattr(result, "reasoning_content", "")
        if reasoning_content:
            assistant_msg["reasoning_content"] = reasoning_content

    @staticmethod
    def _pending_text_tool_repair(messages: list[dict]) -> bool:
        marker_index = -1
        for index, message in enumerate(messages):
            if (
                message.get("role") == "system"
                and _TEXT_TOOL_REPAIR_MARKER in str(message.get("content") or "")
            ):
                marker_index = index
        if marker_index < 0:
            return False
        return not any(
            message.get("role") == "assistant" and message.get("tool_calls")
            for message in messages[marker_index + 1 :]
        )

    def _text_tool_metadata(
        self,
        inspection: DeepSeekTextToolInspection,
        text: str,
        *,
        actual_model: str,
        system_fingerprint: str,
        tool_call_count: int,
        status: str | None = None,
    ) -> dict:
        metadata = {
            "actual_model": actual_model or str(self.config.model),
            "dialect": inspection.dialect,
            "status": status or inspection.status,
            "system_fingerprint": system_fingerprint,
            "text_length": len(text),
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "tool_call_count": tool_call_count,
            "transport": "dsml_text",
        }
        if inspection.issue:
            metadata["issue"] = inspection.issue
        return metadata

    def _apply_text_tool_compatibility(
        self,
        result: _APIResult,
        payload: Mapping[str, object],
        *,
        actual_model: str,
        system_fingerprint: str,
    ) -> _APIResult:
        pending_repair = self._pending_text_tool_repair(
            list(payload.get("messages") or [])
        )
        if result.tool_calls:
            if pending_repair:
                result.provider_compatibility = {
                    "actual_model": actual_model or str(self.config.model),
                    "dialect": "openai-native",
                    "status": "native_repaired",
                    "system_fingerprint": system_fingerprint,
                    "text_length": len(str(result.text or "")),
                    "text_sha256": hashlib.sha256(
                        str(result.text or "").encode("utf-8")
                    ).hexdigest(),
                    "tool_call_count": len(result.tool_calls),
                    "transport": "native_tool_calls",
                }
            return result

        raw_text = str(result.text or "")
        tools = [
            item
            for item in (payload.get("tools") or [])
            if isinstance(item, Mapping)
        ]
        inspection = inspect_deepseek_text_tool_calls(
            raw_text,
            tools,
            response_id=str(
                result.provider_response_id or result.transport_request_id or ""
            ),
        )
        if inspection.status == "none" and pending_repair:
            inspection = DeepSeekTextToolInspection(
                "repair_required",
                dialect="native-repair",
                issue="native_tool_calls_missing_after_repair",
            )
        if inspection.status == "none":
            return result

        result.text = ""
        result.finish_reason = "tool_calls"
        if inspection.status == "recovered":
            result.tool_calls = list(inspection.tool_calls)
            result.provider_compatibility = self._text_tool_metadata(
                inspection,
                raw_text,
                actual_model=actual_model,
                system_fingerprint=system_fingerprint,
                tool_call_count=len(inspection.tool_calls),
            )
            return result

        digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        result.tool_calls = [
            {
                "id": f"call_dsml_invalid_{digest[:16]}",
                "type": "function",
                "function": {
                    "name": (
                        inspection.candidate_tool_name
                        or "deepseek_textual_tool_call"
                    ),
                    # Deliberately invalid: this enters the existing all-batch
                    # repair path and cannot cross the execution boundary. A
                    # full copy gives DeepSeek the private conversation
                    # context to reproduce arguments it derived itself; the
                    # fixed non-JSON prefix keeps even JSON-looking prose from
                    # becoming executable.
                    "arguments": (
                        "HASHI rejected DeepSeek textual tool intent:\n"
                        + raw_text
                    ),
                },
            }
        ]
        result.provider_compatibility = self._text_tool_metadata(
            inspection,
            raw_text,
            actual_model=actual_model,
            system_fingerprint=system_fingerprint,
            tool_call_count=0,
        )
        return result

    def _classify_provider_response(
        self,
        result: _APIResult,
        *,
        tool_registry_available: bool,
    ) -> dict:
        decision = super()._classify_provider_response(
            result,
            tool_registry_available=tool_registry_available,
        )
        compatibility = dict(result.provider_compatibility or {})
        if compatibility.get("status") != "recovered":
            return decision
        raw_finish = str(result.raw_finish_reason or "").strip().casefold()
        if (
            not result.transport_complete
            or not result.finish_reason_present
            or raw_finish
            not in {"stop", "completed", "tool_calls", "function_call"}
            or not decision.get("tool_calls_complete")
        ):
            return decision
        if not tool_registry_available:
            return {
                **decision,
                "normalized_finish_reason": "tool_calls",
                "decision": "reject_tools_unavailable",
                "decision_reason": "tool_registry_unavailable",
                "execute_tools": False,
                "success": False,
                "error_code": "PROVIDER_TOOL_EXECUTION_UNAVAILABLE",
            }
        return {
            **decision,
            "normalized_finish_reason": "tool_calls",
            "decision": "execute_tools",
            "decision_reason": "deepseek_dsml_recovered",
            "execute_tools": True,
            "success": False,
            "error_code": "",
            "error_retryable": False,
        }

    def _provider_tool_repair_prompt(
        self,
        prompt: str,
        result: _APIResult,
    ) -> str:
        if (
            dict(result.provider_compatibility or {}).get("status")
            != "repair_required"
        ):
            return prompt
        return (
            f"[{_TEXT_TOOL_REPAIR_MARKER}] DeepSeek emitted explicit tool intent "
            "as malformed or noncanonical text. Re-emit the same intended call "
            "through the native tool_calls channel. Do not answer as if the tool "
            "ran, and do not repeat any completed tool. If the rejected text began "
            "with a brief natural-language progress update, preserve that update "
            "once in assistant content alongside the native tool_calls; never place "
            "textual tool-control markup in assistant content. "
            + prompt
        )

    def _build_payload(
        self,
        messages: list[dict],
        use_streaming: bool = False,
        tool_tiers: list[str] | None = ...,
        *,
        excluded_tool_names: frozenset[str] = frozenset(),
        audio_output=None,
        allow_tools: bool = True,
    ) -> dict:
        # OpenRouter owns the optional native-audio request extension.  The
        # DeepSeek compatibility surface remains text/image-only, but accepts
        # the additive keyword so inherited request orchestration stays
        # substitutable when no audio output profile was selected.
        if audio_output is not None:
            raise ValueError("DeepSeek does not support native audio output")
        payload: dict = {
            "model": self.config.model,
            "messages": messages,
        }
        extra = getattr(self.config, "extra", None) or {}
        raw_reasoning = str(
            extra.get("provider_reasoning")
            or extra.get("reasoning_effort")
            or ""
        ).strip().lower()
        if raw_reasoning in {"off", "none", "false", "0", "disabled"}:
            payload["thinking"] = {"type": "disabled"}
        elif raw_reasoning:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = (
                "max" if raw_reasoning in {"max", "xhigh"} else "high"
            )
        if use_streaming:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        if allow_tools and self.tool_registry:
            tiers = self.DEFAULT_TOOL_TIERS if tool_tiers is ... else tool_tiers
            tool_defs = self.tool_registry.get_tool_definitions(tiers=tiers)
            if excluded_tool_names:
                tool_defs = [
                    item
                    for item in tool_defs
                    if str((item.get("function") or {}).get("name") or "")
                    not in excluded_tool_names
                ]
            if tool_defs:
                payload["tools"] = tool_defs
        return payload

    def _deepseek_headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _tool_result_messages(
        self,
        *,
        tool_name: str,
        tool_call_id: str,
        output: Any,
        content: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Keep typed Tool images inside the original DeepSeek Tool message.

        Never scan stdout, source code, traceback or other text for images.
        DeepSeek Chat Completions accepts image_url parts for role=tool.
        """

        # Completed Tool IDs are projected from existing provider messages by
        # _completed_tool_bindings(). Their output is already a *wire* content
        # array, not a new ToolResult. Preserve it verbatim on idempotent
        # replay; never re-execute a screenshot or stringify its image parts.
        if content is None and isinstance(output, list) and all(
            isinstance(part, Mapping)
            and str(part.get("type") or "").casefold() in {"text", "image_url"}
            for part in output
        ):
            from copy import deepcopy

            return [{
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": deepcopy(output),
            }]

        output_text = _tool_output_text(output)
        structured_texts, image_urls = _structured_tool_media(content)
        other_media = {
            str(part.get("type") or "").casefold()
            for part in (content or [])
            if isinstance(part, Mapping)
            and str(part.get("type") or "").casefold()
            in {"audio", "input_audio", "video", "input_video",
                "document", "file", "input_file"}
        }
        if other_media:
            # DeepSeek images have a native Tool shape. Other Tool media must
            # use their own capability-gated route; never send encoded bytes
            # as model-visible stdout.
            output_text = ""
            structured_texts.append(
                "[Typed Tool media not forwarded natively: "
                + ", ".join(sorted(other_media))
                + "; use an authorized media inspection route.]"
            )
        if image_urls:
            # Typed content is authoritative; an opaque legacy output string
            # may contain an encoded copy of the same image. Never forward it.
            output_text = "" if structured_texts else (
                f"{tool_name} returned {len(image_urls)} image(s)."
            )

        unique_urls: list[str] = []
        seen_urls: set[str] = set()
        total_image_bytes = 0
        for url in image_urls:
            if url in seen_urls:
                continue
            if url.casefold().startswith("data:"):
                mime_type, image_bytes = validate_inline_image_data_url(
                    url, max_bytes=DEEPSEEK_MAX_INLINE_IMAGE_BYTES,
                )
                if mime_type not in _DEEPSEEK_IMAGE_MIME_TYPES:
                    raise MultimodalContractError(
                        f"DeepSeek does not accept inline image format {mime_type!r}",
                        code="MEDIA_SIGNATURE_UNVERIFIED",
                    )
                total_image_bytes += image_bytes
            seen_urls.add(url)
            unique_urls.append(url)

        if len(unique_urls) > DEEPSEEK_MAX_IMAGES_PER_REQUEST:
            raise MultimodalContractError(
                "DeepSeek Tool result exceeds the official 600-image limit",
                code="MEDIA_LIMIT_EXCEEDED",
            )
        if total_image_bytes > DEEPSEEK_MAX_TOTAL_IMAGE_BYTES:
            raise MultimodalContractError(
                "DeepSeek Tool result exceeds the official 64 MiB aggregate image limit",
                code="MEDIA_LIMIT_EXCEEDED",
            )

        text_parts: list[str] = []
        for value in [output_text, *structured_texts]:
            normalized = str(value or "").strip()
            if normalized and normalized not in text_parts:
                text_parts.append(normalized)
        tool_text = "\n\n".join(text_parts)
        if not unique_urls:
            return [
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": tool_text,
                }
            ]

        capability = self.resolve_input_capability()
        supported_urls = [
            url for url in unique_urls
            if capability.supports(
                "image", "data_url" if url.casefold().startswith("data:") else "remote_url"
            )
        ]
        if len(supported_urls) != len(unique_urls):
            omitted = (
                "Image omitted: the selected DeepSeek model is not verified for "
                "the image input transport."
            )
            tool_text = "\n\n".join(part for part in (tool_text, omitted) if part)
        unique_urls = supported_urls
        if not unique_urls:
            return [{"role": "tool", "tool_call_id": tool_call_id, "content": tool_text}]

        if not tool_text:
            tool_text = f"{tool_name} returned {len(unique_urls)} image(s)."
        tool_content: list[dict[str, Any]] = [
            {"type": "text", "text": tool_text},
        ]
        tool_content.extend(
            {"type": "image_url", "image_url": {"url": url}}
            for url in unique_urls
        )
        return [
            {
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": tool_content,
            }
        ]

    async def _call_api_once(
        self,
        payload,
        headers,
        on_stream_event,
        *,
        presend_connect_deadline=None,
    ) -> _APIResult:
        request_kwargs: dict[str, Any] = {}
        presend_timeout = self._provider_request_timeout(
            _presend_connect_timeout_s(
                presend_connect_deadline, float(self.PROCESS_TIMEOUT_SEC)
            )
        )
        if presend_timeout is not None:
            request_kwargs["timeout"] = presend_timeout
        _validate_deepseek_payload(payload)
        response = await self.client.post(
            _DEEPSEEK_URL, json=payload, headers=headers, **request_kwargs
        )
        await _read_http_error_body(response)
        response.raise_for_status()
        try:
            response_request = response.request
        except (AttributeError, RuntimeError):
            response_request = None
        wire_evidence = {
            "transport": "json",
            "request": _request_wire_evidence(payload, response_request),
            "raw_response": _response_wire_evidence(response),
            "sse_events": [],
            "tool_call_fragments": [],
            "assembly_snapshots": [],
        }
        data = _decode_provider_json(response)
        choices = data.get("choices") or []
        if not choices:
            return _APIResult(
                text="",
                tool_calls=None,
                finish_reason=None,
                raw_finish_reason=None,
                finish_reason_present=False,
                finish_reason_source="missing",
                provider_response_id=str(data.get("id") or ""),
                transport_request_id=_provider_request_id(response),
                transport_state="complete_response_no_choices",
                wire_evidence=wire_evidence,
            )

        choice = choices[0]
        message = choice.get("message") or {}
        finish_reason_present = "finish_reason" in choice
        raw_finish_reason = choice.get("finish_reason")
        finish_reason = (
            str(raw_finish_reason).strip() or None
            if raw_finish_reason is not None
            else None
        )
        ai_text = _assistant_content_text(message.get("content"))
        reasoning_content = str(message.get("reasoning_content") or "")

        # DeepSeek uses "reasoning_content" for thinking tokens
        if on_stream_event is not None:
            reasoning = reasoning_content.strip()
            if reasoning:
                await on_stream_event(
                    StreamEvent(
                        kind=KIND_THINKING,
                        summary=reasoning[:400],
                        raw_delta=reasoning,
                    )
                )

        tool_calls = message.get("tool_calls") or None

        # Extract real token usage from DeepSeek API response
        usage = data.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
        # DeepSeek reports thinking tokens in prompt_tokens_details or completion_tokens_details
        thinking_tokens = 0
        comp_details = usage.get("completion_tokens_details") or {}
        thinking_tokens = comp_details.get("reasoning_tokens", 0)

        result = _with_deepseek_cache_usage(
            _with_reasoning_content(
                _APIResult(
                    text=ai_text,
                    tool_calls=tool_calls,
                    finish_reason=finish_reason,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    thinking_tokens=thinking_tokens,
                    structured_data=_message_structured_data(message),
                    raw_finish_reason=raw_finish_reason,
                    finish_reason_present=finish_reason_present,
                    finish_reason_source=(
                        "provider"
                        if finish_reason is not None
                        else (
                            "provider_null" if finish_reason_present else "missing"
                        )
                    ),
                    provider_response_id=str(data.get("id") or ""),
                    transport_request_id=_provider_request_id(response),
                    reasoning_state=(
                        "available" if reasoning_content else "unavailable"
                    ),
                    wire_evidence=wire_evidence,
                ),
                reasoning_content,
            ),
            usage,
        )
        return self._apply_text_tool_compatibility(
            result,
            payload,
            actual_model=str(data.get("model") or ""),
            system_fingerprint=str(data.get("system_fingerprint") or ""),
        )

    async def _stream_api_once(
        self,
        payload,
        headers,
        on_stream_event,
        *,
        presend_connect_deadline=None,
    ) -> _APIResult:
        request_kwargs: dict[str, Any] = {}
        presend_timeout = self._provider_request_timeout(
            _presend_connect_timeout_s(
                presend_connect_deadline, float(self.PROCESS_TIMEOUT_SEC)
            )
        )
        if presend_timeout is not None:
            request_kwargs["timeout"] = presend_timeout
        _validate_deepseek_payload(payload)
        text_chunks: list[str] = []
        reasoning_chunks: list[str] = []
        tool_calls_acc: dict[int, dict] = {}
        finish_reason = ""
        finish_reason_present = False
        finish_reason_field_seen = False
        raw_finish_reason = None
        stream_usage: dict = {}
        saw_done = False
        provider_response_id = ""
        transport_request_id = ""
        actual_model = ""
        system_fingerprint = ""
        content_gate = DeepSeekToolMarkupStreamGate(
            enabled=bool(payload.get("tools"))
        )
        wire_evidence = {
            "transport": "sse",
            "request": _request_wire_evidence(payload),
            "sse_events": [],
            "tool_call_fragments": [],
            "assembly_snapshots": [],
        }
        protocol_state = {
            "raw_finish_reason_present": False,
            "raw_finish_reason": None,
            "finish_reason_source": "missing",
            "normalized_finish_reason": "incomplete",
            "provider_response_id": "",
            "transport_request_id": "",
            "text_provided": False,
            "text_length": 0,
            "reasoning_availability": "unavailable",
            "reasoning_length": 0,
            "tool_calls": [],
        }
        protocol_state["wire_evidence"] = wire_evidence
        inactivity_guard = self._new_her_v2_stream_inactivity_guard()

        async with self.client.stream(
            "POST",
            _DEEPSEEK_URL,
            json=payload,
            headers=headers,
            **request_kwargs,
        ) as response:
            await _read_http_error_body(response)
            response.raise_for_status()
            transport_request_id = _provider_request_id(response)
            protocol_state["transport_request_id"] = transport_request_id
            try:
                stream_request = response.request
            except (AttributeError, RuntimeError):
                stream_request = None
            wire_evidence["request"] = _request_wire_evidence(
                payload, stream_request
            )

            async for line in _iter_provider_stream_lines(
                response,
                protocol_state,
                inactivity_guard=inactivity_guard,
            ):
                self._touch_activity()
                event_arrival = len(wire_evidence["sse_events"]) + 1
                wire_evidence["sse_events"].append(
                    {"arrival": event_arrival, "raw_line": line}
                )
                if not line.startswith("data: "):
                    continue
                data_str = line[6:].strip()
                if data_str == "[DONE]":
                    if inactivity_guard is not None:
                        inactivity_guard.mark_meaningful()
                    saw_done = True
                    break

                try:
                    data = json.loads(data_str)
                except json.JSONDecodeError as exc:
                    error = httpx.RemoteProtocolError(
                        "provider stream contained invalid JSON data",
                        request=stream_request,
                    )
                    raise _annotate_stream_exception(error, protocol_state) from exc
                if not isinstance(data, Mapping):
                    continue
                if data.get("id"):
                    provider_response_id = str(data.get("id"))
                    protocol_state["provider_response_id"] = provider_response_id
                if data.get("model"):
                    actual_model = str(data.get("model"))
                if data.get("system_fingerprint"):
                    system_fingerprint = str(data.get("system_fingerprint"))

                stream_error = _stream_error_exception(
                    data,
                    request=stream_request,
                    provider_activity_observed=bool(
                        reasoning_chunks or text_chunks or tool_calls_acc
                    ),
                )
                if stream_error is not None:
                    raise _annotate_stream_exception(
                        stream_error, protocol_state
                    )

                if data.get("usage"):
                    stream_usage = data["usage"]

                choices = data.get("choices", [])
                if not choices:
                    continue

                choice = choices[0]
                delta = choice.get("delta", {})
                if "finish_reason" in choice:
                    finish_reason_field_seen = True
                    raw_finish_reason = choice.get("finish_reason")
                    if raw_finish_reason is not None and str(
                        raw_finish_reason
                    ).strip():
                        finish_reason = str(raw_finish_reason).strip()
                        finish_reason_present = True
                    protocol_state.update(
                        {
                            "raw_finish_reason_present": bool(
                                finish_reason_present
                            ),
                            "raw_finish_reason": (
                                finish_reason
                                if finish_reason_present
                                else raw_finish_reason
                            ),
                            "finish_reason_source": (
                                "provider"
                                if finish_reason_present
                                else "provider_null"
                            ),
                            "normalized_finish_reason": (
                                finish_reason.casefold()
                                if finish_reason_present
                                else "missing_finish_reason"
                            ),
                        }
                    )

                # DeepSeek streams thinking in "reasoning_content"
                reasoning_delta = str(delta.get("reasoning_content") or "")
                content = str(delta.get("content") or "")
                tool_call_deltas = delta.get("tool_calls") or []
                if (
                    reasoning_delta
                    or content
                    or tool_call_deltas
                    or finish_reason
                ) and inactivity_guard is not None:
                    inactivity_guard.mark_meaningful()
                if reasoning_delta:
                    reasoning_chunks.append(reasoning_delta)
                    protocol_state["reasoning_availability"] = "available"
                    protocol_state["reasoning_length"] += len(reasoning_delta)
                if reasoning_delta and on_stream_event:
                    await on_stream_event(
                        StreamEvent(
                            kind=KIND_THINKING,
                            summary=reasoning_delta[:400],
                            raw_delta=reasoning_delta,
                        )
                    )

                if content:
                    text_chunks.append(content)
                    protocol_state["text_provided"] = True
                    protocol_state["text_length"] += len(str(content))
                    visible_content = content_gate.feed(content)
                    if visible_content and on_stream_event:
                        await on_stream_event(
                            StreamEvent(
                                kind=KIND_TEXT_DELTA,
                                summary=visible_content,
                            )
                        )

                for tc_delta in tool_call_deltas:
                    idx = tc_delta.get("index", 0)
                    if idx not in tool_calls_acc:
                        tool_calls_acc[idx] = {
                            "id": tc_delta.get("id", ""),
                            "type": tc_delta.get("type", "function"),
                            "function": {"name": "", "arguments": ""},
                        }
                    acc = tool_calls_acc[idx]
                    if tc_delta.get("id"):
                        acc["id"] = tc_delta["id"]
                    fn_delta = tc_delta.get("function", {})
                    wire_evidence["tool_call_fragments"].append(
                        {
                            "arrival": len(wire_evidence["tool_call_fragments"]) + 1,
                            "sse_event_arrival": event_arrival,
                            "index": idx,
                            "id_fragment": tc_delta.get("id", ""),
                            "type_fragment": tc_delta.get("type", ""),
                            "name_fragment": fn_delta.get("name", ""),
                            "arguments_fragment": fn_delta.get("arguments", ""),
                        }
                    )
                    if fn_delta.get("name"):
                        acc["function"]["name"] += fn_delta["name"]
                    if fn_delta.get("arguments"):
                        acc["function"]["arguments"] += fn_delta["arguments"]
                if tool_calls_acc:
                    protocol_state["tool_calls"] = _tool_call_protocol_summary(
                        list(tool_calls_acc.values())
                    )[0]

        if not saw_done and not finish_reason:
            error = httpx.RemoteProtocolError(
                "provider stream ended without a completion marker",
                request=stream_request,
            )
            raise _annotate_stream_exception(error, protocol_state)
        pending_visible_content = content_gate.finish()
        if pending_visible_content and on_stream_event:
            await on_stream_event(
                StreamEvent(
                    kind=KIND_TEXT_DELTA,
                    summary=pending_visible_content,
                )
            )
        full_text = "".join(text_chunks)
        reasoning_content = "".join(reasoning_chunks)
        tool_calls = list(tool_calls_acc.values()) if tool_calls_acc else None
        comp_details = stream_usage.get("completion_tokens_details") or {}
        result = _with_deepseek_cache_usage(
            _with_reasoning_content(
                _APIResult(
                    text=full_text,
                    tool_calls=tool_calls,
                    finish_reason=finish_reason or None,
                    prompt_tokens=stream_usage.get("prompt_tokens", 0),
                    completion_tokens=stream_usage.get("completion_tokens", 0),
                    thinking_tokens=comp_details.get("reasoning_tokens", 0),
                    raw_finish_reason=(
                        finish_reason if finish_reason_present else raw_finish_reason
                    ),
                    finish_reason_present=finish_reason_present,
                    finish_reason_source=(
                        "provider"
                        if finish_reason_present
                        else (
                            "provider_null"
                            if finish_reason_field_seen
                            else "missing"
                        )
                    ),
                    provider_response_id=provider_response_id,
                    transport_request_id=transport_request_id,
                    transport_complete=True,
                    transport_state=(
                        "done_marker" if saw_done else "eof_after_finish_reason"
                    ),
                    stream_done=saw_done,
                    stream_eof=not saw_done,
                    reasoning_state=(
                        "available" if reasoning_content else "unavailable"
                    ),
                    wire_evidence=wire_evidence,
                ),
                reasoning_content,
            ),
            stream_usage,
        )
        return self._apply_text_tool_compatibility(
            result,
            payload,
            actual_model=actual_model,
            system_fingerprint=system_fingerprint,
        )

    async def generate_response(
        self,
        prompt,
        request_id,
        is_retry=False,
        silent=False,
        on_stream_event=None,
        request_content=None,
        continuation_messages=None,
        resume_pending_tools=False,
        deferred_followups=None,
        continuation_request_content=False,
        provider_call_limit=None,
        before_provider_call=None,
        transient_images=None,
        history_messages=None,
    ):
        return await super().generate_response(
            prompt,
            request_id,
            is_retry=is_retry,
            silent=silent,
            on_stream_event=on_stream_event,
            request_content=request_content,
            continuation_messages=continuation_messages,
            **({"resume_pending_tools": True} if resume_pending_tools else {}),
            **({"deferred_followups": deferred_followups} if deferred_followups else {}),
            **({"continuation_request_content": True} if continuation_request_content else {}),
            provider_call_limit=provider_call_limit,
            before_provider_call=before_provider_call,
            transient_images=transient_images,
            history_messages=history_messages,
        )
# HASHI-Fingerprint: hfp_7a133652f45647d1818e652ac7bfeb1d
