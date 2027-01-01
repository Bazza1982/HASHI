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
import stat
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
# Automatic artifact retention must never walk an oversized historical audit
# under the exclusive chain lock.  Anything larger than the configured
# rotation footprint (with slack) is deferred until rotation retires it.
ARTIFACT_RETENTION_SCAN_MIN_BYTES: Final = 256 * 1024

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
        "raw_delta",
        "summary",
        "detail",
    }
)

# ``/forget`` retention evidence must stay byte-for-byte recoverable: these
# event types are exempt from every generic text-volume bound.
UNTRUNCATED_EVENT_TYPES: Final = frozenset({"pcm_forget.retained"})

ANCHOR_FILE_NAME: Final = "events.anchor"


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


def _replace_bytes(path: Path, content: bytes, *, durable: bool) -> None:
    """Atomically replace ``path``, optionally without a durability fsync.

    Evidence-bearing files keep their fsync through ``_atomic_write_bytes``.
    Rebuildable bookkeeping passes ``durable=False`` so maintenance never adds
    a second fsync to an audit batch.
    """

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
            if durable:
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


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    _replace_bytes(path, content, durable=True)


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
        self.retention_stamp_path = self.root / ".artifact-retention.json"
        self._last_artifact_trim = 0.0
        self._deferred_retention_bytes = 0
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
        self._last_artifact_trim, self._deferred_retention_bytes = (
            self._load_retention_stamp()
        )
        # What the on-disk stamp currently says; used to skip rewrites.
        self._stamp_written_at = self._last_artifact_trim
        self._stamp_deferred_bytes = self._deferred_retention_bytes
        self._validate_writable_store()
        # Artifact retention is intentionally NOT run here: constructing a
        # store must not walk and decode every retained segment (production
        # audit files can be hundreds of GB).  It runs from throttled
        # maintenance points instead (see ``_maybe_enforce_artifact_retention``).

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
        if target.exists():
            # Reuse refreshes recency so a deduplicated artifact is never aged
            # out while it is still referenced by a current record.
            try:
                os.utime(target, None)
            except OSError:
                pass
        else:
            _atomic_write_bytes(target, stored_content)
        return {"$artifact": artifact_metadata}

    @staticmethod
    def _truncated_text_receipt(encoded: bytes, limit: int) -> dict[str, Any]:
        return {
            "$truncated": True,
            "preview": encoded[:limit].decode("utf-8", errors="ignore"),
            "original_bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }

    def _externalize(self, value: Any, *, key: str = "", truncate: bool = True) -> Any:
        if is_dataclass(value) and not isinstance(value, type):
            return self._externalize(asdict(value), truncate=truncate)
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, bytes):
            return self._store_artifact(value, media_type="application/octet-stream")
        if isinstance(value, str):
            encoded = value.encode("utf-8")
            if (
                truncate
                and not verbose_logs_enabled()
                and str(key).casefold() in TRUNCATABLE_TEXT_FIELDS
                and len(encoded) > self.text_limit_bytes
            ):
                return self._truncated_text_receipt(encoded, self.text_limit_bytes)
            if len(encoded) > self.artifact_threshold:
                return self._store_artifact(encoded, media_type="text/plain; charset=utf-8")
            return value
        if isinstance(value, dict):
            return {
                str(item_key): self._externalize(item, key=str(item_key), truncate=truncate)
                for item_key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self._externalize(item, truncate=truncate) for item in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return repr(value)

    def _referenced_artifact_paths(self) -> set[str]:
        """Artifact paths referenced by any event still held in the segments."""

        referenced: set[str] = set()
        for segment in self._iter_segments_oldest_first():
            try:
                handle = segment.open("rb")
            except OSError as exc:
                raise CanonicalAuditConfigurationError(
                    "canonical audit segment is unreadable"
                ) from exc
            try:
                with handle:
                    for raw_line in handle:
                        if not raw_line.strip():
                            continue
                        wrapper = json.loads(raw_line.decode("utf-8"))
                        event = self._decode_record(wrapper)
                        referenced.update(self._artifact_paths(event))
            except CanonicalAuditConfigurationError:
                raise
            except Exception as exc:
                raise CanonicalAuditConfigurationError(
                    "canonical audit segment is unreadable"
                ) from exc
        return {self._normalise_artifact_path(item) for item in referenced}

    @staticmethod
    def _normalise_artifact_path(relative_path: str) -> str:
        return str(relative_path).replace("\\", "/").casefold()

    def _artifact_usage(self) -> tuple[int, float | None]:
        """Cheap total-bytes / oldest-mtime view of the artifact directory."""

        total = 0
        oldest: float | None = None
        try:
            for path in self.artifact_dir.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    info = path.stat()
                except OSError:
                    continue
                total += info.st_size
                if oldest is None or info.st_mtime < oldest:
                    oldest = info.st_mtime
        except OSError:
            pass
        return total, oldest

    def enforce_artifact_retention(
        self,
        *,
        max_bytes: int | None = None,
        max_age_seconds: int | None = None,
        protected: Iterable[str] = (),
    ) -> int:
        """Bound unreferenced ``artifacts/sha256`` by total size and age.

        Reference discovery and deletion run under the same exclusive
        cross-process chain lock writers hold while committing an artifact,
        so an artifact committed by another writer can never be mistaken for
        an unreferenced orphan and deleted mid-flight.
        """

        if verbose_logs_enabled():
            return 0
        with self._lock:
            with self._chain_guard(exclusive=True):
                return self._enforce_artifact_retention_locked(
                    max_bytes=max_bytes,
                    max_age_seconds=max_age_seconds,
                    protected=protected,
                )

    def _enforce_artifact_retention_locked(
        self,
        *,
        max_bytes: int | None = None,
        max_age_seconds: int | None = None,
        protected: Iterable[str] = (),
    ) -> int:
        byte_cap = self.artifact_max_bytes if max_bytes is None else max(0, int(max_bytes))
        age_cap = (
            self.artifact_max_age_seconds
            if max_age_seconds is None
            else max(0, int(max_age_seconds))
        )
        # Evidence that a retained event still points at must never be pruned,
        # even when it is old or the store is over its size budget.
        keep = self._referenced_artifact_paths()
        keep.update(self._normalise_artifact_path(item) for item in protected)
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
            try:
                relative = self._normalise_artifact_path(str(path.relative_to(self.root)))
            except ValueError:
                relative = ""
            if relative and relative in keep:
                continue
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

    def _load_retention_stamp(self) -> tuple[float, int]:
        """Restore the throttled-maintenance clock across Store instances."""

        try:
            state = json.loads(self.retention_stamp_path.read_text(encoding="utf-8"))
        except Exception:
            return float("-inf"), 0
        if not isinstance(state, dict):
            return float("-inf"), 0
        checked = state.get("checked_epoch")
        try:
            deferred = max(0, int(state.get("deferred_bytes") or 0))
        except (TypeError, ValueError):
            deferred = 0
        if not isinstance(checked, (int, float)) or checked <= 0:
            return float("-inf"), deferred
        age = max(0.0, time.time() - float(checked))
        return max(0.0, time.monotonic() - age), deferred

    def _write_retention_stamp(self, *, deferred_bytes: int) -> None:
        """Persist the rebuildable maintenance state without extra durability.

        The audit body keeps its single fsync per batch; this disposable stamp
        is replaced atomically without one.  It is also skipped while neither
        the deferred state nor the throttling clock moved, so consecutive
        deferred batches do not rewrite it.
        """

        deferred = max(0, int(deferred_bytes))
        now = time.monotonic()
        # The deferred state is a decision (defer or not), not the exact byte
        # footprint: the live segment grows with every batch, so comparing the
        # raw numbers would rewrite the stamp on each append again.
        if (
            (deferred > 0) == (self._stamp_deferred_bytes > 0)
            and (now - self._stamp_written_at) < ARTIFACT_RETENTION_INTERVAL_S
        ):
            return
        state = {
            "checked_epoch": time.time(),
            "deferred_bytes": deferred,
        }
        try:
            _replace_bytes(
                self.retention_stamp_path,
                json.dumps(state, ensure_ascii=False).encode("utf-8"),
                durable=False,
            )
            _tighten_permissions(self.retention_stamp_path, 0o600)
            self._stamp_written_at = now
            self._stamp_deferred_bytes = deferred
        except Exception:
            pass

    def _artifact_retention_scan_budget(self) -> int:
        normal_footprint = self.events_max_bytes * (self.events_backup_count + 1) * 2
        return max(ARTIFACT_RETENTION_SCAN_MIN_BYTES, normal_footprint)

    def _retained_segment_bytes(self) -> int | None:
        """Cheap byte footprint of all retained segments (never reads bodies)."""

        try:
            segments = self._iter_segments_oldest_first()
        except CanonicalAuditConfigurationError:
            return None
        total = 0
        for segment in segments:
            try:
                total += segment.stat().st_size
            except FileNotFoundError:
                continue
            except OSError:
                return None
        return total

    def _defer_oversized_retention(self, footprint: int, now: float) -> None:
        self._last_artifact_trim = now
        self._deferred_retention_bytes = footprint
        self._write_retention_stamp(deferred_bytes=footprint)

    def _maybe_enforce_artifact_retention(self, *, force: bool = False) -> None:
        """Throttled maintenance point; never does an unbounded scan on open."""

        if verbose_logs_enabled():
            return
        now = time.monotonic()
        if not force and now - self._last_artifact_trim < ARTIFACT_RETENTION_INTERVAL_S:
            if not self._deferred_retention_bytes:
                return
            # A previously deferred clean-up becomes eligible as soon as
            # natural rotation retires enough oversized history.
            footprint = self._retained_segment_bytes()
            if footprint is None:
                return
            if footprint > self._artifact_retention_scan_budget():
                self._defer_oversized_retention(footprint, now)
                return
        try:
            total, oldest = self._artifact_usage()
            if not force:
                over_size = self.artifact_max_bytes > 0 and total > self.artifact_max_bytes
                over_age = (
                    self.artifact_max_age_seconds > 0
                    and oldest is not None
                    and (time.time() - oldest) > self.artifact_max_age_seconds
                )
                if not (over_size or over_age):
                    self._last_artifact_trim = now
                    self._deferred_retention_bytes = 0
                    self._write_retention_stamp(deferred_bytes=0)
                    return
                footprint = self._retained_segment_bytes()
                if footprint is None:
                    return
                if footprint > self._artifact_retention_scan_budget():
                    # Defer rather than holding the exclusive chain lock for
                    # a full scan of history retention has not yet retired.
                    self._defer_oversized_retention(footprint, now)
                    return
            self._last_artifact_trim = now
            self._deferred_retention_bytes = 0
            self._write_retention_stamp(deferred_bytes=0)
            self.enforce_artifact_retention()
        except Exception:
            pass

    @property
    def anchor_path(self) -> Path:
        return self.root / ANCHOR_FILE_NAME

    def _read_anchor(self) -> str:
        """Digest the first retained record may legitimately link back to."""

        try:
            return self.anchor_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _write_anchor(self, digest: str) -> None:
        try:
            if digest:
                _atomic_write_bytes(self.anchor_path, digest.encode("utf-8"))
            else:
                self.anchor_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _existing_backup_indexes(self) -> list[int]:
        """Backup segment numbers that exist, oldest (highest) first.

        A directory-enumeration failure must never masquerade as "no
        backups": that would let rotation overwrite ``.1`` and let artifact
        retention delete still-referenced evidence.  It raises instead.
        """

        events_path = self.events_path
        if not isinstance(events_path, Path):
            return []
        prefix = events_path.name + "."
        indexes: list[int] = []
        try:
            entries = list(events_path.parent.iterdir())
        except OSError as exc:
            raise CanonicalAuditConfigurationError(
                "canonical audit segment directory is unreadable"
            ) from exc
        for entry in entries:
            if not entry.name.startswith(prefix):
                continue
            suffix = entry.name[len(prefix) :]
            if suffix.isdigit():
                try:
                    # ``Path.is_file`` turns some ``OSError`` values into
                    # ``False`` on older interpreters, which would hide a
                    # backup segment and let a wipe drop the records (and
                    # attachments) it still holds.  Only an absent entry is
                    # skipped; every other inspection failure raises.
                    info = entry.stat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise CanonicalAuditConfigurationError(
                        "canonical audit segment directory is unreadable"
                    ) from exc
                if stat.S_ISREG(info.st_mode):
                    indexes.append(int(suffix))
        return sorted(indexes, reverse=True)

    @staticmethod
    def _path_exists_strict(path: Path, *, message: str) -> bool:
        """True when ``path`` exists; only ``FileNotFoundError`` means absent.

        A permission or other ``OSError`` failure while inspecting the live
        segment must never be mistaken for "no live segment": a wipe would
        then drop the live records it did not select (and sweep their
        attachments).  Every failure other than an absent path aborts.
        """

        try:
            # ``Path.exists`` hides some ``OSError`` values (for example a bad
            # file descriptor), so inspect with the raw ``stat()`` as well.
            path.stat()
            path.exists()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise CanonicalAuditConfigurationError(message) from exc
        return True

    def _iter_segments_oldest_first(self) -> list[Path]:
        """All retained ``events.jsonl`` segments in chain order."""

        segments = [self._events_backup(index) for index in self._existing_backup_indexes()]
        if self._path_exists_strict(
            self.events_path,
            message="canonical audit live segment is unreadable",
        ):
            segments.append(self.events_path)
        return segments

    @staticmethod
    def _tail_line_from_handle(handle, *, message: str) -> bytes:
        """Read only the final JSONL record; never load a whole segment."""

        try:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            tail = b""
            # A valid append always ends with a newline.  Walk backwards only
            # far enough to load that final record; the chain lock keeps the
            # tail stable while it is verified and extended.
            while position > 0:
                read_size = min(TAIL_READ_CHUNK_SIZE, position)
                position -= read_size
                handle.seek(position)
                tail = handle.read(read_size) + tail
                candidate = tail.rstrip()
                if not candidate:
                    continue
                if b"\n" not in tail[len(candidate) :]:
                    raise CanonicalAuditConfigurationError(message)
                line_start = candidate.rfind(b"\n")
                if line_start >= 0:
                    tail = candidate[line_start + 1 :]
                    break
                if position == 0:
                    tail = candidate
                    break
            else:
                return b""
        except CanonicalAuditConfigurationError:
            raise
        except OSError:
            raise CanonicalAuditConfigurationError(message)
        return tail

    def _tail_digest_of_path(self, path: Any) -> str:
        """Bounded tail digest of one segment; empty when absent or blank."""

        message = "canonical audit chain tail is unreadable"
        try:
            if not path.exists():
                return ""
            with path.open("rb") as handle:
                tail = self._tail_line_from_handle(handle, message=message)
        except CanonicalAuditConfigurationError:
            raise
        except (OSError, UnicodeError):
            raise CanonicalAuditConfigurationError(message)
        if not tail:
            return ""
        try:
            wrapper = json.loads(tail.decode("utf-8"))
            self._decode_record(wrapper)
        except (UnicodeError, json.JSONDecodeError):
            raise CanonicalAuditConfigurationError(message)
        return str(wrapper.get("record_digest") or "")

    def _last_digest(self) -> str:
        try:
            if self.events_path.exists():
                with self.events_path.open("rb") as handle:
                    tail = self._tail_line_from_handle(
                        handle, message="canonical audit chain tail is unreadable"
                    )
                if tail:
                    wrapper = json.loads(tail.decode("utf-8"))
                    self._decode_record(wrapper)
                    return str(wrapper.get("record_digest") or "")
        except CanonicalAuditConfigurationError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise CanonicalAuditConfigurationError(
                "canonical audit chain tail is unreadable"
            )
        # The live segment is empty or missing: continue from the newest
        # retained backup, then from the anchor of history already dropped.
        for backup in reversed(self._iter_segments_oldest_first()):
            if backup == self.events_path:
                continue
            digest = self._tail_digest_of_path(backup)
            if digest:
                return digest
        return self._read_anchor()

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
                    event_type = str(record.get("event_type") or "")
                    event = {
                        "schema_version": AUDIT_SCHEMA_VERSION,
                        "event_id": event_id,
                        "event_type": event_type,
                        "recorded_at": str(
                            record.get("recorded_at")
                            or datetime.now(timezone.utc).isoformat()
                        ),
                        "instance_id": self.instance_id,
                        "agent_id": self.agent_id,
                        "request_id": str(record.get("request_id") or ""),
                        "previous_record_digest": previous_digest,
                        "provenance": self._externalize(
                            dict(record.get("provenance") or {}),
                            truncate=event_type not in UNTRUNCATED_EVENT_TYPES,
                        ),
                        "payload": self._externalize(
                            record.get("payload"),
                            truncate=event_type not in UNTRUNCATED_EVENT_TYPES,
                        ),
                    }
                    wrapper = self._encode_record(event)
                    wrappers.append(wrapper)
                    previous_digest = str(wrapper["record_digest"])
                self._append_wrappers_unlocked(wrappers)
        # Retention runs after commit so the just-written references are
        # visible to the reference scan and cannot be pruned mid-record.
        self._maybe_enforce_artifact_retention()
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
        """Bounded internal derived-index recovery across rotated segments."""
        AuditAuthorization.parse(authorization).require()
        if not 1 <= max_bytes <= 4 * 1024 * 1024 or not 1 <= limit <= 2000:
            raise ValueError("projection recovery budget invalid")
        with self._lock, self._chain_guard(exclusive=False):
            newest_first: list[dict[str, Any]] = []
            remaining = max_bytes
            for segment in reversed(self._iter_segments_oldest_first()):
                if remaining <= 0 or len(newest_first) >= limit:
                    break
                try:
                    size = segment.stat().st_size
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise CanonicalAuditConfigurationError(
                        "canonical audit segment is unreadable"
                    ) from exc
                if size <= 0:
                    continue
                read_size = min(remaining, size)
                try:
                    with segment.open("rb") as handle:
                        start = size - read_size
                        handle.seek(start)
                        data = handle.read(read_size)
                except OSError as exc:
                    raise CanonicalAuditConfigurationError(
                        "canonical audit segment is unreadable"
                    ) from exc
                remaining -= len(data)
                lines = data.splitlines()
                if start:
                    lines = lines[1:]
                for raw in reversed(lines):
                    if len(newest_first) >= limit:
                        break
                    if not raw.strip():
                        continue
                    event = self._decode_record(json.loads(raw))
                    if event.get("event_type") in {
                        "tool_call",
                        "provider_stream_event",
                    }:
                        newest_first.append(event)
            newest_first.reverse()
            return newest_first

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
        """Keep ``events.jsonl`` bounded to the configured size and copies.

        Rotation degrades safely: when a segment cannot be moved (a reader
        still holds it open on Windows) the existing chain is left untouched
        and the new record is appended to the live file so no evidence is
        ever dropped or overwritten.
        """

        try:
            current_size = self.events_path.stat().st_size
        except OSError:
            return
        if not current_size or current_size + incoming_bytes <= self.events_max_bytes:
            return
        if self.events_backup_count <= 0:
            self._rotate_without_backups_unlocked()
            return
        # Enumerate the existing backups before detaching anything: an
        # unreadable directory must abandon rotation (never overwrite ``.1``)
        # and keep appending to the live segment so the chain stays intact.
        try:
            backup_indexes = self._existing_backup_indexes()
        except CanonicalAuditConfigurationError:
            return
        token = uuid4().hex
        rotating = self.events_path.with_name(self.events_path.name + ".rotating")
        try:
            # Detach the live segment first: if a reader holds it open on
            # Windows (WinError 32) nothing else has been touched yet and the
            # record is appended to the existing live file instead.
            os.replace(self.events_path, rotating)
        except OSError:
            return
        # Stage every existing backup before placing anything.  Deleting the
        # evicted oldest backup happens only after the new layout is in place;
        # any failure restores every original path exactly.
        staged: list[tuple[Path, Path, int]] = []
        placed: list[tuple[Path, Path]] = []
        try:
            for index in backup_indexes:
                original = self._events_backup(index)
                staged_path = original.with_name(f".{original.name}.{token}.old")
                os.replace(original, staged_path)
                staged.append((original, staged_path, index))
        except OSError:
            for original, staged_path, _index in reversed(staged):
                try:
                    os.replace(staged_path, original)
                except OSError:
                    pass
            try:
                os.replace(rotating, self.events_path)
            except OSError:
                pass
            return
        try:
            for original, staged_path, index in staged:
                if index < self.events_backup_count:
                    destination = self._events_backup(index + 1)
                    os.replace(staged_path, destination)
                    placed.append((destination, staged_path))
            newest = self._events_backup(1)
            os.replace(rotating, newest)
            placed.append((newest, rotating))
        except OSError:
            for destination, source in reversed(placed):
                try:
                    os.replace(destination, source)
                except OSError:
                    pass
            for original, staged_path, _index in reversed(staged):
                try:
                    os.replace(staged_path, original)
                except OSError:
                    pass
            try:
                os.replace(rotating, self.events_path)
            except OSError:
                pass
            return
        for _original, staged_path, index in staged:
            if index >= self.events_backup_count:
                try:
                    staged_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _rotate_without_backups_unlocked(self) -> None:
        """Drop the live segment and any residual history under a new anchor.

        ``backup_count == 0`` normally has no backups, but a targeted wipe
        (``truncate=False``) can leave historical segments behind.  Those must
        be evicted together with the live segment, otherwise the appended
        record links to the anchor while older segments remain readable and
        chain validation fails.  Every failure restores the old layout so the
        record is still appended and the chain stays valid.
        """

        dropped_digest = self._live_tail_digest_unlocked()
        if not dropped_digest:
            return
        try:
            backup_indexes = self._existing_backup_indexes()
        except CanonicalAuditConfigurationError:
            return
        rotating = self.events_path.with_name(self.events_path.name + ".rotating")
        try:
            os.replace(self.events_path, rotating)
        except OSError:
            return
        token = uuid4().hex
        staged: list[tuple[Path, Path]] = []
        try:
            for index in backup_indexes:
                original = self._events_backup(index)
                staged_path = original.with_name(f".{original.name}.{token}.old")
                os.replace(original, staged_path)
                staged.append((original, staged_path))
            _atomic_write_bytes(self.anchor_path, dropped_digest.encode("utf-8"))
        except Exception:
            for original, staged_path in reversed(staged):
                try:
                    os.replace(staged_path, original)
                except OSError:
                    pass
            try:
                os.replace(rotating, self.events_path)
            except OSError:
                pass
            return
        try:
            rotating.unlink(missing_ok=True)
        except OSError:
            pass
        for _original, staged_path in staged:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _live_tail_digest_unlocked(self) -> str:
        """Bounded tail digest of the live segment (empty when unavailable)."""

        try:
            return self._tail_digest_of_path(self.events_path)
        except CanonicalAuditConfigurationError:
            return ""

    def _backup_tail_digest_unlocked(self) -> str:
        """Bounded tail digest of the most recent backup segment."""

        if self.events_backup_count <= 0:
            return ""
        backup = self._events_backup(1)
        if not backup.exists():
            return ""
        try:
            return self._tail_digest_of_path(backup)
        except CanonicalAuditConfigurationError:
            raise CanonicalAuditConfigurationError(
                "canonical audit rotated tail is unreadable"
            )

    def _read_events_unlocked(self) -> list[dict[str, Any]]:
        """Stream every retained segment (``.N`` … ``.1``, live) in chain order."""

        segments = self._iter_segments_oldest_first()
        events: list[dict[str, Any]] = []
        previous_digest = ""
        first_record = True
        has_backups = any(segment != self.events_path for segment in segments)
        for segment in segments:
            try:
                handle = segment.open("rb")
            except OSError as exc:
                # Never silently skip a retained segment: ignoring the oldest
                # segment would make a later rewrite drop unselected history.
                raise CanonicalAuditConfigurationError(
                    "canonical audit segment is unreadable"
                ) from exc
            try:
                with handle:
                    for raw_line in handle:
                        if not raw_line.strip():
                            continue
                        wrapper = json.loads(raw_line.decode("utf-8"))
                        event = self._decode_record(wrapper)
                        linked = str(event.get("previous_record_digest") or "")
                        if first_record:
                            # When history was rotated away the oldest retained
                            # record legitimately links to a dropped predecessor.
                            expected = None if has_backups else self._read_anchor()
                            if expected is not None and linked != expected:
                                raise CanonicalAuditConfigurationError(
                                    "canonical audit chain linkage mismatch"
                                )
                            first_record = False
                        elif linked != previous_digest:
                            raise CanonicalAuditConfigurationError(
                                "canonical audit chain linkage mismatch"
                            )
                        events.append(event)
                        previous_digest = str(wrapper.get("record_digest") or "")
            except CanonicalAuditConfigurationError:
                raise
            except Exception as exc:
                raise CanonicalAuditConfigurationError(
                    "canonical audit segment is unreadable"
                ) from exc
        return events

    def _rewrite_all_segments_unlocked(
        self,
        chained: list[tuple[str, Mapping[str, Any]]],
        *,
        truncate: bool = True,
    ) -> None:
        """Replace every retained segment with one re-chained, bounded chain.

        ``chained`` pairs each encoded wrapper with the ``previous`` digest it
        was written with, so a truncated oldest chunk can be anchored later.

        Targeted wipes pass ``truncate=False``: capacity eviction (``backup_count``)
        and operator-selected deletion are fully decoupled, so unselected
        history is never dropped while removing a specific record.
        """

        chunks: list[tuple[bytes, str]] = []
        current = b""
        first_previous = ""
        for previous, wrapper in chained:
            line = (
                json.dumps(
                    dict(wrapper),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
            )
            if current and len(current) + len(line) > self.events_max_bytes:
                chunks.append((current, first_previous))
                current = b""
            if not current:
                first_previous = previous
            current += line
        if current:
            chunks.append((current, first_previous))
        if truncate:
            keep = chunks[-(self.events_backup_count + 1) :] if chunks else []
            truncated = len(keep) < len(chunks)
        else:
            keep = chunks
            truncated = False
        anchor_value = keep[0][1] if keep and truncated else ""
        live = keep[-1][0] if keep else b""
        new_segments: list[tuple[Path, bytes]] = [
            (self._events_backup(offset), chunk)
            for offset, (chunk, _first) in enumerate(reversed(keep[:-1]), start=1)
        ]
        new_segments.append((self.events_path, live))
        self._replace_layout_unlocked(new_segments, anchor_value)

    def _replace_layout_unlocked(
        self,
        new_segments: list[tuple[Path, bytes]],
        anchor_value: str,
    ) -> None:
        """Two-phase, rollback-safe replacement of every retained segment.

        Phase 1 writes every new segment (and anchor) to private temporary
        paths without touching the live chain.  Phase 2 stashes the existing
        segments aside, moves the staged files into place, and only then
        deletes the stash.  A failure at any point (for example WinError 32
        because a reader holds a segment open on Windows) restores the old
        layout byte-for-byte and raises.
        """

        token = uuid4().hex
        # Enumerate the existing layout before staging anything: an unreadable
        # directory aborts the rewrite with the chain untouched.
        old_files: list[Path] = []
        if self._path_exists_strict(
            self.events_path,
            message="canonical audit live segment is unreadable",
        ):
            old_files.append(self.events_path)
        for index in self._existing_backup_indexes():
            old_files.append(self._events_backup(index))
        if self._path_exists_strict(
            self.anchor_path,
            message="canonical audit anchor is unreadable",
        ):
            old_files.append(self.anchor_path)

        new_paths: list[tuple[Path, Path]] = []
        new_anchor: Path | None = None
        try:
            for final, content in new_segments:
                staged = final.with_name(f".{final.name}.{token}.new")
                _atomic_write_bytes(staged, content)
                new_paths.append((final, staged))
            if anchor_value:
                new_anchor = self.anchor_path.with_name(
                    f".{self.anchor_path.name}.{token}.new"
                )
                _atomic_write_bytes(new_anchor, anchor_value.encode("utf-8"))
        except Exception as exc:
            for _final, staged in new_paths:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    pass
            if new_anchor is not None:
                try:
                    new_anchor.unlink(missing_ok=True)
                except OSError:
                    pass
            raise CanonicalAuditConfigurationError(
                f"canonical audit rewrite could not be staged: {exc}"
            ) from exc

        stashed: list[tuple[Path, Path]] = []
        placed: list[Path] = []
        try:
            for old in old_files:
                stash = old.with_name(f".{old.name}.{token}.old")
                os.replace(old, stash)
                stashed.append((old, stash))
            for final, staged in new_paths:
                os.replace(staged, final)
                placed.append(final)
            if new_anchor is not None:
                os.replace(new_anchor, self.anchor_path)
                placed.append(self.anchor_path)
                new_anchor = None
        except Exception as exc:
            for final in reversed(placed):
                try:
                    final.unlink(missing_ok=True)
                except OSError:
                    pass
            for old, stash in reversed(stashed):
                try:
                    os.replace(stash, old)
                except OSError:
                    pass
            for _final, staged in new_paths:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    pass
            if new_anchor is not None:
                try:
                    new_anchor.unlink(missing_ok=True)
                except OSError:
                    pass
            raise CanonicalAuditConfigurationError(
                f"canonical audit rewrite failed and was rolled back: {exc}"
            ) from exc
        residue: list[Path] = []
        for _old, stash in stashed:
            try:
                stash.unlink(missing_ok=True)
            except OSError:
                residue.append(stash)
        if residue:
            # The new layout is already committed, but the old bytes (and any
            # wiped record inside them) still sit in private staging files.
            # Never report success; the next wipe sweeps this residue.
            raise CanonicalAuditConfigurationError(
                "canonical audit rewrite left staging files behind; retry to clean up"
            )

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

    def _staging_residue_unlocked(self) -> list[Path]:
        """Private staging files left behind by an interrupted rewrite."""

        residue: list[Path] = []
        bases = (self.events_path.name, self.anchor_path.name)
        try:
            entries = list(self.root.iterdir())
        except OSError as exc:
            raise CanonicalAuditConfigurationError(
                "canonical audit segment directory is unreadable"
            ) from exc
        for entry in entries:
            name = entry.name
            if not name.startswith("."):
                continue
            for base in bases:
                if not name.startswith(f".{base}."):
                    continue
                if name.endswith((".old", ".new", ".tmp")):
                    residue.append(entry)
                break
        return residue

    def _sweep_staging_residue_unlocked(self) -> None:
        """Remove staging residue from an earlier failed rewrite or rotation."""

        residue = self._staging_residue_unlocked()
        if not residue:
            return
        if not self._path_exists_strict(
            self.events_path,
            message="canonical audit live segment is unreadable",
        ):
            # Without a live segment these files may be the only remaining
            # copy of the chain: never delete them, fail loudly instead.
            raise CanonicalAuditConfigurationError(
                "canonical audit staging residue exists without a live segment"
            )
        failures: list[Path] = []
        for path in residue:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                failures.append(path)
        if failures:
            raise CanonicalAuditConfigurationError(
                "canonical audit staging residue could not be removed"
            )

    def _artifact_files_strict(self) -> list[Path]:
        """Every file below the artifact directory, with errors propagated.

        ``Path.rglob`` stops descending silently when a subdirectory cannot be
        enumerated, and the previous sweep skipped every ``OSError`` while
        inspecting a candidate (for example a ``.deleting`` staging file).
        Either way a wipe could report success while deleted attachment bytes
        still sat on disk, so the walk and the per-file check fail loudly.
        """

        errors: list[OSError] = []

        def record(error: OSError) -> None:
            if not isinstance(error, FileNotFoundError):
                errors.append(error)

        candidates: list[Path] = []
        for directory, _dirnames, filenames in os.walk(
            self.artifact_dir, onerror=record, followlinks=False
        ):
            base = Path(directory)
            for name in filenames:
                candidates.append(base / name)
        if errors:
            raise CanonicalAuditConfigurationError(
                "canonical audit artifact directory is unreadable"
            ) from errors[0]
        return sorted(candidates)

    def _sweep_unreferenced_artifacts_unlocked(self, keep: Iterable[str]) -> None:
        """Delete every attachment no retained event references any more.

        Called under the exclusive chain lock right after a wipe commits, so
        staged deletions and residue from an earlier interrupted wipe are all
        removed; any file that cannot be enumerated, inspected or deleted
        raises instead of silently reporting a completed wipe.
        """

        referenced = {self._normalise_artifact_path(item) for item in keep}
        failures: list[Path] = []
        for path in self._artifact_files_strict():
            try:
                # ``Path.is_file`` is a thin wrapper over ``os.path.isfile``
                # and swallows every ``OSError`` on this interpreter, so an
                # explicit ``stat()`` decides — and any failure to inspect a
                # candidate (for example a ``.deleting`` staging file) aborts
                # rather than being skipped as if it were gone.
                path.is_file()
                info = path.stat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise CanonicalAuditConfigurationError(
                    "canonical audit artifact could not be inspected"
                ) from exc
            if not stat.S_ISREG(info.st_mode):
                continue
            try:
                relative = self._normalise_artifact_path(str(path.relative_to(self.root)))
            except ValueError as exc:
                raise CanonicalAuditConfigurationError(
                    "canonical audit artifact lies outside the store"
                ) from exc
            if relative in referenced:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                failures.append(path)
                continue
            try:
                path.parent.rmdir()
            except OSError:
                pass
        if failures:
            raise CanonicalAuditConfigurationError(
                "canonical audit unreferenced attachments could not be removed"
            )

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
                # A wipe whose final deletion step was interrupted leaves
                # private staging files: retrying sweeps them first, and
                # refuses to report success while they cannot be removed.
                self._sweep_staging_residue_unlocked()
                if selected:
                    removed = [event for event in events if event.get("event_id") in selected]
                    kept = [event for event in events if event.get("event_id") not in selected]
                else:
                    removed, kept = events, []

                chained: list[tuple[str, Mapping[str, Any]]] = []
                previous_digest = ""
                for event in kept:
                    event["previous_record_digest"] = previous_digest
                    wrapper = self._encode_record(event)
                    chained.append((previous_digest, wrapper))
                    previous_digest = str(wrapper["record_digest"])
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
                wipe_wrapper = self._encode_record(wipe_event)
                chained.append((previous_digest, wipe_wrapper))
                previous_digest = str(wipe_wrapper["record_digest"])
                removed_artifacts = set().union(
                    *(self._artifact_paths(event) for event in removed)
                ) if removed else set()
                kept_artifacts = set().union(
                    *(self._artifact_paths(event) for event in kept)
                ) if kept else set()
                # Move the soon-to-be-orphaned attachments aside *before* the
                # chain is rewritten: an attachment held open on Windows
                # (WinError 32) aborts the wipe with the chain untouched and
                # fully retryable, instead of committing a deletion record
                # and leaving the file behind forever.
                token = uuid4().hex
                staged_artifacts: list[tuple[Path, Path]] = []
                try:
                    for relative_path in sorted(removed_artifacts - kept_artifacts):
                        candidate = (self.root / relative_path).resolve(strict=False)
                        try:
                            candidate.relative_to(self.artifact_dir.resolve(strict=False))
                        except ValueError:
                            continue
                        if not self._path_exists_strict(
                            candidate,
                            message="canonical audit attachment could not be inspected",
                        ):
                            continue
                        staged_path = candidate.with_name(
                            f".{candidate.name}.{token}.deleting"
                        )
                        os.replace(candidate, staged_path)
                        staged_artifacts.append((candidate, staged_path))
                    # Targeted deletion must never double as capacity eviction:
                    # keep every unselected record regardless of backup_count.
                    self._rewrite_all_segments_unlocked(chained, truncate=False)
                except Exception as exc:
                    for candidate, staged_path in reversed(staged_artifacts):
                        try:
                            os.replace(staged_path, candidate)
                        except OSError:
                            pass
                    if isinstance(exc, CanonicalAuditConfigurationError):
                        raise
                    raise CanonicalAuditConfigurationError(
                        f"canonical audit wipe could not remove deleted attachments: {exc}"
                    ) from exc
                # The rewritten chain no longer references the staged files:
                # sweep them (and any residue from an earlier failed wipe) and
                # never report success while a file is left behind.
                self._sweep_unreferenced_artifacts_unlocked(kept_artifacts)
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
