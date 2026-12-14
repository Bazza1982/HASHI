"""HASHI PCM OpenAI-Compatible Exchange v1.0: export, import parse, preview, apply.

The exchange document is a plain UTF-8 JSON file that a human can read and edit:

    {
      "format": "hashi.pcm.openai-compatible",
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
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

FORMAT = "hashi.pcm.openai-compatible"
VERSION = "1.0"
SUPPORTED_MAJOR = 1

#: Blocks carried by the exchange document. ``hcc`` is a derived context cache
#: and is never exported.
EXPORTABLE_BLOCKS = ("persona", "system", "memory")

#: The PRD default: an ordinary export carries the user's own portable knowledge
#: (long-term memory plus the Memory+ notebook and wiki).  Persona and system
#: instructions are authority-bearing, so they travel only when a caller names
#: them explicitly through ``include``.
DEFAULT_EXPORT_BLOCKS = ("memory", "memory_plus")
INCLUDE_ALIASES = {"persona": "persona", "sys": "system", "system": "system",
                   "memory": "memory", "memory_plus": "memory_plus",
                   "notebook": "memory_plus", "wiki": "memory_plus"}

MEMORY_PLUS_NOTEBOOK = "memory/memory_plus_notepad.md"
MEMORY_PLUS_WIKI = "memory/memory_plus_wiki"

#: Long-term memory and the Memory+ pages travel as *background data*: they are
#: user-role messages so that reading ``messages[]`` straight through an OpenAI
#: client never turns them into system instructions.
_BLOCK_ORDER = ("memory", "notebook", "wiki", "persona", "system")
_BLOCK_ROLE = {"memory": "user", "notebook": "user", "wiki": "user",
               "persona": "system", "system": "system"}
_BLOCK_KIND = {"memory": "memory", "notebook": "notebook", "wiki": "wiki",
               "persona": "persona", "system": "instructions"}

#: Credential-shaped text never leaves the machine, even when an operator asks
#: for a full export: an exchange file is meant to be copied around by hand.
SENSITIVE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghs|ghu)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|secret|password)\b\s*[:=]\s*\S{8,}"),
)
REDACTION = "[redacted]"


def redact_sensitive(text: str) -> tuple[str, int]:
    """Drop credential-shaped strings and report how many were removed."""
    if not text:
        return "", 0
    removed = 0
    out = str(text)
    for pattern in SENSITIVE_PATTERNS:
        out, hits = pattern.subn(REDACTION, out)
        removed += int(hits)
    return out, removed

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
MESSAGE_CHUNK_CHARS = 90_000
"""Export parts stay well inside MAX_MESSAGE_CHARS so each part re-imports."""

_TOP_LEVEL_FIELDS = frozenset(
    {"format", "version", "source", "exported_at", "messages", "message_metadata"}
)
_METADATA_FIELDS = frozenset(
    {
        "kind",
        "block",
        "role",
        "message_id",
        "message_ids",
        "title",
        "titles",
        "part",
        "parts",
    }
)


_PROVENANCE_RE = re.compile(r"^\s*<!--\s*hashi-pcm-exchange(?::\s*(?P<body>.*?))?\s*-->\s*$")


def _provenance_marker(payload: Mapping[str, Any]) -> str:
    """One inert comment that carries exchange provenance inside the memory text."""
    return (
        "<!-- hashi-pcm-exchange: "
        + json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)
        + " -->"
    )


def split_provenance(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Strip provenance markers from a block body and return them separately."""
    kept: list[str] = []
    markers: list[dict[str, Any]] = []
    for line in str(text).splitlines():
        match = _PROVENANCE_RE.match(line)
        if match is None:
            kept.append(line)
            continue
        raw = (match.group("body") or "").strip()
        payload: Any = None
        if raw:
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = None
        if isinstance(payload, dict):
            markers.append(payload)
        elif raw:
            kept.append(line)
    return "\n".join(kept).strip("\n"), markers


