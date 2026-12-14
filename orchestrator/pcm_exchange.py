"""HASHI PCM OpenAI-Compatible Exchange v1.0: export, import parse, preview, apply.

The exchange document is a plain UTF-8 JSON file that a human can read and edit:

    {
      "format": "hashi-pcm-export",
      "version": "1.0",
      "source": {"kind": "...", "agent": "...", "instance": "..."},
      "exported_at": "2026-12-14T...Z",
      "messages": [{"role": "system", "content": "..."}],
      "message_metadata": [{"kind": "persona", "block": "persona"}]
    }

``messages[]`` stays inside the OpenAI Chat Completions message vocabulary and
``message_metadata[]`` carries the HASHI extension, so the two never collide.
Nothing here re-implements PCM: export reads an existing ``agent.md`` through
:mod:`orchestrator.pcm`, import writes through
:func:`orchestrator.agent_pcm_edit.replace_agent_pcm`, which is the same
compare-and-swap the manual editor uses.

Deliberate exclusions: no vectors, no secrets, no forgotten or deleted memory,
and imported external instructions never become HASHI system instructions.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

FORMAT = "hashi-pcm-export"
VERSION = "1.0"
SUPPORTED_MAJOR = 1

#: Blocks carried by the exchange document. ``hcc`` is a derived context cache
#: and is never exported.
EXPORTABLE_BLOCKS = ("persona", "system", "memory")

ROLE_ALIASES = {
    "system": "system",
    "developer": "system",
    "user": "user",
    "human": "user",
    "assistant": "assistant",
    "ai": "assistant",
    "model": "assistant",
}

MAX_UPLOAD_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 200
MAX_ARCHIVE_UNCOMPRESSED = 32 * 1024 * 1024
MAX_MESSAGES = 5000
MAX_MESSAGE_CHARS = 100_000
MAX_TOTAL_CHARS = 4_000_000

_TOP_LEVEL_FIELDS = frozenset(
    {"format", "version", "source", "exported_at", "messages", "message_metadata"}
)
_METADATA_FIELDS = frozenset({"kind", "block", "role", "message_id", "title"})
_INSTRUCTION_KINDS = frozenset({"persona", "instructions"})
_LABEL_RE = re.compile(
    r"^(user|human|assistant|ai|model|system|you|gemini|claude|chatgpt|"
    r"用户|我|助手|系统|你|使用者)\s*[:：]\s*",
    re.IGNORECASE,
)
_LABEL_ROLE = {
    "user": "user", "human": "user", "我": "user", "用户": "user", "你": "user",
    "使用者": "user",
    "assistant": "assistant", "ai": "assistant", "model": "assistant",
    "gemini": "assistant", "claude": "assistant", "chatgpt": "assistant",
    "助手": "assistant",
    "system": "system", "系统": "system", "you": "user",
}


class PcmExchangeError(ValueError):
    """A rejected exchange document, upload, or import plan."""

    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _fail(code: str, message: str, *, status: int = 400) -> PcmExchangeError:
    return PcmExchangeError(code, message, status=status)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalise_text(text: str) -> str:
    """Collapse whitespace so the same memory written twice deduplicates once."""
    return re.sub(r"\s+", " ", text).strip().casefold()


# --------------------------------------------------------------------------- export


def build_export(
    blocks: Mapping[str, str],
    *,
    agent: str,
    instance: str = "",
    source_kind: str = "hashi-pcm-agent",
    exported_at: str | None = None,
    generator: str = "HASHI PCM Exchange v1.0",
) -> dict[str, Any]:
    """Build one exchange document from PCM block bodies (no file access)."""
    messages: list[dict[str, Any]] = []
    metadata: list[dict[str, Any]] = []
    kinds = {"persona": "persona", "system": "instructions", "memory": "memory"}
    for block in EXPORTABLE_BLOCKS:
        body = str(blocks.get(block) or "").strip()
        if not body:
            continue
        messages.append({"role": "system", "content": body})
        metadata.append({"kind": kinds[block], "block": block})
    return {
        "format": FORMAT,
        "version": VERSION,
        "source": {
            "kind": source_kind,
            "agent": str(agent or ""),
            "instance": str(instance or ""),
            "generator": generator,
        },
        "exported_at": exported_at or _now(),
        "messages": messages,
        "message_metadata": metadata,
    }


def export_agent(
    workspace_dir: str,
    *,
    agent: str,
    instance: str = "",
    exported_at: str | None = None,
) -> dict[str, Any]:
    """Read the canonical ``agent.md`` and return the exchange document."""
    from orchestrator.pcm import canonical_agent_md, load_pcm_document

    path = canonical_agent_md(workspace_dir)
    document = load_pcm_document(path, workspace_dir=workspace_dir)
    blocks = {
        "persona": document.persona,
        "system": document.system,
        "memory": document.memory,
    }
    export = build_export(blocks, agent=agent, instance=instance, exported_at=exported_at)
    export["source"]["pcm_sha256"] = document.content_sha256
    return export


def render_export(document: Mapping[str, Any]) -> str:
    """Serialise an export as human-readable UTF-8 JSON with a trailing newline."""
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


# ---------------------------------------------------------------------- validation


def _message_text(content: Any, index: int) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
                continue
            if not isinstance(part, Mapping):
                raise _fail("exchange_message_invalid", f"messages[{index}].content part is not an object")
            if str(part.get("type") or "text") not in {"text", "input_text", "output_text"}:
                raise _fail("exchange_message_invalid", f"messages[{index}].content part type is not text")
            text = part.get("text")
            if not isinstance(text, str):
                raise _fail("exchange_message_invalid", f"messages[{index}].content part has no text")
            parts.append(text)
        return "".join(parts)
    raise _fail("exchange_message_invalid", f"messages[{index}].content must be a string")


def _check_version(version: Any) -> None:
    if not isinstance(version, str) or not version.strip():
        raise _fail("exchange_version_unsupported", "version is missing")
    parts = version.strip().split(".")
    try:
        major = int(parts[0])
    except (TypeError, ValueError):
        raise _fail("exchange_version_unsupported", f"version {version!r} is not a semantic version")
    if major != SUPPORTED_MAJOR:
        raise _fail("exchange_version_unsupported", f"version {version!r} is not supported by this HASHI")


def validate_document(payload: Any) -> dict[str, Any]:
    """Validate one exchange document and return its normalised form."""
    if not isinstance(payload, Mapping):
        raise _fail("exchange_format_invalid", "document must be a JSON object")
    unknown = sorted(set(payload) - _TOP_LEVEL_FIELDS)
    if unknown:
        raise _fail("exchange_unknown_field", f"unsupported top-level field: {unknown[0]}")
    if payload.get("format") != FORMAT:
        raise _fail("exchange_format_invalid", "format must be hashi-pcm-export")
    _check_version(payload.get("version"))

    messages = payload.get("messages")
    metadata = payload.get("message_metadata")
    if not isinstance(messages, list):
        raise _fail("exchange_format_invalid", "messages must be a list")
    if metadata is None:
        metadata = [{} for _ in messages]
    if not isinstance(metadata, list):
        raise _fail("exchange_format_invalid", "message_metadata must be a list")
    if len(metadata) != len(messages):
        raise _fail("exchange_format_invalid", "message_metadata must align with messages")
    if len(messages) > MAX_MESSAGES:
        raise _fail("exchange_too_large", f"messages exceeds {MAX_MESSAGES} entries", status=413)

    total = 0
    clean_messages: list[dict[str, Any]] = []
    clean_metadata: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            raise _fail("exchange_message_invalid", f"messages[{index}] is not an object")
        role = ROLE_ALIASES.get(str(message.get("role") or "").strip().lower())
        if role is None:
            raise _fail("exchange_message_invalid", f"messages[{index}].role is not a chat role")
        text = _message_text(message.get("content"), index)
        if not text.strip():
            raise _fail("exchange_message_invalid", f"messages[{index}].content is empty")
        if len(text) > MAX_MESSAGE_CHARS:
            raise _fail("exchange_too_large", f"messages[{index}].content exceeds {MAX_MESSAGE_CHARS} chars", status=413)
        total += len(text)
        if total > MAX_TOTAL_CHARS:
            raise _fail("exchange_too_large", "document text is too large", status=413)
        clean: dict[str, Any] = {"role": role, "content": text}
        name = message.get("name")
        if isinstance(name, str) and name.strip():
            clean["name"] = name.strip()[:120]
        clean_messages.append(clean)

        meta = metadata[index]
        if not isinstance(meta, Mapping):
            raise _fail("exchange_metadata_invalid", f"message_metadata[{index}] is not an object")
        extra = sorted(set(meta) - _METADATA_FIELDS)
        if extra:
            raise _fail("exchange_metadata_invalid", f"unsupported metadata field: {extra[0]}")
        clean_meta: dict[str, Any] = {}
        for key in ("kind", "block", "role", "message_id", "title"):
            value = meta.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                raise _fail("exchange_metadata_invalid", f"message_metadata[{index}].{key} must be a string")
            clean_meta[key] = value[:200]
        clean_metadata.append(clean_meta)

    source = payload.get("source") or {}
    if not isinstance(source, Mapping):
        raise _fail("exchange_format_invalid", "source must be an object")
    exported_at = payload.get("exported_at")
    if exported_at is not None and not isinstance(exported_at, str):
        raise _fail("exchange_format_invalid", "exported_at must be a string")
    return {
        "format": FORMAT,
        "version": str(payload.get("version")),
        "source": dict(source),
        "exported_at": exported_at or "",
        "messages": clean_messages,
        "message_metadata": clean_metadata,
    }


# -------------------------------------------------------------------- import parse


@dataclass
class ParsedImport:
    """A parsed import, either a validated HASHI document or converted text."""

    origin: str
    document: dict[str, Any]
    notes: list[str] = field(default_factory=list)


def _from_openai(payload: Mapping[str, Any]) -> dict[str, Any]:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise _fail("exchange_format_invalid", "messages must be a list")
    return validate_document(
        {
            "format": FORMAT,
            "version": VERSION,
            "source": {"kind": "openai-messages"},
            "exported_at": "",
            "messages": messages,
            "message_metadata": [{} for _ in messages],
        }
    )


def _chatgpt_conversations(payload: Any) -> list[dict[str, Any]]:
    """Flatten a ChatGPT ``conversations.json`` export into chat messages."""
    conversations = payload if isinstance(payload, list) else payload.get("conversations")
    if not isinstance(conversations, list):
        raise _fail("exchange_format_invalid", "conversations export is not a list")
    out: list[dict[str, Any]] = []
    for conversation in conversations:
        if not isinstance(conversation, Mapping):
            continue
        title = str(conversation.get("title") or "")[:200]
        mapping = conversation.get("mapping")
        nodes: list[tuple[float, dict[str, Any]]] = []
        if isinstance(mapping, Mapping):
            for node in mapping.values():
                if not isinstance(node, Mapping):
                    continue
                message = node.get("message")
                if not isinstance(message, Mapping):
                    continue
                author = message.get("author") or {}
                role = ROLE_ALIASES.get(str(author.get("role") or "").strip().lower())
                if role is None:
                    continue
                content = message.get("content") or {}
                parts = content.get("parts") if isinstance(content, Mapping) else None
                text = _message_text(parts if parts is not None else content, 0) if parts is not None else ""
                if not text.strip():
                    continue
                created = message.get("create_time")
                created = float(created) if isinstance(created, (int, float)) else 0.0
                nodes.append((created, {"role": role, "content": text, "_title": title}))
        elif isinstance(conversation.get("messages"), list):
            for message in conversation["messages"]:
                if not isinstance(message, Mapping):
                    continue
                role = ROLE_ALIASES.get(str(message.get("role") or "").strip().lower())
                if role is None:
                    continue
                text = _message_text(message.get("content"), 0)
                if text.strip():
                    nodes.append((0.0, {"role": role, "content": text, "_title": title}))
        nodes.sort(key=lambda item: item[0])
        out.extend(node for _, node in nodes)
    return out


def _from_chatgpt(payload: Any) -> dict[str, Any]:
    nodes = _chatgpt_conversations(payload)
    if not nodes:
        raise _fail("exchange_format_invalid", "no chat messages found in the conversations export")
    messages = [{"role": n["role"], "content": n["content"]} for n in nodes]
    metadata = [{"kind": "transcript", "title": n["_title"]} for n in nodes]
    return validate_document(
        {
            "format": FORMAT,
            "version": VERSION,
            "source": {"kind": "chatgpt-export"},
            "exported_at": "",
            "messages": messages,
            "message_metadata": metadata,
        }
    )


def _from_text(text: str, *, origin: str) -> dict[str, Any]:
    """Split a pasted transcript on role labels; anything else is one user turn."""
    messages: list[dict[str, Any]] = []
    current_role: str | None = None
    buffer: list[str] = []

    def flush() -> None:
        nonlocal current_role, buffer
        body = "\n".join(buffer).strip()
        if body:
            messages.append({"role": current_role or "user", "content": body})
        buffer = []

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        match = _LABEL_RE.match(line)
        if match:
            flush()
            label = match.group(1).lower()
            current_role = _LABEL_ROLE.get(label, "user")
            buffer = [line[match.end():]]
            continue
        buffer.append(line)
    flush()
    if not messages:
        raise _fail("exchange_format_invalid", "the uploaded text is empty")
    if len(messages) == 1 and messages[0]["role"] == "user":
        messages[0]["role"] = "user"
    return validate_document(
        {
            "format": FORMAT,
            "version": VERSION,
            "source": {"kind": origin},
            "exported_at": "",
            "messages": messages,
            "message_metadata": [{"kind": "transcript"} for _ in messages],
        }
    )


def _decode(data: bytes | str) -> str:
    if isinstance(data, str):
        return data
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _fail("exchange_encoding_invalid", "the upload is not valid UTF-8")


def parse_import(data: bytes | str, *, filename: str = "") -> ParsedImport:
    """Parse a HASHI export, an OpenAI payload, a ChatGPT export, or plain text."""
    text = _decode(data)
    if not text.strip():
        raise _fail("exchange_format_invalid", "the upload is empty")
    stripped = text.lstrip()
    if stripped[:1] in "{[":
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise _fail("exchange_format_invalid", f"invalid JSON: {exc.msg}")
        if isinstance(payload, Mapping) and payload.get("format") == FORMAT:
            notes = ["imported as a HASHI PCM exchange document"]
            return ParsedImport("hashi-json", validate_document(payload), notes)
        if isinstance(payload, Mapping) and isinstance(payload.get("messages"), list):
            return ParsedImport("openai-messages", _from_openai(payload), ["imported as an OpenAI messages payload"])
        if isinstance(payload, list) or (isinstance(payload, Mapping) and "conversations" in payload):
            return ParsedImport("chatgpt-export", _from_chatgpt(payload), ["imported as a ChatGPT conversations export"])
        raise _fail("exchange_format_invalid", "JSON upload is not a HASHI, OpenAI, or ChatGPT export")
    origin = "plain-text"
    lowered = text.lower()
    if "gemini" in lowered[:2000]:
        origin = "gemini-text"
    elif "claude" in lowered[:2000]:
        origin = "claude-text"
    return ParsedImport(origin, _from_text(text, origin=origin), [f"imported as {origin}"])


# ------------------------------------------------------------------- archive read


def read_upload(data: bytes, filename: str = "") -> tuple[bytes, str]:
    """Accept plain files and ZIP archives, rejecting traversal and zip bombs."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise _fail("exchange_upload_too_large", f"upload exceeds {MAX_UPLOAD_BYTES} bytes", status=413)
    if not (data[:2] == b"PK" or filename.lower().endswith(".zip")):
        return data, filename
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise _fail("exchange_archive_invalid", "the ZIP archive cannot be read")
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise _fail("exchange_archive_invalid", "the ZIP archive has too many entries", status=413)
        names: list[str] = []
        for info in infos:
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise _fail("exchange_archive_unsafe_path", f"absolute path in archive: {name}")
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if any(part == ".." for part in parts):
                raise _fail("exchange_archive_unsafe_path", f"path traversal in archive: {name}")
            if info.file_size > MAX_ARCHIVE_UNCOMPRESSED:
                raise _fail("exchange_archive_invalid", "archive entry is too large", status=413)
            names.append(name)
        if sum(info.file_size for info in infos) > MAX_ARCHIVE_UNCOMPRESSED:
            raise _fail("exchange_archive_invalid", "the ZIP archive expands too far", status=413)
        wanted = next((n for n in names if n.lower().endswith(("conversations.json", "export.json", ".json", ".md", ".txt"))), None)
        if wanted is None:
            raise _fail("exchange_archive_invalid", "the archive has no importable file")
        with archive.open(wanted) as handle:
            payload = handle.read(MAX_ARCHIVE_UNCOMPRESSED + 1)
        if len(payload) > MAX_ARCHIVE_UNCOMPRESSED:
            raise _fail("exchange_archive_invalid", "archive entry is too large", status=413)
        return payload, wanted


