"""Lossless, append-only canonical audit evidence for HASHI PCM.

Operational logs remain sanitised derivatives.  This store deliberately keeps
complete payloads, moves large/binary values to content-addressed artifacts,
has no expiry path, and lives outside mutable Agent workspaces.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import hmac
import json
import os
import queue
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, Iterable, Mapping
from uuid import uuid4

from orchestrator.file_permissions import tighten_fd_permissions
from orchestrator.log_controls import (
    artifact_max_age_seconds,
    artifact_max_bytes,
    audit_text_limit_bytes,
    canonical_audit_backups,
    canonical_audit_max_bytes,
    verbose_logs_enabled,
)


AUDIT_SCHEMA_VERSION: Final = 1
DEFAULT_ARTIFACT_THRESHOLD: Final = 64 * 1024
TAIL_READ_CHUNK_SIZE: Final = 64 * 1024
ARTIFACT_RETENTION_INTERVAL_S: Final = 3600.0

# Large free-text fields that dominate audit volume.  In non-verbose mode they
# are bounded to ``audit_text_limit_bytes`` with an ``original_bytes``/``sha256``
# receipt instead of being stored verbatim or externalized to artifacts.
TRUNCATABLE_TEXT_FIELDS: Final = frozenset(
    {
        "final_prompt",
        "effective_user_prompt",
        "tool_result",
        "tool_output",
        "output",
        "stdout",
        "stderr",
        "content",
        "text",
        "result",
        "prompt",
        "user",
        "assistant_provider_text",
        "assistant_delivered_text",
        "message",
        "body",
        "diff",
        "patch",
        "command",
        "code",
        "query",
        "tool_input",
        "raw_output",
        "response_text",
    }
)


class CanonicalAuditAccessError(PermissionError):
    pass


class CanonicalAuditConfigurationError(RuntimeError):
    pass


def _safe_component(value: str, fallback: str) -> str:
    cleaned = "".join(
        character
        for character in str(value or "").strip()
        if character.isalnum() or character in {"-", "_", "."}
    )
    return fallback if cleaned in {"", ".", ".."} else cleaned


def _tighten_permissions(path: Path, mode: int) -> None:
    """Apply POSIX privacy modes without pretending they are Windows ACLs."""

    if os.name != "nt":
        os.chmod(path, mode)


def _tighten_fd_permissions(fd: int, mode: int) -> None:
    tighten_fd_permissions(fd, mode)


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _tighten_permissions(path.parent, 0o700)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        _tighten_fd_permissions(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _tighten_permissions(path, 0o600)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class AuditAuthorization:
    actor: str
    purpose: str
    allow_raw_audit: bool

    @classmethod
    def parse(cls, value: Any) -> "AuditAuthorization":
        raw = value if isinstance(value, dict) else {}
        return cls(
            actor=str(raw.get("actor") or "").strip(),
            purpose=str(raw.get("purpose") or "").strip(),
            allow_raw_audit=raw.get("allow_raw_audit") is True,
        )

    def require(self) -> None:
        if not self.allow_raw_audit or not self.actor or not self.purpose:
            raise CanonicalAuditAccessError(
                "canonical raw audit requires explicit capability, actor, and purpose"
            )


class CanonicalAuditStore:
    """One Agent's permanent canonical evidence chain."""

    def __init__(
        self,
        bridge_home: str | Path,
        *,
        instance_id: str,
        agent_id: str,
        config: dict[str, Any] | None = None,
    ):
        self.bridge_home = Path(bridge_home)
        self.instance_id = _safe_component(instance_id, "HASHI")
        self.agent_id = _safe_component(agent_id, "agent")
        self.config = dict(config or {})
        configured_root = self.config.get("root")
        if configured_root:
            configured_path = Path(str(configured_root)).expanduser()
            base = (
                configured_path
                if configured_path.is_absolute()
                else self.bridge_home / configured_path
            )
        else:
            base = self.bridge_home / "state" / "canonical_audit"
        self.base = base
        self.instance_root = self.base / self.instance_id
        self.root = self.instance_root / self.agent_id
        self.artifacts_root = self.root / "artifacts"
        self.artifact_dir = self.root / "artifacts" / "sha256"
        self.events_path = self.root / "events.jsonl"
        self.lock_path = self.root / ".chain.lock"
        self.artifact_threshold = max(
            1024,
            int(self.config.get("artifact_threshold_bytes") or DEFAULT_ARTIFACT_THRESHOLD),
        )
        self.events_max_bytes = max(
            1024,
            int(
                self.config.get("events_max_bytes")
                or self.config.get("max_bytes")
                or canonical_audit_max_bytes()
            ),
        )
        configured_backups = (
            self.config.get("events_backup_count")
            if self.config.get("events_backup_count") is not None
            else self.config.get("backup_count")
        )
        self.events_backup_count = max(
            0,
            int(
                configured_backups
                if configured_backups is not None
                else canonical_audit_backups()
            ),
        )
        self.text_limit_bytes = max(
            256,
            int(
                self.config["text_limit_bytes"]
                if self.config.get("text_limit_bytes") is not None
                else audit_text_limit_bytes()
            ),
        )
        self.artifact_max_bytes = max(
            0,
            int(
                self.config["artifact_max_bytes"]
                if self.config.get("artifact_max_bytes") is not None
                else artifact_max_bytes()
            ),
        )
        self.artifact_max_age_seconds = (
            max(0, int(self.config["artifact_max_age_days"])) * 24 * 60 * 60
            if self.config.get("artifact_max_age_days") is not None
            else artifact_max_age_seconds()
        )
        self._last_artifact_trim = 0.0
        self._lock = threading.RLock()
        self._key = self._load_encryption_key()
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        # ``mkdir(parents=True)`` applies the process umask to intermediate
        # directories, which can leave an existing canonical root or the
        # instance/artifact namespace world-readable.  Tighten every
        # audit-owned directory on every open, including directories created
        # by an older HASHI build.  Do not chmod ``bridge_home`` or ``state``:
        # they contain unrelated operator-managed data.
        for private_directory in (
            self.base,
            self.instance_root,
            self.root,
            self.artifacts_root,
            self.artifact_dir,
        ):
            _tighten_permissions(private_directory, 0o700)
        if self.events_path.exists():
            _tighten_permissions(self.events_path, 0o600)
        self.lock_path.touch(exist_ok=True)
        _tighten_permissions(self.lock_path, 0o600)
        self._validate_writable_store()
        self._maybe_enforce_artifact_retention(force=True)

    @staticmethod
    def _lock_file(handle, *, exclusive: bool) -> None:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
                os.fsync(handle.fileno())
            handle.seek(0)
            mode = msvcrt.LK_NBLCK if exclusive else msvcrt.LK_NBRLCK
            deadline = time.monotonic() + 30.0
            while True:
                try:
                    msvcrt.locking(handle.fileno(), mode, 1)
                    return
                except OSError:
                    if time.monotonic() >= deadline:
                        raise CanonicalAuditConfigurationError(
                            "timed out acquiring canonical audit chain lock"
                        )
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(
                handle.fileno(),
                fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH,
            )

    @staticmethod
    def _unlock_file(handle) -> None:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def _chain_guard(self, *, exclusive: bool):
        """Serialise the digest chain across runtime and MCP subprocesses."""

        self.root.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+b") as handle:
            self._lock_file(handle, exclusive=exclusive)
            try:
                yield
            finally:
                self._unlock_file(handle)

    def _validate_writable_store(self) -> None:
        """Fail during runtime construction if durable audit cannot be used."""

        try:
            with self._lock:
                with self._chain_guard(exclusive=True):
                    # Validate an existing tail before accepting any new work.
                    self._last_digest()
                    with self.events_path.open("a+b") as handle:
                        _tighten_permissions(self.events_path, 0o600)
                        handle.flush()
                        os.fsync(handle.fileno())
        except CanonicalAuditConfigurationError:
            raise
        except Exception as exc:
            raise CanonicalAuditConfigurationError(
                f"canonical audit store is not durably writable: {exc}"
            ) from exc

    @property
    def encrypted(self) -> bool:
        return self._key is not None

    def descriptor(self) -> dict[str, Any]:
        """Serializable gateway context without copying the encryption key."""

        return {
            "bridge_home": str(self.bridge_home),
            "instance_id": self.instance_id,
            "agent_id": self.agent_id,
            "config": dict(self.config),
        }

    def _load_encryption_key(self) -> bytes | None:
        key_env = str(
            self.config.get("encryption_key_env") or "HASHI_CANONICAL_AUDIT_KEY"
        ).strip()
        raw = os.environ.get(key_env, "").strip()
        required = self.config.get("encryption_required") is True
        if not raw:
            if required:
                raise CanonicalAuditConfigurationError(
                    f"canonical audit encryption key is required in {key_env}"
                )
            return None
        try:
            decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        except Exception:
            decoded = b""
        return decoded if len(decoded) == 32 else hashlib.sha256(raw.encode("utf-8")).digest()

    def _aesgcm(self):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError as exc:
            raise CanonicalAuditConfigurationError(
                "cryptography is required when canonical audit encryption is configured"
            ) from exc
        return AESGCM(self._key)

    def _store_artifact(self, content: bytes, *, media_type: str) -> dict[str, Any]:
        digest = hashlib.sha256(content).hexdigest()
        target_name = digest + (".aesgcm" if self._key is not None else "")
        target = self.artifact_dir / digest[:2] / target_name
        artifact_metadata: dict[str, Any] = {
            "algorithm": "sha256",
            "digest": digest,
            "size_bytes": len(content),
            "media_type": media_type,
            "relative_path": str(target.relative_to(self.root)),
        }
        stored_content = content
        if self._key is not None:
            nonce = hmac.new(
                self._key,
                b"HASHI-CANONICAL-ARTIFACT-v1\0" + bytes.fromhex(digest),
                hashlib.sha256,
            ).digest()[:12]
            stored_content = self._aesgcm().encrypt(
                nonce,
                content,
                b"HASHI-CANONICAL-ARTIFACT-v1",
            )
            artifact_metadata.update(
                {
                    "storage_encoding": "aes-256-gcm",
                    "nonce": base64.b64encode(nonce).decode("ascii"),
                }
            )
        else:
            artifact_metadata["storage_encoding"] = "raw"
        if not target.exists():
            _atomic_write_bytes(target, stored_content)
        self._maybe_enforce_artifact_retention()
        return {"$artifact": artifact_metadata}

    @staticmethod
    def _truncated_text_receipt(encoded: bytes, limit: int) -> dict[str, Any]:
        return {
            "$truncated": True,
            "preview": encoded[:limit].decode("utf-8", errors="ignore"),
            "original_bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }

    def _externalize(self, value: Any, *, key: str = "") -> Any:
        if is_dataclass(value) and not isinstance(value, type):
            return self._externalize(asdict(value))
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, bytes):
            return self._store_artifact(value, media_type="application/octet-stream")
        if isinstance(value, str):
            encoded = value.encode("utf-8")
            if (
                not verbose_logs_enabled()
                and str(key).casefold() in TRUNCATABLE_TEXT_FIELDS
                and len(encoded) > self.text_limit_bytes
            ):
                return self._truncated_text_receipt(encoded, self.text_limit_bytes)
            if len(encoded) > self.artifact_threshold:
                return self._store_artifact(encoded, media_type="text/plain; charset=utf-8")
            return value
        if isinstance(value, dict):
            return {
                str(item_key): self._externalize(item, key=str(item_key))
                for item_key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self._externalize(item) for item in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return repr(value)

    def enforce_artifact_retention(
        self,
        *,
        max_bytes: int | None = None,
        max_age_seconds: int | None = None,
    ) -> int:
        """Bound ``artifacts/sha256`` by total size and age (non-verbose only)."""

        if verbose_logs_enabled():
            return 0
        byte_cap = self.artifact_max_bytes if max_bytes is None else max(0, int(max_bytes))
        age_cap = (
            self.artifact_max_age_seconds
            if max_age_seconds is None
            else max(0, int(max_age_seconds))
        )
        now = time.time()
        candidates: list[tuple[float, int, Path]] = []
        total = 0
        try:
            for path in self.artifact_dir.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    info = path.stat()
                except OSError:
                    continue
                candidates.append((info.st_mtime, info.st_size, path))
                total += info.st_size
        except OSError:
            return 0
        candidates.sort(key=lambda item: item[0])
        removed = 0
        for mtime, size, path in candidates:
            expired = age_cap > 0 and (now - mtime) > age_cap
            oversized = byte_cap > 0 and total > byte_cap
            if not (expired or oversized):
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            total -= size
            removed += 1
            try:
                path.parent.rmdir()
            except OSError:
                pass
        return removed

    def _maybe_enforce_artifact_retention(self, *, force: bool = False) -> None:
        if verbose_logs_enabled():
            return
        now = time.monotonic()
        if not force and now - self._last_artifact_trim < ARTIFACT_RETENTION_INTERVAL_S:
            return
        self._last_artifact_trim = now
        try:
            self.enforce_artifact_retention()
        except Exception:
            pass

    def _last_digest(self) -> str:
        if not self.events_path.exists():
            return ""
        try:
            with self.events_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                position = handle.tell()
                tail = b""
                # A valid append always ends with a newline.  Walk backwards
                # only far enough to load that final record; the chain lock
                # keeps the tail stable while it is verified and extended.
                while position > 0:
                    read_size = min(TAIL_READ_CHUNK_SIZE, position)
                    position -= read_size
                    handle.seek(position)
                    tail = handle.read(read_size) + tail
                    candidate = tail.rstrip()
                    if not candidate:
                        continue
                    if b"\n" not in tail[len(candidate) :]:
                        raise CanonicalAuditConfigurationError(
                            "canonical audit chain tail is unreadable"
                        )
                    line_start = candidate.rfind(b"\n")
                    if line_start >= 0:
                        tail = candidate[line_start + 1 :]
                        break
                    if position == 0:
                        tail = candidate
                        break
                else:
                    return ""
            wrapper = json.loads(tail.decode("utf-8"))
            self._decode_record(wrapper)
            return str(wrapper.get("record_digest") or "")
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise CanonicalAuditConfigurationError(
                "canonical audit chain tail is unreadable"
            )

    def _encode_record(self, event: dict[str, Any]) -> dict[str, Any]:
        clear = json.dumps(
            event, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        if self._key is None:
            payload = {"encoding": "json", "event": event}
        else:
            nonce = os.urandom(12)
            ciphertext = self._aesgcm().encrypt(nonce, clear, b"HASHI-CANONICAL-AUDIT-v1")
            payload = {
                "encoding": "aes-256-gcm",
                "nonce": base64.b64encode(nonce).decode("ascii"),
                "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
            }
        payload["record_digest"] = hashlib.sha256(clear).hexdigest()
        return payload

    def _decode_record(self, wrapper: dict[str, Any]) -> dict[str, Any]:
        if wrapper.get("encoding") == "json":
            event = wrapper.get("event")
            if not isinstance(event, dict):
                raise CanonicalAuditConfigurationError("invalid canonical audit event")
        else:
            if wrapper.get("encoding") != "aes-256-gcm" or self._key is None:
                raise CanonicalAuditConfigurationError(
                    "canonical audit encryption key is unavailable or mismatched"
                )
            nonce = base64.b64decode(str(wrapper.get("nonce") or ""))
            ciphertext = base64.b64decode(str(wrapper.get("ciphertext") or ""))
            clear = self._aesgcm().decrypt(
                nonce, ciphertext, b"HASHI-CANONICAL-AUDIT-v1"
            )
            event = json.loads(clear.decode("utf-8"))
            if not isinstance(event, dict):
                raise CanonicalAuditConfigurationError("invalid canonical audit event")
        clear = json.dumps(
            event, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        expected = hashlib.sha256(clear).hexdigest()
        actual = str(wrapper.get("record_digest") or "")
        if not actual or not hmac.compare_digest(actual, expected):
            raise CanonicalAuditConfigurationError(
                "canonical audit record digest mismatch"
            )
        return event

    def record(
        self,
        event_type: str,
        payload: Any,
        *,
        request_id: str = "",
        provenance: dict[str, Any] | None = None,
    ) -> str:
        return self.record_many(
            (
                {
                    "event_type": event_type,
                    "payload": payload,
                    "request_id": request_id,
                    "provenance": provenance,
                },
            )
        )[0]

    def record_many(self, records: Iterable[Mapping[str, Any]]) -> list[str]:
        """Append multiple independent evidence records in one durable commit.

        Each record keeps its own event id, timestamp, payload, provenance, and
        digest-chain link.  Only the lock acquisition, tail lookup, file open,
        flush, and fsync are grouped.
        """

        pending = [dict(record) for record in records]
        if not pending:
            return []
        event_ids = [str(record.get("event_id") or uuid4()) for record in pending]
        with self._lock:
            with self._chain_guard(exclusive=True):
                previous_digest = self._last_digest()
                wrappers: list[dict[str, Any]] = []
                for event_id, record in zip(event_ids, pending):
                    event = {
                        "schema_version": AUDIT_SCHEMA_VERSION,
                        "event_id": event_id,
                        "event_type": str(record.get("event_type") or ""),
                        "recorded_at": str(
                            record.get("recorded_at")
                            or datetime.now(timezone.utc).isoformat()
                        ),
                        "instance_id": self.instance_id,
                        "agent_id": self.agent_id,
                        "request_id": str(record.get("request_id") or ""),
                        "previous_record_digest": previous_digest,
                        "provenance": self._externalize(
                            dict(record.get("provenance") or {})
                        ),
                        "payload": self._externalize(record.get("payload")),
                    }
                    wrapper = self._encode_record(event)
                    wrappers.append(wrapper)
                    previous_digest = str(wrapper["record_digest"])
                self._append_wrappers_unlocked(wrappers)
        # Projection follows commit. Losing it must not make a committed Tool retryable.
        try:
            from orchestrator.getfile_index import RecentFileIndex
            RecentFileIndex(self).ingest([
                {**record, "event_id": event_id}
                for record, event_id in zip(pending, event_ids)
            ])
        except Exception:
            # Commit has succeeded; mark only the disposable projection for a
            # bounded rebuild, never retry the already committed Tool effect.
            try:
                (self.root / "recent-files.needs-rebuild").touch()
            except OSError:
                pass
            import logging
            logging.getLogger(__name__).warning("Recent-file projection needs reconciliation", exc_info=True)
        return event_ids

    def recent_projection_events(self, *, authorization: Any, max_bytes: int, limit: int) -> list[dict[str, Any]]:
        """Bounded internal derived-index recovery, never a full audit export."""
        AuditAuthorization.parse(authorization).require()
        if not 1 <= max_bytes <= 4 * 1024 * 1024 or not 1 <= limit <= 2000:
            raise ValueError("projection recovery budget invalid")
        with self._lock, self._chain_guard(exclusive=False):
            if not self.events_path.exists():
                return []
            with self.events_path.open("rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                start = max(0, size - max_bytes)
                handle.seek(start)
                data = handle.read(max_bytes)
            lines = data.splitlines()
            if start:
                lines = lines[1:]
            result = []
            for line in lines[-limit:]:
                event = self._decode_record(json.loads(line))
                if event.get("event_type") in {"tool_call", "provider_stream_event"}:
                    result.append(event)
            return result

    def record_batch(self, records: Iterable[Mapping[str, Any]]) -> list[str]:
        """Compatibility alias for callers created before ``record_many``."""

        return self.record_many(records)

    def _append_event_unlocked(self, event: dict[str, Any]) -> None:
        self._append_wrappers_unlocked((self._encode_record(event),))

    def _append_wrappers_unlocked(
        self, wrappers: Iterable[Mapping[str, Any]]
    ) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        content = b"".join(
            json.dumps(
                dict(wrapper),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
            for wrapper in wrappers
        )
        if not content:
            return
        self._rotate_events_if_needed_unlocked(len(content))
        with self.events_path.open("ab") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

    def _events_backup(self, index: int) -> Path:
        return self.events_path.with_name(f"{self.events_path.name}.{index}")

    def _rotate_events_if_needed_unlocked(self, incoming_bytes: int) -> None:
        """Keep ``events.jsonl`` bounded to the configured size and copies."""

        try:
            current_size = self.events_path.stat().st_size
        except OSError:
            return
        if not current_size or current_size + incoming_bytes <= self.events_max_bytes:
            return
        if self.events_backup_count <= 0:
            self.events_path.unlink(missing_ok=True)
            return
        self._events_backup(self.events_backup_count).unlink(missing_ok=True)
        for index in range(self.events_backup_count - 1, 0, -1):
            older = self._events_backup(index)
            if older.exists():
                os.replace(older, self._events_backup(index + 1))
        os.replace(self.events_path, self._events_backup(1))

    def _backup_tail_digest_unlocked(self) -> str:
        """Digest linking the rotated live file to its most recent backup."""

        if self.events_backup_count <= 0:
            return ""
        backup = self._events_backup(1)
        if not backup.exists():
            return ""
        try:
            data = backup.read_bytes().rstrip()
            if not data:
                return ""
            last_line = data.rsplit(b"\n", 1)[-1]
            wrapper = json.loads(last_line.decode("utf-8"))
            return str(wrapper.get("record_digest") or "")
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise CanonicalAuditConfigurationError(
                "canonical audit rotated tail is unreadable"
            )

    def _read_events_unlocked(self) -> list[dict[str, Any]]:
        if not self.events_path.exists():
            return []
        events = []
        previous_digest = self._backup_tail_digest_unlocked()
        for line in self.events_path.read_bytes().splitlines():
            if line.strip():
                wrapper = json.loads(line.decode("utf-8"))
                event = self._decode_record(wrapper)
                if str(event.get("previous_record_digest") or "") != previous_digest:
                    raise CanonicalAuditConfigurationError(
                        "canonical audit chain linkage mismatch"
                    )
                events.append(event)
                previous_digest = str(wrapper.get("record_digest") or "")
        return events

    def read_events(self, authorization: Any) -> list[dict[str, Any]]:
        AuditAuthorization.parse(authorization).require()
        with self._lock:
            with self._chain_guard(exclusive=False):
                return self._read_events_unlocked()

    def read_artifact(self, reference: Any, authorization: Any) -> bytes:
        """Read and verify one authorised content-addressed artifact."""

        AuditAuthorization.parse(authorization).require()
        metadata = (
            reference.get("$artifact")
            if isinstance(reference, dict) and isinstance(reference.get("$artifact"), dict)
            else reference
        )
        if not isinstance(metadata, dict):
            raise CanonicalAuditAccessError("invalid canonical audit artifact reference")
        relative_path = str(metadata.get("relative_path") or "")
        candidate = (self.root / relative_path).resolve(strict=False)
        try:
            candidate.relative_to(self.artifact_dir.resolve(strict=False))
        except ValueError as exc:
            raise CanonicalAuditAccessError("artifact reference escapes canonical store") from exc
        stored = candidate.read_bytes()
        encoding = str(metadata.get("storage_encoding") or "raw")
        if encoding == "aes-256-gcm":
            if self._key is None:
                raise CanonicalAuditConfigurationError(
                    "canonical artifact encryption key is unavailable"
                )
            nonce = base64.b64decode(str(metadata.get("nonce") or ""))
            content = self._aesgcm().decrypt(
                nonce,
                stored,
                b"HASHI-CANONICAL-ARTIFACT-v1",
            )
        elif encoding == "raw":
            content = stored
        else:
            raise CanonicalAuditConfigurationError(
                f"unsupported canonical artifact encoding: {encoding}"
            )
        if hashlib.sha256(content).hexdigest() != str(metadata.get("digest") or ""):
            raise CanonicalAuditConfigurationError("canonical artifact digest mismatch")
        return content

    @staticmethod
    def _artifact_paths(value: Any) -> set[str]:
        found: set[str] = set()
        if isinstance(value, dict):
            metadata = value.get("$artifact")
            if isinstance(metadata, dict) and metadata.get("relative_path"):
                found.add(str(metadata["relative_path"]))
            for item in value.values():
                found.update(CanonicalAuditStore._artifact_paths(item))
        elif isinstance(value, list):
            for item in value:
                found.update(CanonicalAuditStore._artifact_paths(item))
        return found

    def audit_wipe(
        self,
        *,
        authorization: Any,
        confirmation: str,
        event_ids: Iterable[str] | None = None,
    ) -> int:
        auth = AuditAuthorization.parse(authorization)
        auth.require()
        expected = f"DELETE CANONICAL AUDIT {self.instance_id}/{self.agent_id}"
        if confirmation != expected:
            raise CanonicalAuditAccessError("canonical audit wipe confirmation mismatch")
        selected = {str(value) for value in (event_ids or []) if str(value)}
        with self._lock:
            with self._chain_guard(exclusive=True):
                events = self._read_events_unlocked()
                if selected:
                    removed = [event for event in events if event.get("event_id") in selected]
                    kept = [event for event in events if event.get("event_id") not in selected]
                else:
                    removed, kept = events, []

                wrappers = []
                previous_digest = self._backup_tail_digest_unlocked()
                for event in kept:
                    event["previous_record_digest"] = previous_digest
                    wrapper = self._encode_record(event)
                    wrappers.append(wrapper)
                    previous_digest = str(wrapper["record_digest"])
                content = b"".join(
                    json.dumps(
                        wrapper,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    + b"\n"
                    for wrapper in wrappers
                )
                _atomic_write_bytes(self.events_path, content)

                removed_artifacts = set().union(
                    *(self._artifact_paths(event) for event in removed)
                ) if removed else set()
                kept_artifacts = set().union(
                    *(self._artifact_paths(event) for event in kept)
                ) if kept else set()
                for relative_path in sorted(removed_artifacts - kept_artifacts):
                    candidate = (self.root / relative_path).resolve(strict=False)
                    try:
                        candidate.relative_to(self.artifact_dir.resolve(strict=False))
                    except ValueError:
                        continue
                    candidate.unlink(missing_ok=True)
                    try:
                        candidate.parent.rmdir()
                    except OSError:
                        pass

                wipe_event = {
                    "schema_version": AUDIT_SCHEMA_VERSION,
                    "event_id": str(uuid4()),
                    "event_type": "audit_wipe",
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                    "instance_id": self.instance_id,
                    "agent_id": self.agent_id,
                    "request_id": "",
                    "previous_record_digest": previous_digest,
                    "provenance": {"explicit_confirmation": True},
                    "payload": {
                        "deleted_event_ids": [event.get("event_id") for event in removed],
                        "deleted_count": len(removed),
                        "actor": auth.actor,
                        "purpose": auth.purpose,
                    },
                }
                self._append_event_unlocked(wipe_event)
                return len(removed)


@dataclass
class _BufferedAuditRecord:
    record: dict[str, Any]
    thinking: bool = False


@dataclass
class _BufferedAuditBatch:
    records: list[dict[str, Any]]


@dataclass
class _BufferedAuditBarrier:
    future: concurrent.futures.Future[None]


@dataclass
class _ThinkingAggregate:
    request_id: str
    provenance: dict[str, Any]
    stream_payload: dict[str, Any]
    raw_delta: str
    summaries: list[str]
    details: list[str]
    delta_count: int
    first_recorded_at: str
    last_monotonic: float
    character_count: int


class BufferedCanonicalAuditWriter:
    """Lossless asynchronous writer with bounded-frequency thinking records."""

    def __init__(
        self,
        store: CanonicalAuditStore,
        *,
        coalesce_window_s: float = 0.25,
        max_coalesced_deltas: int = 128,
        max_coalesced_chars: int = 64 * 1024,
        flush_timeout_s: float = 5.0,
        name: str = "canonical-audit",
    ) -> None:
        self.store = store
        self.coalesce_window_s = max(0.01, float(coalesce_window_s))
        self.max_coalesced_deltas = max(1, int(max_coalesced_deltas))
        self.max_coalesced_chars = max(1024, int(max_coalesced_chars))
        self.flush_timeout_s = max(0.1, float(flush_timeout_s))
        self._queue: queue.Queue[
            _BufferedAuditRecord | _BufferedAuditBatch | _BufferedAuditBarrier | None
        ] = queue.Queue()
        self._closed = threading.Event()
        self._error_lock = threading.Lock()
        self._error: Exception | None = None
        self._thread = threading.Thread(
            target=self._run,
            name=f"hashi-{name}",
            daemon=True,
        )
        self._thread.start()

    def _raise_if_failed(self) -> None:
        with self._error_lock:
            error = self._error
        if error is not None:
            raise RuntimeError("canonical audit writer failed") from error
        if self._closed.is_set():
            raise RuntimeError("canonical audit writer is closed")

    def record(
        self,
        event_type: str,
        payload: Any,
        *,
        request_id: str = "",
        provenance: dict[str, Any] | None = None,
    ) -> str:
        self._raise_if_failed()
        event_id = str(uuid4())
        self._queue.put(
            _BufferedAuditRecord(
                {
                    "event_id": event_id,
                    "event_type": str(event_type),
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                    "payload": payload,
                    "request_id": str(request_id or ""),
                    "provenance": dict(provenance or {}),
                }
            )
        )
        return event_id

    def record_many(self, records: Iterable[Mapping[str, Any]]) -> list[str]:
        """Queue one already-grouped durable batch without blocking the caller."""

        self._raise_if_failed()
        pending: list[dict[str, Any]] = []
        event_ids: list[str] = []
        for source in records:
            record = dict(source)
            event_id = str(record.get("event_id") or uuid4())
            record.update(
                {
                    "event_id": event_id,
                    "event_type": str(record.get("event_type") or "unknown"),
                    "recorded_at": str(
                        record.get("recorded_at")
                        or datetime.now(timezone.utc).isoformat()
                    ),
                    "request_id": str(record.get("request_id") or ""),
                    "provenance": dict(record.get("provenance") or {}),
                }
            )
            pending.append(record)
            event_ids.append(event_id)
        if pending:
            self._queue.put(_BufferedAuditBatch(pending))
        return event_ids

    def record_batch(self, records: Iterable[Mapping[str, Any]]) -> list[str]:
        """Compatibility alias for the original buffered-writer API."""

        return self.record_many(records)

    def record_thinking(
        self,
        stream_payload: Mapping[str, Any],
        *,
        request_id: str,
        provenance: dict[str, Any] | None = None,
    ) -> str:
        """Queue one exact delta; the worker merges adjacent deltas losslessly."""

        self._raise_if_failed()
        event_id = str(uuid4())
        self._queue.put(
            _BufferedAuditRecord(
                {
                    "event_id": event_id,
                    "event_type": "provider_stream_event",
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                    "payload": dict(stream_payload),
                    "request_id": str(request_id or ""),
                    "provenance": dict(provenance or {}),
                },
                thinking=True,
            )
        )
        return event_id

    def flush(self, timeout_s: float | None = None) -> None:
        self._raise_if_failed()
        future: concurrent.futures.Future[None] = concurrent.futures.Future()
        self._queue.put(_BufferedAuditBarrier(future))
        timeout = self.flush_timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        future.result(timeout=timeout)
        self._raise_if_failed()

    def close(self, timeout_s: float | None = None) -> None:
        if self._closed.is_set():
            return
        timeout = self.flush_timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        self.flush(timeout_s=timeout)
        self._closed.set()
        self._queue.put(None)
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            raise TimeoutError("canonical audit writer did not stop")
        with self._error_lock:
            error = self._error
        if error is not None:
            raise RuntimeError("canonical audit writer failed") from error

    @staticmethod
    def _merge_text(current: list[str], value: Any) -> None:
        text = str(value or "")
        if text:
            current.append(text)

    def _merge_thinking(
        self,
        pending: dict[tuple[str, str, str], _ThinkingAggregate],
        item: _BufferedAuditRecord,
    ) -> bool:
        record = item.record
        request_id = str(record.get("request_id") or "")
        provenance = dict(record.get("provenance") or {})
        key = (
            request_id,
            str(provenance.get("source") or ""),
            str(provenance.get("provider_provenance") or ""),
        )
        payload = dict(record.get("payload") or {})
        raw_delta = str(payload.get("raw_delta") or "")
        now = time.monotonic()
        aggregate = pending.get(key)
        if aggregate is None:
            aggregate = _ThinkingAggregate(
                request_id=request_id,
                provenance=provenance,
                stream_payload=payload,
                raw_delta=raw_delta,
                summaries=[],
                details=[],
                delta_count=0,
                first_recorded_at=str(record.get("recorded_at") or ""),
                last_monotonic=now,
                character_count=0,
            )
            pending[key] = aggregate
        else:
            for field, value in payload.items():
                if field not in {"raw_delta", "summary", "detail"}:
                    aggregate.stream_payload[field] = value
            aggregate.raw_delta += raw_delta
        self._merge_text(aggregate.summaries, payload.get("summary"))
        self._merge_text(aggregate.details, payload.get("detail"))
        aggregate.delta_count += 1
        aggregate.last_monotonic = now
        aggregate.character_count += len(raw_delta)
        return (
            aggregate.delta_count >= self.max_coalesced_deltas
            or aggregate.character_count >= self.max_coalesced_chars
        )

    def _thinking_records(
        self, pending: dict[tuple[str, str, str], _ThinkingAggregate]
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for aggregate in pending.values():
            stream_payload = dict(aggregate.stream_payload)
            stream_payload.update(
                {
                    "raw_delta": aggregate.raw_delta,
                    "summary": "".join(aggregate.summaries),
                    "detail": "".join(aggregate.details),
                    "coalesced_delta_count": aggregate.delta_count,
                    "audit_coalesce_window_s": self.coalesce_window_s,
                }
            )
            records.extend(
                (
                    {
                        "event_type": "provider_stream_event",
                        "recorded_at": aggregate.first_recorded_at,
                        "payload": stream_payload,
                        "request_id": aggregate.request_id,
                        "provenance": aggregate.provenance,
                    },
                    {
                        "event_type": "provider_reasoning",
                        "recorded_at": aggregate.first_recorded_at,
                        "payload": {
                            "availability": "available",
                            "raw_delta": aggregate.raw_delta,
                            "summary": "".join(aggregate.summaries),
                            "detail": "".join(aggregate.details),
                            "coalesced_delta_count": aggregate.delta_count,
                            "audit_coalesce_window_s": self.coalesce_window_s,
                        },
                        "request_id": aggregate.request_id,
                        "provenance": {
                            **aggregate.provenance,
                            "fabricated": False,
                        },
                    },
                )
            )
        return records

    def _write(self, records: list[dict[str, Any]]) -> None:
        if records:
            self.store.record_batch(records)

    def _run(self) -> None:
        pending: dict[tuple[str, str, str], _ThinkingAggregate] = {}
        last_flush = time.monotonic()
        while True:
            timeout = (
                max(0.0, self.coalesce_window_s - (time.monotonic() - last_flush))
                if pending
                else None
            )
            try:
                item = self._queue.get(timeout=timeout)
            except queue.Empty:
                item = "flush"
            try:
                if item is None:
                    self._write(self._thinking_records(pending))
                    return
                if item == "flush":
                    self._write(self._thinking_records(pending))
                    pending.clear()
                    last_flush = time.monotonic()
                    continue
                if isinstance(item, _BufferedAuditBarrier):
                    self._write(self._thinking_records(pending))
                    pending.clear()
                    last_flush = time.monotonic()
                    item.future.set_result(None)
                    continue
                if isinstance(item, _BufferedAuditBatch):
                    records = self._thinking_records(pending)
                    pending.clear()
                    records.extend(item.records)
                    self._write(records)
                    last_flush = time.monotonic()
                    continue
                if item.thinking:
                    threshold_reached = self._merge_thinking(pending, item)
                    if threshold_reached or (
                        time.monotonic() - last_flush >= self.coalesce_window_s
                    ):
                        self._write(self._thinking_records(pending))
                        pending.clear()
                        last_flush = time.monotonic()
                    continue
                records = self._thinking_records(pending)
                pending.clear()
                records.append(item.record)
                self._write(records)
                last_flush = time.monotonic()
            except Exception as exc:
                with self._error_lock:
                    self._error = exc
                if isinstance(item, _BufferedAuditBarrier) and not item.future.done():
                    item.future.set_exception(exc)
                return