def merge_provenance(markers: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Group markers into per-document records without inventing absent fields."""
    records: list[dict[str, Any]] = []
    for marker in markers:
        payload = dict(marker)
        source = payload.get("source")
        if isinstance(source, Mapping):
            records.append({"source": dict(source), "entries": []})
            continue
        entry = {key: payload[key] for key in ("message_id", "title") if payload.get(key)}
        if not entry:
            continue
        if not records:
            records.append({"source": {}, "entries": []})
        records[-1]["entries"].append(entry)
    return records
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


def _split_body(body: str, budget: int = MESSAGE_CHUNK_CHARS) -> list[str]:
    """Split one block body into parts a reader can import on its own.

    A Wiki page can be far larger than the per-message limit, so an export
    must never hand over a document the importer has to refuse.
    """
    if len(body) <= budget:
        return [body]
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in body.splitlines():
        while len(line) > budget:
            if current:
                chunks.append("\n".join(current))
                current, size = [], 0
            chunks.append(line[:budget])
            line = line[budget:]
        if current and size + len(line) + 1 > budget:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return [chunk for chunk in chunks if chunk.strip()]


def _message_id(block: str, part: int, body: str) -> str:
    """A stable identity for an exported part, so a re-export can be diffed."""
    return f"hashi-{block}-{part:03d}-{_digest(body)[:12]}"


def build_export(
    blocks: Mapping[str, str],
    *,
    agent: str,
    instance: str = "",
    source_kind: str = "hashi-pcm-agent",
    exported_at: str | None = None,
    generator: str = "HASHI PCM Exchange v1.0",
    redactions: int = 0,
    omissions: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build one exchange document from PCM block bodies (no file access)."""
    messages: list[dict[str, Any]] = []
    imported: list[dict[str, Any]] = []
    metadata: list[dict[str, Any]] = []
    for block in _BLOCK_ORDER:
        body = str(blocks.get(block) or "").strip()
        if not body:
            continue
        parts = _split_body(body)
        for index, chunk in enumerate(parts):
            found: list[dict[str, Any]] = []
            if block == "memory":
                chunk, found = split_provenance(chunk)
                imported.extend(found)
                if not chunk.strip():
                    continue
            entry: dict[str, Any] = {
                "kind": _BLOCK_KIND[block],
                "block": block,
                "part": index + 1,
                "parts": len(parts),
            }
            known = [str(m["message_id"]) for m in found if m.get("message_id")]
            titles = [str(m["title"]) for m in found if m.get("title")]
            if known:
                entry["message_id"] = known[0]
                entry["message_ids"] = known
            else:
                entry["message_id"] = _message_id(block, index + 1, chunk)
            if titles:
                entry["title"] = titles[0]
                entry["titles"] = titles
            messages.append({"role": _BLOCK_ROLE[block], "content": chunk})
            metadata.append(entry)
    document = {
        "format": FORMAT,
        "version": VERSION,
        "source": {
            "kind": source_kind,
            "agent": str(agent or ""),
            "instance": str(instance or ""),
            "generator": generator,
            "redactions": int(redactions),
            **({"imported": merge_provenance(imported)} if imported else {}),
            **({"omissions": list(omissions)} if omissions else {}),
        },
        "exported_at": exported_at or _now(),
        "messages": messages,
        "message_metadata": metadata,
    }

    # The export must be importable by the very reader that consumes it.
    return validate_document(document)


def normalise_include(include: Iterable[str] | None) -> tuple[str, ...]:
    """Map a caller's ``include`` list onto the blocks an export may carry."""
    if include is None:
        return DEFAULT_EXPORT_BLOCKS
    wanted: list[str] = []
    for raw in include:
        name = INCLUDE_ALIASES.get(str(raw or "").strip().lower())
        if name is None:
            raise _fail("exchange_include_invalid", f"include has an unknown block: {raw}")
        if name not in wanted:
            wanted.append(name)
    return tuple(wanted)


def _inside(root: Path, path: Path) -> bool:
    """True only when the resolved page stays inside the tree as declared.

    The anchor is the declared parent, not the resolved root: a Memory+ root
    that is itself redirected would otherwise carry unrelated files back
    inside the comparison.
    """
    try:
        declared = root.parent.resolve() / root.name
        path.resolve().relative_to(declared)
    except (OSError, ValueError):
        return False
    return True


def _memory_plus_bodies(workspace_dir: str) -> tuple[dict[str, str], list[str]]:
    """Read the Memory+ notebook and wiki pages the PRD calls default knowledge.

    Pages obey the same workspace containment rule as ``agent.md``, and every
    page that cannot be read or is skipped is reported so a partial export
    never looks complete.
    """
    root = Path(workspace_dir)
    memory_root = root / "memory"
    out: dict[str, str] = {}
    omissions: list[str] = []
    notebook = root / MEMORY_PLUS_NOTEBOOK
    try:
        if notebook.is_file():
            if _inside(memory_root, notebook):
                text = notebook.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    out["notebook"] = text
            else:
                omissions.append("notebook: outside the Memory+ tree")
    except OSError as exc:
        omissions.append(f"notebook: unreadable ({type(exc).__name__})")
    pages: list[str] = []
    wiki = root / MEMORY_PLUS_WIKI
    try:
        if wiki.is_dir():
            for path in sorted(wiki.rglob("*.md")):
                relative = path.relative_to(wiki).as_posix()
                if relative.startswith("_forget_restored/"):
                    # Forgotten pages are restored archives, never live memory.
                    continue
                if not _inside(memory_root, path):
                    omissions.append(f"wiki/{relative}: outside the Memory+ tree")
                    continue
                try:
                    if not path.is_file():
                        omissions.append(f"wiki/{relative}: not a regular file")
                        continue
                    body = path.read_text(encoding="utf-8", errors="replace").strip()
                except OSError as exc:
                    omissions.append(f"wiki/{relative}: unreadable ({type(exc).__name__})")
                    continue
                if body:
                    pages.append(f"### {relative}\n{body}")
    except OSError as exc:
        omissions.append(f"wiki: unreadable ({type(exc).__name__})")
    if pages:
        out["wiki"] = "\n\n".join(pages)
    notebook_path = root / MEMORY_PLUS_NOTEBOOK
    if (
        notebook_path.exists()
        and not notebook_path.is_file()
        and not any(item.startswith("notebook/") for item in omissions)
    ):
        omissions.append(f"notebook/{notebook_path.name}: not a regular file")
    wiki_path = root / MEMORY_PLUS_WIKI
    if (
        wiki_path.exists()
        and not wiki_path.is_dir()
        and not any(item.startswith("wiki") for item in omissions)
    ):
        omissions.append(f"wiki/{wiki_path.name}: not a directory")
    return out, omissions


def export_agent(
    workspace_dir: str,
    *,
    agent: str,
    instance: str = "",
    exported_at: str | None = None,
    include: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Read the canonical ``agent.md`` and return the exchange document.

    The default scope is the user's portable knowledge only.  ``persona`` or
    ``system`` must be named explicitly, and every body is passed through
    :func:`redact_sensitive` so credentials never reach the file.
    """
    from orchestrator.pcm import canonical_agent_md, load_pcm_document

    wanted = normalise_include(include)
    path = canonical_agent_md(workspace_dir)
    document = load_pcm_document(path, workspace_dir=workspace_dir)
    blocks: dict[str, str] = {}
    redactions = 0
    if "memory" in wanted:
        body, hits = redact_sensitive(document.memory)
        blocks["memory"] = body
        redactions += hits
    omissions: list[str] = []
    if "memory_plus" in wanted:
        bodies, omissions = _memory_plus_bodies(workspace_dir)
        for block, body in bodies.items():
            cleaned, hits = redact_sensitive(body)
            blocks[block] = cleaned
            redactions += hits
    if "persona" in wanted:
        body, hits = redact_sensitive(document.persona)
        blocks["persona"] = body
        redactions += hits
    if "system" in wanted:
        body, hits = redact_sensitive(document.system)
        blocks["system"] = body
        redactions += hits
    export = build_export(
        blocks,
        agent=agent,
        instance=instance,
        exported_at=exported_at,
        redactions=redactions,
        omissions=omissions,
    )
    export["source"]["pcm_sha256"] = document.content_sha256
    export["source"]["include"] = list(wanted)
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
        raise _fail("exchange_format_invalid", "format must be hashi.pcm.openai-compatible")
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
        for key in ("message_ids", "titles"):
            values = meta.get(key)
            if values is None:
                continue
            if not isinstance(values, (list, tuple)) or not all(
                isinstance(item, str) for item in values
            ):
                raise _fail(
                    "exchange_metadata_invalid",
                    f"message_metadata[{index}].{key} must be a list of strings",
                )
            clean_meta[key] = [item[:200] for item in values][:50]
        for key in ("part", "parts"):
            value = meta.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise _fail(
                    "exchange_metadata_invalid",
                    f"message_metadata[{index}].{key} must be a positive integer",
                )
            clean_meta[key] = value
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


def _from_responses(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten an OpenAI Responses ``input[]`` payload into chat messages."""
    items = payload.get("input")
    if not isinstance(items, list):
        raise _fail("exchange_format_invalid", "input must be a list")
    messages: list[dict[str, Any]] = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})
    for index, item in enumerate(items):
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "user").strip().lower()
        role = ROLE_ALIASES.get(role, "user")
        content = item.get("content")
        if content is None and isinstance(item.get("text"), str):
            content = item["text"]
        if content is None:
            continue
        text = _message_text(content, index)
        if text.strip():
            messages.append({"role": role, "content": text})
    if not messages:
        raise _fail("exchange_format_invalid", "the Responses payload has no messages")
    return validate_document(
        {
            "format": FORMAT,
            "version": VERSION,
            "source": {"kind": "openai-responses"},
            "exported_at": "",
            "messages": messages,
            "message_metadata": [{"kind": "transcript"} for _ in messages],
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
        if isinstance(payload, Mapping) and isinstance(payload.get("input"), list):
            return ParsedImport(
                "openai-responses",
                _from_responses(payload),
                ["imported as an OpenAI Responses input payload"],
            )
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


def read_upload_entries(data: bytes, filename: str = "") -> list[tuple[bytes, str]]:
    """Return every importable payload in an upload (one, or many for a ZIP)."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise _fail("exchange_upload_too_large", f"upload exceeds {MAX_UPLOAD_BYTES} bytes", status=413)
    if not (data[:2] == b"PK" or filename.lower().endswith(".zip")):
        return [(data, filename)]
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
        wanted = [n for n in names if n.lower().endswith(("conversations.json", "export.json", ".json", ".md", ".txt"))]
        if not wanted:
            raise _fail("exchange_archive_invalid", "the archive has no importable file")
        entries: list[tuple[bytes, str]] = []
        for name in wanted:
            with archive.open(name) as handle:
                payload = handle.read(MAX_ARCHIVE_UNCOMPRESSED + 1)
            if len(payload) > MAX_ARCHIVE_UNCOMPRESSED:
                raise _fail("exchange_archive_invalid", "archive entry is too large", status=413)
            entries.append((payload, name))
        # Hand every importable entry back so a multi-volume export is not
        # silently reduced to its first file.
        return entries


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


def _existing_lines(existing_memory: str) -> list[str]:
    """The ordered, normalised lines a landed entry can be matched against."""
    return [
        line
        for line in (
            normalise_text(raw.lstrip("-* \t")) for raw in existing_memory.splitlines()
        )
        if line
    ]


def _already_present(existing: list[str], lines: list[str]) -> bool:
    """True only when the entry landed as one contiguous run of lines.

    The same lines in another order are a different entry: a two-step note
    written down in reverse is new content, not a duplicate.
    """
    if not lines or len(lines) > len(existing):
        return False
    for start in range(len(existing) - len(lines) + 1):
        if existing[start : start + len(lines)] == lines:
            return True
    return False


def build_plan(
    document: Mapping[str, Any],
    *,
    existing_memory: str = "",
    accept_instructions: bool = False,
    origin: str = "",
    target: str = "",
    revision: str = "",
) -> dict[str, Any]:
    """Decide, per message, whether it adds, duplicates, conflicts, or is blocked."""
    document = validate_document(document)
    seen = _existing_norms(existing_memory)
    existing = _existing_lines(existing_memory)
    items: list[dict[str, Any]] = []
    additions: list[dict[str, Any]] = []
    counts = {"add": 0, "duplicate": 0, "conflict": 0, "blocked": 0}

    for index, message in enumerate(document["messages"]):
        meta = document["message_metadata"][index]
        text = message["content"]
        norm = normalise_text(text)
        lines = [normalise_text(line.lstrip("-* \t")) for line in text.splitlines()]
        lines = [line for line in lines if line]
        entry = _digest(text)
        item = {
            "index": index,
            "role": message["role"],
            "kind": str(meta.get("kind") or "transcript"),
            "title": str(meta.get("title") or ""),
            "chars": len(text),
            "sha256": entry,
            "message_id": str(meta.get("message_id") or ""),
        }
        if _is_instruction(message["role"], meta) and not accept_instructions:
            item["action"] = "blocked"
            item["reason"] = "external_instructions_not_applied"
            counts["blocked"] += 1
        elif norm in seen or _already_present(existing, lines):
            # A note that already landed as one contiguous run is the same note:
            # a second import of a multi-line paste must not append it again.
            item["action"] = "duplicate"
            item["reason"] = "already_in_memory"
            counts["duplicate"] += 1
        else:
            seen.add(norm)
            existing.extend(lines)
            item["action"] = "add"
            counts["add"] += 1
            additions.append(
                {
                    "index": index,
                    "sha256": entry,
                    "role": message["role"],
                    "kind": "instructions" if _is_instruction(message["role"], meta) else "memory",
                    "text": text,
                    "message_id": str(meta.get("message_id") or ""),
                    "title": str(meta.get("title") or ""),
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
    plan_token = _digest(
        json.dumps(
            {
                "target": str(target or ""),
                "revision": str(revision or ""),
                "origin": origin,
                "actions": [[str(i["action"]), str(i["sha256"])] for i in items],
                "add": int(counts["add"]),
            },
            sort_keys=True,
        )
    )
    return {
        "ok": True,
        "origin": origin,
        "target": str(target or ""),
        "revision": str(revision or ""),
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


def _render_additions(
    additions: Iterable[Mapping[str, Any]],
    *,
    origin: str,
    source: Mapping[str, Any] | None = None,
) -> str:
    block: list[str] = []
    if source:
        block.append(_provenance_marker({"source": dict(source)}))
    for add in additions:
        label = "imported instructions (not active)" if add["kind"] == "instructions" else f"imported from {origin or 'file'}"
        header = f"### {label} #{int(add['index']) + 1:03d} ({add['role']})"
        carried = {key: add[key] for key in ("message_id", "title") if add.get(key)}
        if carried:
            header = header + chr(10) + _provenance_marker(carried)
        block.append(header + chr(10) + str(add["text"]).strip())
    return (chr(10) * 2).join(block)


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
    body = _render_additions(additions, origin=origin, source=plan.get("source") or {})
    text = str(current.get("content") or "")
    span = pcm_block_body_span(text, "memory")
    if span is None:
        # A legal agent.md may carry persona and sys only; the first import then
        # creates the memory block instead of refusing to write anything.
        merged = text.rstrip("\n") + "\n\n[memory]\n" + body.rstrip("\n") + "\n[memory_end]\n"
    else:
        start, end = span
        existing_body = text[start:end].rstrip()
        merged_body = (existing_body + "\n\n" + body).strip() + "\n"
        merged = text[:start] + merged_body + text[end:]
    from orchestrator.agent_pcm_edit import MAX_AGENT_PCM_BYTES

    encoded = merged.encode("utf-8")
    if len(encoded) > MAX_AGENT_PCM_BYTES:
        raise _fail(
            "exchange_pcm_too_large",
            f"agent.md would be {len(encoded)} bytes, over the "
            f"{MAX_AGENT_PCM_BYTES}-byte canonical limit; import fewer "
            "blocks or leave the wiki pages in Memory+",
            status=413,
        )
    result = replace_agent_pcm(workspace_dir, str(current.get("revision")), merged)
    return {
        "ok": True,
        "applied": len(additions),
        "duplicates": int((plan.get("counts") or {}).get("duplicate") or 0),
        "blocked": int((plan.get("counts") or {}).get("blocked") or 0),
        "revision": str(result.get("revision")),
    }


def read_upload(data: bytes, filename: str = "") -> tuple[bytes, str]:
    """Return the single payload of an upload; the first entry of a ZIP."""
    entries = read_upload_entries(data, filename)
    return entries[0]


def _merge_documents(documents: list[dict[str, Any]], *, origin: str) -> dict[str, Any]:
    """Concatenate parsed payloads, keeping every message next to its metadata."""
    messages: list[dict[str, Any]] = []
    metadata: list[dict[str, Any]] = []
    for document in documents:
        messages.extend(document["messages"])
        metadata.extend(document["message_metadata"])
    return validate_document(
        {
            "format": FORMAT,
            "version": VERSION,
            "source": {"kind": "archive-merge", "origin": origin},
            "exported_at": "",
            "messages": messages,
            "message_metadata": metadata,
        }
    )


def parse_upload(data: bytes, filename: str = "") -> ParsedImport:
    """Parse an upload, merging every importable entry of an archive."""
    entries = read_upload_entries(data, filename)
    notes: list[str] = []
    documents: list[dict[str, Any]] = []
    origins: list[str] = []
    names: list[str] = []
    for payload, name in entries:
        try:
            parsed = parse_import(payload, filename=name)
        except PcmExchangeError as exc:
            # A sub-file that cannot be read has to be named, not dropped.
            notes.append(f"skipped archive entry {name}: {exc.code}")
            continue
        documents.append(parsed.document)
        origins.append(parsed.origin)
        names.append(name)
        notes.extend(parsed.notes)
    if not documents:
        raise _fail("exchange_archive_invalid", "the archive has no importable file")
    if len(documents) == 1:
        return ParsedImport(origins[0], documents[0], notes)
    notes.append("merged " + ", ".join(names))
    return ParsedImport(origins[0] + "+merged", _merge_documents(documents, origin=origins[0]), notes)