# ------------------------------------------------------------------ plan and apply


def _is_instruction(role: str, meta: Mapping[str, Any]) -> bool:
    """Only system prose is an instruction; a memory block is data, not authority.

    A HASHI export labels its memory block with ``kind="memory"`` even though it
    travels as a system-role message, so that it can be carried in an OpenAI
    request without pretending to be user speech. Any other system-role message,
    including every external document, stays instruction-class and is never
    applied automatically.
    """
    if role != "system":
        return False
    return str(meta.get("kind") or "").strip() != "memory"


def _existing_norms(existing_memory: str) -> set[str]:
    seen = {normalise_text(existing_memory)} if existing_memory.strip() else set()
    for line in existing_memory.splitlines():
        cleaned = normalise_text(line.lstrip("-* \t"))
        if cleaned:
            seen.add(cleaned)
    return seen


def build_plan(
    document: Mapping[str, Any],
    *,
    existing_memory: str = "",
    accept_instructions: bool = False,
    origin: str = "",
) -> dict[str, Any]:
    """Decide, per message, whether it adds, duplicates, conflicts, or is blocked."""
    document = validate_document(document)
    seen = _existing_norms(existing_memory)
    items: list[dict[str, Any]] = []
    additions: list[dict[str, Any]] = []
    counts = {"add": 0, "duplicate": 0, "conflict": 0, "blocked": 0}

    for index, message in enumerate(document["messages"]):
        meta = document["message_metadata"][index]
        text = message["content"]
        norm = normalise_text(text)
        entry = _digest(text)
        item = {
            "index": index,
            "role": message["role"],
            "kind": str(meta.get("kind") or "transcript"),
            "title": str(meta.get("title") or ""),
            "chars": len(text),
            "sha256": entry,
        }
        if _is_instruction(message["role"], meta) and not accept_instructions:
            item["action"] = "blocked"
            item["reason"] = "external_instructions_not_applied"
            counts["blocked"] += 1
        elif norm in seen:
            item["action"] = "duplicate"
            item["reason"] = "already_in_memory"
            counts["duplicate"] += 1
        else:
            seen.add(norm)
            item["action"] = "add"
            counts["add"] += 1
            additions.append(
                {
                    "index": index,
                    "sha256": entry,
                    "role": message["role"],
                    "kind": "instructions" if _is_instruction(message["role"], meta) else "memory",
                    "text": text,
                }
            )
        items.append(item)

    if accept_instructions:
        for item in items:
            if item.get("reason") == "external_instructions_not_applied":
                item.pop("reason", None)
                if item["action"] == "blocked":
                    item["action"] = "add"
                    counts["blocked"] -= 1
                    counts["add"] += 1
    plan_token = _digest(json.dumps([i["sha256"] for i in items] + [counts["add"], origin], sort_keys=True))
    return {
        "ok": True,
        "origin": origin,
        "source": dict(document.get("source") or {}),
        "plan_token": plan_token,
        "counts": counts,
        "items": items,
        "additions": additions,
        "instructions_blocked": counts["blocked"],
        "notes": [
            "external system and persona messages never become HASHI instructions; "
            "they are parked as memory text unless an operator copies them by hand",
        ]
        if counts["blocked"]
        else [],
    }


