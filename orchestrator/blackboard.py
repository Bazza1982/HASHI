"""Optional Blackboard persistence, Backend API surface and TTS bridge (M1).

Blackboard is an opt-in, self-contained product module:

* The store is one JSON document per Blackboard under
  ``<bridge_home>/state/blackboards/<owner>/<bb_id>.json``. A new Blackboard is
  a new file, so creating one can never overwrite an existing one.
* Every route is registered on the existing Backend API listener under the
  normal owner authentication. No new service, port or process is created.
* Nothing in HASHI imports this module at global scope. If it fails to import
  or initialise, chat, Telegram, HChat and every other feature keep working:
  the routes are simply absent and the tools answer a clean error.

Ownership lives in the record file and is never returned to a caller; a
Blackboard id from another owner resolves to 404 rather than leaking content.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

BLACKBOARD_ID_RE = re.compile(r"^bb_[0-9a-f]{16}$")
AUDIO_ID_RE = re.compile(r"^[0-9a-f]{32}$")

MAX_HTML_CHARS = 2_000_000
MAX_TITLE_CHARS = 200
MAX_STATE_CHARS = 64_000
MAX_LIBRARIES = 32
MAX_LIBRARY_CHARS = 200
MAX_NARRATION = 64
MAX_NARRATION_CHARS = 2_000
MAX_EVENTS_PER_REPORT = 20
RECENT_EVENT_LIMIT = 20
MAX_EVENT_CHARS = 400
MAX_TTS_CHARS = 1_200

PUBLIC_FIELDS = (
    "blackboard_id",
    "instance",
    "agent",
    "session_id",
    "title",
    "version",
    "html",
    "libraries",
    "narration",
    "state",
    "recent_events",
    "updated_at",
)

# Local CPU Kokoro defaults from the shipped voice catalogue. They are the last
# resort only: an Agent's own TTS provider/voice is attempted first.
FALLBACK_VOICES = {"zh": ("zf_xiaoxiao", "z"), "en": ("af_bella", "a")}
DEFAULT_FALLBACK_LANGUAGE = "en"


class BlackboardError(Exception):
    """A caller-visible rejection; never raised on the optional init path."""

    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _owner_slug(owner: str) -> str:
    return hashlib.sha256(str(owner or "").encode("utf-8")).hexdigest()[:16]


def _text(value: Any, *, limit: int, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BlackboardError("invalid_field", f"{field} must be a string")
    text = value.strip()
    if len(text) > limit:
        raise BlackboardError(
            "field_too_large", f"{field} exceeds {limit} characters", status=413
        )
    return text


def _string_list(value: Any, *, limit: int, item_limit: int, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise BlackboardError("invalid_field", f"{field} must be a list")
    rows: list[str] = []
    for item in list(value)[:limit]:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text:
            rows.append(text[:item_limit])
    return rows


def _normalise_narration(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise BlackboardError("invalid_field", "narration must be a list")
    rows: list[dict[str, Any]] = []
    for item in list(value)[:MAX_NARRATION]:
        if isinstance(item, str):
            text = item.strip()
            if text:
                rows.append({"text": text[:MAX_NARRATION_CHARS]})
            continue
        if not isinstance(item, Mapping):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        row: dict[str, Any] = {"text": text[:MAX_NARRATION_CHARS]}
        language = str(item.get("lang") or item.get("language") or "").strip()
        if language:
            row["lang"] = language[:16]
        rows.append(row)
    return rows


def _normalise_state(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise BlackboardError("invalid_field", "state must be an object")
    state = dict(value)
    try:
        encoded = json.dumps(state, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        raise BlackboardError("invalid_field", "state must be JSON-serialisable")
    if len(encoded) > MAX_STATE_CHARS:
        raise BlackboardError(
            "field_too_large", f"state exceeds {MAX_STATE_CHARS} characters", status=413
        )
    return state


def _normalise_events(value: Any) -> list[dict[str, Any]]:
    """Keep only small, structurally safe events; progress noise is dropped."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise BlackboardError("invalid_field", "events must be a list")
    rows: list[dict[str, Any]] = []
    for item in list(value)[:MAX_EVENTS_PER_REPORT]:
        if not isinstance(item, Mapping):
            continue
        event: dict[str, Any] = {}
        for key in ("id", "type", "kind", "text", "summary", "at"):
            raw = item.get(key)
            if isinstance(raw, (str, int, float)) and str(raw).strip():
                event[key] = str(raw).strip()[:MAX_EVENT_CHARS]
        if event:
            rows.append(event)
    return rows

_STORE_LOCKS: dict[str, threading.Lock] = {}
_STORE_LOCKS_GUARD = threading.Lock()


def _store_lock(root: Path) -> threading.Lock:
    """One lock per board directory, shared by every Store in the process.

    A Tool call and an HTTP request each build their own Store; without a
    common lock their read-modify-write cycles interleave and one update
    silently overwrites the other.
    """
    try:
        key = os.path.normcase(str(Path(root).resolve()))
    except OSError:  # pragma: no cover - an unresolvable root still locks
        key = os.path.normcase(str(root))
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _STORE_LOCKS[key] = lock
        return lock


# A board is written by two processes: the Worker that runs the Agent's Tools
# and the Core process that serves the Backend API. A threading lock cannot
# coordinate those, so the read-modify-write also takes an OS-level lock on a
# file next to the boards. The wait is bounded: a stuck holder must surface as
# a retryable error rather than block an HTTP handler forever.
LOCK_FILE_NAME = ".boards.lock"
LOCK_TIMEOUT_SECONDS = 30.0