def _render_additions(additions: Iterable[Mapping[str, Any]], *, origin: str) -> str:
    block: list[str] = []
    for add in additions:
        label = "imported instructions (not active)" if add["kind"] == "instructions" else f"imported from {origin or 'file'}"
        block.append(f"### {label} #{int(add['index']) + 1:03d} ({add['role']})\n{str(add['text']).strip()}")
    return "\n\n".join(block)


def apply_plan(
    plan: Mapping[str, Any],
    *,
    workspace_dir: str,
    expected_revision: str,
    origin: str = "",
    plan_token: str | None = None,
) -> dict[str, Any]:
    """Append the planned additions through the canonical PCM compare-and-swap."""
    from orchestrator.agent_pcm_edit import read_agent_pcm, replace_agent_pcm
    from orchestrator.pcm import pcm_block_body_span

    additions = plan.get("additions")
    if not isinstance(additions, list):
        raise _fail("exchange_plan_invalid", "plan has no additions")
    if plan_token is not None and str(plan_token) != str(plan.get("plan_token") or ""):
        raise _fail("exchange_plan_stale", "the previewed plan no longer matches this upload")
    current = read_agent_pcm(workspace_dir)
    if expected_revision and str(current.get("revision")) != str(expected_revision):
        raise _fail("pcm_conflict", "agent.md changed since the preview; reload and preview again", status=409)
    if not additions:
        return {
            "ok": True,
            "applied": 0,
            "duplicates": int((plan.get("counts") or {}).get("duplicate") or 0),
            "blocked": int((plan.get("counts") or {}).get("blocked") or 0),
            "revision": str(current.get("revision")),
        }
    body = _render_additions(additions, origin=origin)
    text = str(current.get("content") or "")
    span = pcm_block_body_span(text, "memory")
    if span is None:
        raise _fail("pcm_block_missing", "agent.md has no memory block to import into", status=409)
    start, end = span
    existing_body = text[start:end].rstrip()
    merged_body = (existing_body + "\n\n" + body).strip() + "\n"
    merged = text[:start] + merged_body + text[end:]
    result = replace_agent_pcm(workspace_dir, str(current.get("revision")), merged)
    return {
        "ok": True,
        "applied": len(additions),
        "duplicates": int((plan.get("counts") or {}).get("duplicate") or 0),
        "blocked": int((plan.get("counts") or {}).get("blocked") or 0),
        "revision": str(result.get("revision")),
    }