@contextlib.contextmanager
def _board_file_lock(root: Path) -> Iterator[None]:
    """Serialise one board directory across processes (POSIX flock / msvcrt)."""
    path = Path(root) / LOCK_FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    locked = False
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        if os.name == "nt":
            import msvcrt

            while not locked:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise BlackboardError(
                            "blackboard_busy",
                            "another process is writing this Blackboard",
                            status=503,
                        ) from None
        else:
            import fcntl

            while not locked:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise BlackboardError(
                            "blackboard_busy",
                            "another process is writing this Blackboard",
                            status=503,
                        ) from None
                    time.sleep(0.01)
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


class BlackboardStore:
    """One JSON document per Blackboard; a new id never reuses a file."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.audio_root = self.root / "audio"
        # Shared with every other Store over the same directory, so a Tool call
        # and an HTTP request serialise on one persistence boundary.
        self._lock = _store_lock(self.root)

    def _dir(self, owner: str) -> Path:
        return self.root / _owner_slug(owner)

    def _path(self, owner: str, blackboard_id: str) -> Path:
        if not BLACKBOARD_ID_RE.match(str(blackboard_id or "")):
            raise BlackboardError(
                "invalid_blackboard_id", "unknown blackboard id", status=404
            )
        return self._dir(owner) / f"{blackboard_id}.json"

    def _write(self, owner: str, record: Mapping[str, Any]) -> None:
        path = self._path(owner, str(record["blackboard_id"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        document = dict(record)
        document["owner"] = str(owner)
        payload = json.dumps(document, ensure_ascii=False, indent=1, default=str)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)

    def _read(self, owner: str, blackboard_id: str) -> dict[str, Any] | None:
        path = self._path(owner, blackboard_id)
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return None
        if not isinstance(document, dict) or document.get("owner") != str(owner):
            return None
        return document

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """One read-modify-write, serialised across threads and processes."""
        with self._lock:
            with _board_file_lock(self.root):
                yield

    @staticmethod
    def public(record: Mapping[str, Any]) -> dict[str, Any]:
        return {field: record.get(field) for field in PUBLIC_FIELDS}

    def create(
        self,
        owner: str,
        *,
        instance: str,
        agent: str,
        session_id: str,
        title: str,
        html: str,
        libraries: Any = None,
        narration: Any = None,
        state: Any = None,
    ) -> dict[str, Any]:
        record = {
            "blackboard_id": "bb_" + uuid.uuid4().hex[:16],
            "instance": str(instance or "").strip(),
            "agent": str(agent or "").strip(),
            "session_id": str(session_id or "").strip(),
            "title": _text(title, limit=MAX_TITLE_CHARS, field="title"),
            "version": 1,
            "html": _text(html, limit=MAX_HTML_CHARS, field="html"),
            "libraries": _string_list(
                libraries,
                limit=MAX_LIBRARIES,
                item_limit=MAX_LIBRARY_CHARS,
                field="libraries",
            ),
            "narration": _normalise_narration(narration),
            "state": _normalise_state(state),
            "recent_events": [],
            "updated_at": _now(),
        }
        with self._lock:
            self._write(owner, record)
        return record

    def load(self, owner: str, blackboard_id: str) -> dict[str, Any]:
        record = self._read(owner, blackboard_id)
        if record is None:
            raise BlackboardError(
                "blackboard_not_found", "unknown blackboard id", status=404
            )
        return record

    def list(
        self,
        owner: str,
        *,
        agent: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        directory = self._dir(owner)
        if not directory.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        wanted_agent = str(agent or "").strip().casefold()
        wanted_session = str(session_id or "").strip()
        for path in directory.glob("bb_*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            if record.get("owner") != str(owner):
                continue
            if wanted_agent and str(record.get("agent") or "").casefold() != wanted_agent:
                continue
            if wanted_session and str(record.get("session_id") or "") != wanted_session:
                continue
            rows.append(
                {
                    "blackboard_id": record.get("blackboard_id"),
                    "instance": record.get("instance"),
                    "agent": record.get("agent"),
                    "session_id": record.get("session_id"),
                    "title": record.get("title"),
                    "version": record.get("version"),
                    "updated_at": record.get("updated_at"),
                }
            )
        rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
        return rows[: max(1, min(int(limit or 50), 200))]

    def update(
        self,
        owner: str,
        blackboard_id: str,
        *,
        html: Any = None,
        state: Any = None,
        narration: Any = None,
        title: Any = None,
    ) -> dict[str, Any]:
        """Source update (html) and pure state/parameter updates are distinct."""
        with self._locked():
            record = self.load(owner, blackboard_id)
            changed = False
            if html is not None:
                record["html"] = _text(html, limit=MAX_HTML_CHARS, field="html")
                changed = True
            if title is not None:
                record["title"] = _text(title, limit=MAX_TITLE_CHARS, field="title")
                changed = True
            if narration is not None:
                record["narration"] = _normalise_narration(narration)
                changed = True
            if state is not None:
                record["state"] = _normalise_state(state)
                changed = True
            if not changed:
                raise BlackboardError("nothing_to_update", "no updatable field supplied")
            record["version"] = int(record.get("version") or 0) + 1
            record["updated_at"] = _now()
            self._write(owner, record)
        return record

    def delete(self, owner: str, blackboard_id: str) -> dict[str, Any]:
        """Remove a board and the narration cached for it.

        The record file is the authority; the TTS cache is only an
        optimisation, so failing to unlink an audio entry must neither
        resurrect the board nor block the deletion.
        """
        with self._locked():
            record = self._read(owner, blackboard_id)
            if record is None:
                raise BlackboardError(
                    "blackboard_not_found", "unknown blackboard id", status=404
                )
            try:
                self._path(owner, blackboard_id).unlink()
            except FileNotFoundError:
                pass
        self._drop_audio(owner, blackboard_id)
        return record

    def _drop_audio(self, owner: str, blackboard_id: str) -> None:
        wanted = (str(owner), str(blackboard_id))
        try:
            entries = list(self.audio_root.glob("*.json"))
        except OSError:
            return
        for entry in entries:
            try:
                meta = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, Mapping):
                continue
            found = (str(meta.get("owner") or ""), str(meta.get("blackboard_id") or ""))
            if found != wanted:
                continue
            for suffix in (".ogg", ".json"):
                try:
                    (self.audio_root / (entry.stem + suffix)).unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass

    def record_state(
        self,
        owner: str,
        blackboard_id: str,
        *,
        state: Any = None,
        events: Any = None,
        request_reply: bool = False,
    ) -> tuple[dict[str, Any], int]:
        """Workbench's throttled report. Returns (record, events appended)."""
        with self._locked():
            record = self.load(owner, blackboard_id)
            merged = list(record.get("recent_events") or [])
            seen = {str(item.get("id") or "") for item in merged if item.get("id")}
            added = 0
            for event in _normalise_events(events):
                event_id = str(event.get("id") or "")
                if event_id and event_id in seen:
                    continue
                if event_id:
                    seen.add(event_id)
                merged.append(event)
                added += 1
            if request_reply:
                merged.append({"type": "reply_requested", "at": _now()})
                added += 1
            record["recent_events"] = merged[-RECENT_EVENT_LIMIT:]
            if state is not None:
                record["state"] = _normalise_state(state)
            record["version"] = int(record.get("version") or 0) + 1
            record["updated_at"] = _now()
            self._write(owner, record)
        return record, added

    # ---- audio cache -----------------------------------------------------
    def audio_path(self, audio_id: str) -> Path:
        if not AUDIO_ID_RE.match(str(audio_id or "")):
            raise BlackboardError("invalid_audio_id", "unknown audio id", status=404)
        return self.audio_root / f"{audio_id}.ogg"

    def remember_audio(self, key: str, payload: bytes, meta: Mapping[str, Any]) -> str:
        audio_id = hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:32]
        # Deleting a board and publishing its narration take the same lock, so a
        # clip still being synthesised cannot rebuild the cache of a board that
        # was deleted while the voice was working.
        with self._locked():
            owner = str(meta.get("owner") or "")
            blackboard_id = str(meta.get("blackboard_id") or "")
            if not owner or not blackboard_id or self._read(owner, blackboard_id) is None:
                raise BlackboardError(
                    "blackboard_not_found",
                    "the blackboard was deleted while its narration was being made",
                    status=404,
                )
            return self._remember_audio(audio_id, payload, meta)

    def _remember_audio(self, audio_id: str, payload: bytes, meta: Mapping[str, Any]) -> str:
        self.audio_root.mkdir(parents=True, exist_ok=True)
        path = self.audio_path(audio_id)
        sidecar = self.audio_root / f"{audio_id}.json"
        created = not path.exists()
        try:
            if created:
                tmp = self.audio_root / f"{audio_id}.ogg.tmp"
                tmp.write_bytes(payload)
                os.replace(tmp, path)
            # The sidecar names the owner and the board the audio belongs to.
            # Audio without it can never be attributed, so it is published (or
            # republished after an earlier failure) before the cache can answer
            # a hit: a half-published entry must never look like a success.
            tmp = self.audio_root / f"{audio_id}.json.tmp"
            tmp.write_text(
                json.dumps(dict(meta), ensure_ascii=False, default=str),
                encoding="utf-8",
            )
            os.replace(tmp, sidecar)
        except OSError:
            if created:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise
        return audio_id

    def cached_audio(self, audio_id: str) -> tuple[Path, dict[str, Any]] | None:
        """A cache hit must be attributable and playable, or it is a miss."""
        path = self.audio_path(audio_id)
        try:
            meta = json.loads(
                (self.audio_root / f"{audio_id}.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict):
            return None
        if not str(meta.get("owner") or "") or not str(meta.get("blackboard_id") or ""):
            return None
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                return None
        except OSError:
            return None
        return path, meta


def _state_dir(global_config: Any) -> Path:
    home = getattr(global_config, "bridge_home", None)
    if home is None:
        config_path = getattr(global_config, "config_path", None)
        home = Path(config_path).parent if config_path is not None else Path.cwd()
    return Path(home) / "state" / "blackboards"


def store_for(global_config: Any) -> BlackboardStore:
    return BlackboardStore(_state_dir(global_config))


def instance_name(global_config: Any) -> str:
    raw = str(getattr(global_config, "instance_id", None) or "HASHI").strip()
    return raw.lower() or "hashi"


def deep_link(instance: str, blackboard_id: str) -> str:
    """Relative deep link. A hard-coded host would be wrong for every Remote."""
    return f"/blackboard/{instance}/{blackboard_id}"


LINK_FALLBACK_TITLE = "Open Blackboard"


def markdown_link(title: Any, url: str) -> str:
    """Ready-to-send ``[label](url)`` for the answering agent.

    The link stays relative on purpose: a caller that prepends ``127.0.0.1`` or
    ``localhost`` builds an address that only resolves on the answering machine.
    """
    label = " ".join(str(title or "").split()) or LINK_FALLBACK_TITLE
    for char in ("\\", "[", "]"):
        label = label.replace(char, "\\" + char)
    target = url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")
    return f"[{label}]({target})"


class BlackboardTts:
    """Reuse the shared TTS platform, then fall back to local CPU Kokoro.

    A Core process normally holds an ``AgentRuntimeHandle``. Its voice view is a
    remote view with no synthesis methods at all, so speech has to travel over
    the existing Worker speech RPC. An in-process VoiceManager is still accepted
    for embedded runtimes, which keeps one implementation for both wirings.
    """

    def __init__(
        self,
        store: BlackboardStore,
        *,
        voice_manager_lookup: Callable[[str], Any],
        request_id_factory: Callable[[], str] | None = None,
    ):
        self.store = store
        self._lookup = voice_manager_lookup
        self._request_id = request_id_factory or (lambda: "bb-" + uuid.uuid4().hex[:12])
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    # ---- resolution helpers ------------------------------------------------
    @staticmethod
    def _manager(target: Any) -> Any:
        """The in-process VoiceManager behind a runtime, when there is one."""
        if target is None:
            return None
        manager = getattr(target, "voice_manager", None)
        return manager if manager is not None else target

    @staticmethod
    def _primary_language(language: Any) -> str:
        return str(language or "").strip().casefold().split("-")[0].split("_")[0]

    @classmethod
    def _contract_voice(cls, language: Any) -> dict[str, Any]:
        """The Blackboard's own voice: local CPU Kokoro, chosen per language."""
        voice, lang_code = FALLBACK_VOICES.get(
            cls._primary_language(language), FALLBACK_VOICES[DEFAULT_FALLBACK_LANGUAGE]
        )
        return {
            "provider": "kokoro",
            "voice_name": voice,
            "provider_options": {"lang_code": lang_code},
        }

    @classmethod
    def _honours_selection(cls, meta: Mapping[str, Any], wanted: Any) -> bool:
        """Did the Agent's own voice speak, unchanged, in the asked language?

        The shared platform adapts a voice that cannot speak the requested
        language by switching to another one and reporting the requested
        language, so the reported language alone cannot prove that the Agent's
        choice was honoured. An adaptation is the platform admitting it changed
        voice, and that is the evidence the contract Kokoro fallback needs.
        """

        if meta.get("adapted_from_voice") or meta.get("adaptation_reason"):
            return False
        return cls._speaks(meta.get("language"), wanted)

    @classmethod
    def _speaks(cls, reported: Any, wanted: Any) -> bool:
        """Does this audio actually speak the requested language?

        The shared platform may answer in another language on its own; such an
        answer must not pre-empt the Blackboard's contract voice. Audio that
        reports no language is trusted rather than discarded.
        """
        target = cls._primary_language(wanted)
        seen = cls._primary_language(reported)
        if not seen or not target:
            return True
        return seen == target

    async def _selection(self, target: Any) -> tuple[bool, str]:
        """(does the Agent have its own voice?, identity used in the cache key)."""
        if target is None:
            return False, "contract"
        view = getattr(target, "tui_voice_state", None)
        if callable(view):
            try:
                state = await view() or {}
            except Exception:  # pragma: no cover - a Worker that cannot answer
                return False, "contract"
            if isinstance(state, Mapping) and state.get("voice_selected"):
                # The cache must follow the voice that actually speaks. A
                # semantic profile is a style: switching provider or voice
                # inside one profile would otherwise replay the old audio.
                provider = str(state.get("voice_provider") or "").strip()
                voice = str(state.get("voice_name") or "").strip()
                if provider or voice:
                    return True, f"agent:{provider}:{voice}"
                return True, f"agent:{state.get('profile') or 'default'}"
            return False, "contract"
        manager = self._manager(target)
        probe = getattr(manager, "explicit_selection", None)
        if callable(probe):
            try:
                chosen = probe() or None
            except Exception:  # pragma: no cover - an unreadable voice file
                chosen = None
            if chosen:
                return True, f"{chosen.get('provider')}:{chosen.get('voice_name') or ''}"
            return False, "contract"
        getter = getattr(manager, "get_state", None)
        if not callable(getter):
            return False, "contract"
        try:
            state = getter() or {}
        except Exception:  # pragma: no cover - a broken Agent voice state
            return False, "contract"
        provider = str(state.get("provider") or "").strip()
        voice = str(state.get("voice_name") or "").strip()
        if not provider and not voice:
            return False, "contract"
        return True, f"{provider}:{voice}"

    async def _speak(
        self,
        target: Any,
        *,
        agent: str,
        text: str,
        language: str,
        voice: Mapping[str, Any] | None,
        detail: Callable[[Any], str],
    ) -> tuple[bytes | None, dict[str, Any], str]:
        """One synthesis attempt: (audio, meta, failure reason)."""
        rpc = getattr(target, "synthesize_tui_speech", None)
        if callable(rpc):
            try:
                result = await rpc(
                    text,
                    self._request_id(),
                    language,
                    voice=dict(voice) if voice else None,
                    # A narration is not a chat voice reply: it must not be
                    # mirrored into the owner's conversation.
                    publish=False,
                )
            except Exception as exc:
                return None, {}, detail(exc)[:240]
            audio = _decode_speech(result)
            if audio is None:
                return None, {}, "The Worker returned no usable speech audio."
            return audio, _speech_meta(result, language), ""
        manager = self._manager(target)
        if manager is None:
            return None, {}, "No speech provider is attached to this Agent."
        try:
            if voice:
                configured = await manager.synthesize_configured(
                    agent_name=agent,
                    request_id=self._request_id(),
                    text=text,
                    provider=str(voice.get("provider") or ""),
                    voice_name=voice.get("voice_name") or None,
                    provider_options=dict(voice.get("provider_options") or {}),
                    max_retries=0,
                    source_language=language,
                    source_surface="blackboard",
                )
                asset = getattr(configured, "asset", None)
            else:
                asset = await manager.synthesize_reply(
                    agent,
                    self._request_id(),
                    text,
                    force=True,
                    source_language=language,
                    source_surface="blackboard",
                )
        except Exception as exc:
            return None, {}, detail(exc)[:240]
        if asset is None:
            return None, {}, "The speech platform returned no audio."
        try:
            audio = Path(asset.ogg_path).read_bytes()
        except OSError as exc:
            return None, {}, detail(exc)[:240]
        return audio, {
            "language": getattr(asset, "language", None) or language,
            "provider": getattr(asset, "provider", None),
            "voice": getattr(asset, "voice_name", None),
            "notice": getattr(asset, "notice", None),
            "adapted_from_voice": getattr(asset, "adapted_from_voice", None),
            "adaptation_reason": getattr(asset, "adaptation_reason", None),
        }, ""

    @staticmethod
    def _result(
        audio_id: str, blackboard_id: str, meta: Mapping[str, Any], size: int
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "degraded": False,
            "cached": True,
            "audio_id": audio_id,
            "audio_url": f"/api/v1/blackboards/{blackboard_id}/audio/{audio_id}.ogg",
            "bytes": size,
            "language": meta.get("language"),
            "provider": meta.get("provider"),
            "voice": meta.get("voice"),
        }

    async def synthesize(
        self,
        *,
        owner: str,
        agent: str,
        blackboard_id: str,
        text: Any,
        language: Any = None,
    ) -> dict[str, Any]:
        from orchestrator.voice_synthesizer import (
            prepare_spoken_text,
            safe_voice_error_detail,
            spoken_text_language,
        )

        spoken = prepare_spoken_text(str(text or "").strip(), max_chars=MAX_TTS_CHARS)
        if not spoken:
            return {
                "ok": False,
                "degraded": True,
                "code": "tts_text_missing",
                "message": "No speakable text was supplied for speech.",
            }
        lang = str(language or "").strip().casefold() or spoken_text_language(spoken)
        target = self._lookup(agent)
        selected, identity = await self._selection(target)

        # The owner, the board and the Agent's voice identity are part of the
        # key: content-addressed audio stays attributable to one board, so
        # playback can verify it, and a changed voice never replays old audio.
        key = f"{owner}|{blackboard_id}|{agent}|{lang}|{identity}|{spoken}"
        audio_id = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]

        def remembered(audio: bytes, meta: Mapping[str, Any]) -> dict[str, Any]:
            record = {
                "owner": str(owner),
                "blackboard_id": str(blackboard_id),
                "agent": agent,
                **{str(name): value for name, value in meta.items()},
                "text": spoken,
            }
            try:
                stored = self.store.remember_audio(key, audio, record)
            except BlackboardError as exc:
                # The board went away while the voice was working: report the
                # refusal instead of pretending narration was published.
                return {
                    "ok": False,
                    "degraded": True,
                    "code": exc.code,
                    "message": exc.message,
                }
            except OSError as exc:
                return {
                    "ok": False,
                    "degraded": True,
                    "code": "tts_cache_unavailable",
                    "message": safe_voice_error_detail(exc)[:240],
                }
            return {
                "ok": True,
                "degraded": False,
                "cached": False,
                "audio_id": stored,
                "audio_url": f"/api/v1/blackboards/{blackboard_id}/audio/{stored}.ogg",
                "bytes": len(audio),
                "language": record.get("language") or lang,
                "provider": record.get("provider"),
                "voice": record.get("voice"),
                "notice": record.get("notice"),
            }

        async with self._lock(audio_id):
            cached = self.store.cached_audio(audio_id)
            if cached is not None:
                path, meta = cached
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                result = self._result(audio_id, blackboard_id, meta, size)
                result["language"] = result["language"] or lang
                return result

            failure = ""
            # An Agent voice is used only when the Agent really selected one.
            # With no selection the contract voice is Kokoro, not the platform
            # default, and an answer in another language does not count either.
            if selected:
                audio, meta, failure = await self._speak(
                    target,
                    agent=agent,
                    text=spoken,
                    language=lang,
                    voice=None,
                    detail=safe_voice_error_detail,
                )
                if audio is not None and not self._honours_selection(meta, lang):
                    switched = meta.get("adapted_from_voice")
                    how = (
                        f"switched from {switched}"
                        if switched
                        else meta.get("language") or "?"
                    )
                    failure = (
                        f"The Agent voice could not speak {lang} as selected ({how})."
                    )
                    audio = None
                if audio is not None:
                    return remembered(audio, meta)

            audio, meta, contract_failure = await self._speak(
                target,
                agent=agent,
                text=spoken,
                language=lang,
                voice=self._contract_voice(lang),
                detail=safe_voice_error_detail,
            )
            if audio is None:
                return {
                    "ok": False,
                    "degraded": True,
                    "code": "tts_unavailable",
                    "message": contract_failure or failure or "Speech synthesis is unavailable.",
                }
            return remembered(audio, meta)


def _decode_speech(result: Any) -> bytes | None:
    """Audio bytes from a Worker speech result, or None when it is unusable."""
    if not isinstance(result, Mapping):
        return None
    try:
        audio = base64.b64decode(str(result.get("content_b64") or ""), validate=True)
    except (TypeError, ValueError):
        return None
    if not audio.startswith(b"OggS"):
        return None
    return audio


def _speech_meta(result: Any, language: str) -> dict[str, Any]:
    source = result if isinstance(result, Mapping) else {}
    return {
        "language": source.get("language") or language,
        "provider": source.get("provider"),
        "voice": source.get("voice_name") or source.get("voice"),
        "notice": source.get("notice"),
        "adapted_from_voice": source.get("adapted_from_voice"),
        "adaptation_reason": source.get("adaptation_reason"),
    }


class BlackboardApi:
    """The four contract routes plus source update and audio playback."""

    def __init__(
        self,
        *,
        store: BlackboardStore,
        instance: str,
        owner_for: Callable[[Any], str | None],
        tts: BlackboardTts | None = None,
    ):
        self.store = store
        self.instance = instance
        self._owner_for = owner_for
        self.tts = tts

    # ---- helpers ---------------------------------------------------------
    def _owner(self, request) -> str:
        owner = self._owner_for(request)
        if not owner:
            raise BlackboardError("not_authenticated", "not authenticated", status=401)
        return str(owner)

    async def _body(self, request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception:
            raise BlackboardError("invalid_json", "request body must be JSON")
        if not isinstance(payload, Mapping):
            raise BlackboardError("invalid_json", "request body must be a JSON object")
        return dict(payload)

    def error_response(self, error: BlackboardError):
        from aiohttp import web

        return web.json_response(error.payload(), status=error.status)

    # ---- routes ----------------------------------------------------------
    async def handle_list(self, request):
        from aiohttp import web

        try:
            owner = self._owner(request)
            rows = self.store.list(
                owner,
                agent=request.query.get("agent"),
                session_id=request.query.get("session_id"),
                limit=int(request.query.get("limit") or 50),
            )
        except BlackboardError as exc:
            return self.error_response(exc)
        except (TypeError, ValueError):
            return self.error_response(
                BlackboardError("invalid_field", "limit must be an integer")
            )
        return web.json_response({"ok": True, "blackboards": rows})

    async def handle_get(self, request):
        from aiohttp import web

        try:
            owner = self._owner(request)
            record = self.store.load(owner, request.match_info.get("bb_id", ""))
        except BlackboardError as exc:
            return self.error_response(exc)
        payload = self.store.public(record)
        payload["ok"] = True
        # No screenshot backend exists in M1; the field is always present and
        # null so a caller never has to distinguish "absent" from "not yet".
        payload["screenshot"] = None
        return web.json_response(payload)

    async def handle_delete(self, request):
        from aiohttp import web

        try:
            owner = self._owner(request)
            record = self.store.delete(owner, request.match_info.get("bb_id", ""))
        except BlackboardError as exc:
            return self.error_response(exc)
        return web.json_response(
            {"ok": True, "deleted": self.store.public(record)["blackboard_id"]}
        )

    async def handle_create(self, request):
        from aiohttp import web

        try:
            owner = self._owner(request)
            body = await self._body(request)
            # A write waits on the cross-process board lock, so it must not run
            # on the event loop: one slow Worker holding that lock would freeze
            # every other Backend API request. Reads never wait on the lock.
            record = await asyncio.to_thread(
                self.store.create,
                owner,
                instance=str(body.get("instance") or self.instance),
                agent=str(body.get("agent") or ""),
                session_id=str(body.get("session_id") or ""),
                title=body.get("title") or "",
                html=body.get("html") or "",
                libraries=body.get("libraries"),
                narration=body.get("narration"),
                state=body.get("state"),
            )
        except BlackboardError as exc:
            return self.error_response(exc)
        url = deep_link(
            str(record.get("instance") or self.instance), record["blackboard_id"]
        )
        return web.json_response(
            {
                "ok": True,
                "blackboard_id": record["blackboard_id"],
                "version": record["version"],
                "url": url,
                "markdown_link": markdown_link(record.get("title"), url),
            },
            status=201,
        )

    async def handle_update(self, request):
        from aiohttp import web

        try:
            owner = self._owner(request)
            body = await self._body(request)
            record = await asyncio.to_thread(
                self.store.update,
                owner,
                request.match_info.get("bb_id", ""),
                html=body.get("html"),
                state=body.get("state"),
                narration=body.get("narration"),
                title=body.get("title"),
            )
        except BlackboardError as exc:
            return self.error_response(exc)
        payload = self.store.public(record)
        payload["ok"] = True
        return web.json_response(payload)

    async def handle_state(self, request):
        from aiohttp import web

        try:
            owner = self._owner(request)
            body = await self._body(request)
            record, added = await asyncio.to_thread(
                self.store.record_state,
                owner,
                request.match_info.get("bb_id", ""),
                state=body.get("state"),
                events=body.get("events"),
                request_reply=bool(body.get("request_reply")),
            )
        except BlackboardError as exc:
            return self.error_response(exc)
        return web.json_response(
            {
                "ok": True,
                "blackboard_id": record["blackboard_id"],
                "version": record["version"],
                "events_recorded": added,
                # M1 records the request; it never starts an Agent Turn on its
                # own. A caller that needs a reply speaks through the chat
                # ingress that already owns Turn authority.
                "agent_turn": None,
                "reply_requested": bool(body.get("request_reply")),
            }
        )

    async def handle_tts(self, request):
        from aiohttp import web

        try:
            owner = self._owner(request)
            body = await self._body(request)
            record = self.store.load(owner, request.match_info.get("bb_id", ""))
        except BlackboardError as exc:
            return self.error_response(exc)
        if self.tts is None:
            return web.json_response(
                {
                    "ok": False,
                    "degraded": True,
                    "code": "tts_unavailable",
                    "message": "Speech synthesis is not available in this build.",
                }
            )
        try:
            result = await self.tts.synthesize(
                owner=owner,
                agent=str(record.get("agent") or ""),
                blackboard_id=str(record["blackboard_id"]),
                text=body.get("text") or "",
                language=body.get("language"),
            )
        except Exception as exc:  # the surface degrades, it never 500s
            result = {
                "ok": False,
                "degraded": True,
                "code": "tts_unavailable",
                "message": f"{type(exc).__name__}: {exc}"[:240],
            }
        return web.json_response(result)

    async def handle_audio(self, request):
        from aiohttp import web

        try:
            owner = self._owner(request)
            # Loading the board first is what makes the id belong to this
            # caller: a board of another owner is a 404, not a file lookup.
            record = self.store.load(owner, request.match_info.get("bb_id", ""))
            audio_id = str(request.match_info.get("audio_id") or "")
            if not audio_id.endswith(".ogg"):
                raise BlackboardError("invalid_audio_id", "unknown audio id", status=404)
            cached = self.store.cached_audio(audio_id[: -len(".ogg")])
            if cached is None:
                raise BlackboardError("audio_not_found", "unknown audio id", status=404)
            path, meta = cached
            belongs = (
                str(meta.get("blackboard_id") or "") == str(record["blackboard_id"])
                and str(meta.get("owner") or "") == owner
            )
            if not belongs:
                raise BlackboardError("audio_not_found", "unknown audio id", status=404)
        except BlackboardError as exc:
            return self.error_response(exc)
        if not path.is_file():
            return self.error_response(
                BlackboardError("audio_not_found", "unknown audio id", status=404)
            )
        return web.FileResponse(
            path,
            headers={
                "Content-Type": "audio/ogg",
                "Cache-Control": "private, max-age=86400",
            },
        )


def register_routes(server) -> BlackboardApi:
    """Attach the Blackboard routes to the existing Backend API listener."""

    store = store_for(server.global_config)
    # The strict entry proves the caller: the runtime admission middleware only
    # gates the whole listener, and _v1_owner_id alone hands every personal
    # instance request the configured owner without a credential.
    owner_for = getattr(server, "_strict_authenticated_owner", None) or server._v1_owner_id
    api = BlackboardApi(
        store=store,
        instance=instance_name(server.global_config),
        owner_for=owner_for,
        tts=BlackboardTts(store, voice_manager_lookup=_voice_target_for(server)),
    )
    router = server.app.router
    router.add_get("/api/v1/blackboards", api.handle_list)
    router.add_post("/api/v1/blackboards", api.handle_create)
    router.add_get("/api/v1/blackboards/{bb_id}", api.handle_get)
    router.add_patch("/api/v1/blackboards/{bb_id}", api.handle_update)
    router.add_delete("/api/v1/blackboards/{bb_id}", api.handle_delete)
    router.add_post("/api/v1/blackboards/{bb_id}/state", api.handle_state)
    router.add_post("/api/v1/blackboards/{bb_id}/tts", api.handle_tts)
    router.add_get("/api/v1/blackboards/{bb_id}/audio/{audio_id}", api.handle_audio)
    server.blackboard_api = api
    return api


def _voice_target_for(server) -> Callable[[str], Any]:
    """The runtime that can speak for this Agent, if it is online.

    A Core runtime is an ``AgentRuntimeHandle``: its voice view is remote, so
    the handle itself is what carries the speech RPC. Passing the runtime
    (rather than its view) is what makes a real Worker answer at all.
    """

    def lookup(agent: str) -> Any:
        name = str(agent or "").strip().casefold()
        if not name:
            return None
        try:
            return server._runtime_map().get(name)
        except Exception:  # pragma: no cover - server without runtimes
            return None

    return lookup

# ---- tool support --------------------------------------------------------


def resolve_session_id(runtime: Any) -> str:
    """Best-effort session id for the Agent's shared primary conversation."""
    store = getattr(runtime, "session_store", None)
    if store is None:
        return ""
    global_config = getattr(runtime, "global_config", None)
    try:
        from orchestrator.session_store import SessionStore

        session = store.resolve_primary_session(
            owner_id=SessionStore.owner_id_for(global_config),
            agent_id=str(getattr(runtime, "name", "") or ""),
        )
    except Exception:
        return ""
    return str(session.get("session_id") or "")


def tool_context(
    audit_context: Mapping[str, Any] | None,
) -> tuple[BlackboardStore, str, str, str]:
    """Return (store, owner, agent, session_id) for a tool invocation."""
    context = dict(audit_context or {})
    global_config = context.get("global_config")
    if global_config is None:
        raise BlackboardError(
            "blackboard_unavailable",
            "Blackboard needs the local HASHI instance context; this Tool call has none.",
        )
    from orchestrator.session_store import SessionStore

    agent = str(context.get("agent_name") or "").strip()
    # A Tool runs inside an admitted Run: use the identity and session that Run
    # was bound to, so a board created in an activity session is filed there.
    owner = str(context.get("owner_id") or "").strip() or SessionStore.owner_id_for(
        global_config
    )
    session_id = str(context.get("hashi_session_id") or "").strip() or resolve_session_id(
        context.get("_runtime")
    )
    return store_for(global_config), owner, agent, session_id


def show(
    audit_context: Mapping[str, Any] | None, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    store, owner, agent, session_id = tool_context(audit_context)
    global_config = dict(audit_context or {}).get("global_config")
    record = store.create(
        owner,
        instance=instance_name(global_config),
        agent=agent,
        session_id=session_id,
        title=arguments.get("title") or "",
        html=arguments.get("html") or "",
        libraries=arguments.get("libraries"),
        narration=arguments.get("narration"),
    )
    url = deep_link(str(record["instance"]), record["blackboard_id"])
    return {
        "ok": True,
        "blackboard_id": record["blackboard_id"],
        "version": record["version"],
        "url": url,
        "markdown_link": markdown_link(record.get("title"), url),
    }


SCREENSHOT_TIMEOUT_S = 8.0


def _include_screenshot(arguments: Mapping[str, Any]) -> bool:
    value = arguments.get("include_screenshot")
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes"}


_LOOPBACK_FRONTEND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback_frontend_url(base_url: str) -> bool:
    """True when ``base_url`` addresses this machine's loopback interface.

    The capture route is served by the local Workbench front-end: its origin
    guard rejects LAN-addressed requests, and the admin token must never be
    sent anywhere else.
    """
    import urllib.parse

    try:
        host = (urllib.parse.urlsplit(base_url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOOPBACK_FRONTEND_HOSTS


def _workbench_endpoint(home: Path) -> tuple[str, str]:
    """(base_url, admin_token) of the Workbench front-end serving this instance.

    The capture route lives on the Workbench Node service, not on this Backend
    API: the registry's ``workbench`` entry is the Backend API, so aiming a
    screenshot at it only ever produced ``workbench_unreachable`` for a route
    that host does not serve. Only the front-end endpoint is a candidate.
    """
    base_url = ""
    try:
        endpoints = json.loads(
            (Path(home) / "state" / "service_endpoints.json").read_text(
                encoding="utf-8-sig"
            )
        )
        base_url = str(
            ((endpoints.get("services") or {}).get("workbench_frontend") or {}).get(
                "base_url"
            )
            or ""
        ).strip()
    except Exception:
        base_url = ""
    if not base_url:
        try:
            config = json.loads(
                (Path(home) / "agents.json").read_text(encoding="utf-8-sig")
            )
            base_url = str(
                ((config.get("global") or {}).get("workbench_frontend_url") or "")
            ).strip()
        except Exception:
            base_url = ""
    token = ""
    try:
        secrets = json.loads(
            (Path(home) / "secrets.json").read_text(encoding="utf-8-sig")
        )
        token = str(secrets.get("workbench_admin_token") or "").strip()
    except Exception:
        token = ""
    from orchestrator.config import normalize_workbench_frontend_url

    url = normalize_workbench_frontend_url(base_url)
    if not url or not _is_loopback_frontend_url(url):
        # The Workbench origin guard refuses LAN-addressed requests, and
        # the admin token must not travel to an address we did not expect.
        return "", ""
    return url, token


def _capture_picture(
    home: Path, record: Mapping[str, Any]
) -> tuple[str | None, str]:
    """Ask the page that shows this board for one picture.

    Bounded on purpose: a screenshot is the only part of an observe that waits
    on rendering, so it is opt-in and cannot park a Turn for longer than
    ``SCREENSHOT_TIMEOUT_S``.
    """
    import urllib.request

    class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
        """A 3xx would replay the admin token at a host nobody verified."""

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_RefuseRedirect)

    try:
        base_url, token = _workbench_endpoint(home)
        if not base_url:
            return None, "workbench_unavailable"
        body = json.dumps({"instance": str(record.get("instance") or "")}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Workbench-Token"] = token
        request = urllib.request.Request(
            f"{base_url}/api/v1/blackboards/{record['blackboard_id']}/capture",
            data=body,
            method="POST",
            headers=headers,
        )
    except Exception:
        # A front-end address the request cannot even be built from is the same
        # answer as no address at all: capture is optional, the board is not.
        return None, "workbench_unavailable"
    try:
        with opener.open(request, timeout=SCREENSHOT_TIMEOUT_S) as answer:
            payload = json.loads(answer.read().decode("utf-8") or "{}")
    except Exception:
        return None, "workbench_unreachable"
    if not isinstance(payload, dict):
        return None, "workbench_response_invalid"
    image = payload.get("screenshot")
    if isinstance(image, str) and image.startswith("data:image/"):
        return image, ""
    # The page that answered knows *why* there is no picture (not_capturable,
    # too_large, capture_failed). "status" only records that the page answered
    # at all, so it must never stand in for that reason: an Agent told "ready"
    # would believe a picture is attached. Transport failures carry no reason
    # and are still named by status (board_not_open, unknown, ...).
    reason = str(payload.get("reason") or "").strip()
    if reason:
        return None, reason
    return None, str(payload.get("status") or "unavailable")


def observe(
    audit_context: Mapping[str, Any] | None, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    store, owner, _agent, _session = tool_context(audit_context)
    record = store.load(owner, str(arguments.get("blackboard_id") or ""))
    payload = store.public(record)
    payload["ok"] = True
    # A picture is only fetched when the caller asks for one: an ordinary
    # observe must not make a Turn wait on rendering, and a board nobody is
    # showing answers "not open" rather than a stale picture.
    if _include_screenshot(arguments):
        try:
            payload["screenshot"], payload["screenshot_reason"] = _capture_picture(
                store.root.parent.parent, record
            )
        except Exception:  # noqa: BLE001 - a picture is optional, the board is not
            payload["screenshot"] = None
            payload["screenshot_reason"] = "screenshot_unavailable"
    else:
        payload["screenshot"] = None
    return payload


def update(
    audit_context: Mapping[str, Any] | None, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    store, owner, _agent, _session = tool_context(audit_context)
    record = store.update(
        owner,
        str(arguments.get("blackboard_id") or ""),
        html=arguments.get("html"),
        state=arguments.get("state"),
        narration=arguments.get("narration"),
        title=arguments.get("title"),
    )
    payload = store.public(record)
    payload["ok"] = True
    payload["url"] = deep_link(
        str(record.get("instance") or ""), record["blackboard_id"]
    )
    payload["markdown_link"] = markdown_link(record.get("title"), payload["url"])
    return payload


def execute_tool(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    audit_context: Mapping[str, Any] | None,
) -> str:
    """Tool entry point. Always returns a JSON string; never raises."""
    handlers = {
        "blackboard_show": show,
        "blackboard_observe": observe,
        "blackboard_update": update,
    }
    handler = handlers.get(str(tool_name or "").strip())
    if handler is None:
        return json.dumps(
            {"ok": False, "error": "unknown_tool", "message": str(tool_name)}
        )
    try:
        return json.dumps(
            handler(audit_context, dict(arguments or {})), ensure_ascii=False
        )
    except BlackboardError as exc:
        return json.dumps(exc.payload(), ensure_ascii=False)
    except Exception as exc:  # pragma: no cover - optional module safety net
        return json.dumps(
            {
                "ok": False,
                "error": "blackboard_failed",
                "message": f"{type(exc).__name__}: {exc}"[:300],
            },
            ensure_ascii=False,
        )


__all__ = [
    "BlackboardApi",
    "BlackboardError",
    "BlackboardStore",
    "BlackboardTts",
    "deep_link",
    "execute_tool",
    "instance_name",
    "markdown_link",
    "observe",
    "register_routes",
    "show",
    "store_for",
    "update",
]