"""Package one instance's Agent settings and memory into a restorable ZIP.

`/hashibackup` answers a plain question: when this machine is replaced or an
instance is rebuilt, what has to come back for every Agent to be itself again?
Three things, and nothing else:

* **settings** - ``agent.md`` (persona, HCC entry, standing instructions) and the
  Agent's record from ``agents.json`` (engine, model, effort, tools, access
  scope, backend opt-ins);
* **memory** - ``bridge_memory.sqlite``, ``memory_index.sqlite`` and the
  Memory+ state/notepad/wiki files beside them;
* **personal working files** - the Agent's own ``habits/*.json``.

Everything else is deliberately out of scope and is *proved* out of scope by
:data:`AGENT_SCOPE` rather than by a blocklist: conversations, token ledgers,
tool ledgers, screenshots, scratch files, backend state, Workbench and Agent
Presence data, and every dependency tree (``.venv``, ``node_modules``, model
weights) live outside those paths and therefore cannot be picked up even if one
appears in a workspace later.  Credentials are not carried either: ``secrets.json``
is never read, and Agent record fields that hold a value rather than a name
(``token``, ``api_key``, ``password``, ...) are dropped.

Two durability rules hold the design together:

* a package is built from a *read* of each file into the archive, so a failure
  mid-build leaves no partial package behind (the temporary file is removed);
* a restore is all-or-nothing.  Every target file is snapshotted first, every
  new file is written to a temporary name and swapped in, and any error puts the
  instance back exactly as it was - including ``agents.json``.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, NamedTuple

from orchestrator import hashibackup_zip
from orchestrator.agent_config_json import write_agent_config_json
from orchestrator.config_json import (
    ConfigConflictError,
    ConfigDurabilityError,
    read_config_json,
)
from orchestrator.pathing import resolve_path_value

FORMAT = "hashi-instance-backup"
FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
BACKUP_DIR_NAME = "hashibackup"
AGENT_CONFIG_NAME = "agents.json"

#: The whole allowed surface of an Agent backup, relative to its workspace.
#: Anything not named here (or under ``HABITS_PREFIX``/``MEMORY_WIKI_PREFIX``)
#: is out of scope by construction.
AGENT_SETTINGS_FILE = "agent.md"
AGENT_FILES = (
    "agent.md",
    "bridge_memory.sqlite",
    "memory_index.sqlite",
    "memory/memory_plus_state.json",
    "memory/memory_plus_index.json",
    "memory/memory_plus_notepad.md",
)
HABITS_PREFIX = "habits"
MEMORY_WIKI_PREFIX = "memory/memory_plus_wiki"

#: Everything that makes up an Agent's *memory*, as opposed to this machine's
#: settings.  A restore makes the effective memory equal to the package's copy,
#: so an in-scope file the package does not carry is moved aside - never
#: deleted - instead of being left to mix with the restored memory.
MEMORY_FILES = ("bridge_memory.sqlite", "memory_index.sqlite")
MEMORY_FOLDERS = ("memory", HABITS_PREFIX)

#: Databases are read through SQLite itself.  ``read_bytes`` on a live WAL
#: database returns the last checkpoint and silently drops every row committed
#: after it, so a package that looked complete restored as an older memory.
SQLITE_SUFFIXES = (".sqlite", ".sqlite3", ".db")
SNAPSHOT_TIMEOUT_SECONDS = 15.0
WORKSPACES_DIR_NAME = "workspaces"

MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_FILES = 20000
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_HABIT_FILES = 2000
MAX_WIKI_FILES = 5000

#: ``manifest["skipped"]`` reasons that mean "this file is part of the source's
#: memory, but the package could not carry it".  Such a path is not evidence
#: that the package's memory lacks the file: the instance's own copy is the
#: only one left, so a restore leaves it exactly where the Agent reads it.
UNPACKED_FILE_REASONS = frozenset({"too_large", "package_full"})
UNPACKED_FOLDER_REASONS = {
    "too_many_habits": HABITS_PREFIX,
    "too_many_wiki_files": MEMORY_WIKI_PREFIX,
}

#: ``manifest["skipped"]`` reasons that say nothing at all about a workspace: the
#: packager could not read it, so the package carries no evidence either way.
#: Every path in that workspace is "unknown", never "stale".
UNPACKED_WHOLE_REASONS = frozenset({"workspace_missing"})


class UnpackagedScope(NamedTuple):
    """What one Agent's package says it could not carry."""

    exact: set[str]
    folders: set[str]
    whole: bool = False


#: Agent record fields that hold a credential *value*.  Names such as
#: ``telegram_token_key`` or ``api_key_secret`` are references into
#: ``secrets.json`` and stay, because a restore that forgets the reference
#: silently unhooks a channel.
SECRET_FIELDS = frozenset(
    {
        "token",
        "api_key",
        "apikey",
        "password",
        "passwd",
        "secret",
        "credential",
        "credentials",
        "authorization",
        "bearer",
    }
)

_SLUG_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class BackupError(Exception):
    """A package problem the command reports instead of raising at the user."""

    def __init__(self, code: str, message: str = "", *, detail: str | None = None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.detail = detail


@dataclass(frozen=True)
class BackupItem:
    """One file that will be written into the package."""

    relative: str
    source: Path | None
    agent: str
    kind: str
    size: int = 0
    payload: bytes | None = None


@dataclass
class Collection:
    items: list[BackupItem] = field(default_factory=list)
    agents: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    total_bytes: int = 0


# --------------------------------------------------------------------------- #
# Reading the instance
# --------------------------------------------------------------------------- #


def backup_dir(bridge_home: Path | str) -> Path:
    return Path(bridge_home) / "backups" / BACKUP_DIR_NAME


def agent_config_path(bridge_home: Path | str) -> Path:
    return Path(bridge_home) / AGENT_CONFIG_NAME


def product_version(code_root: Path | str | None) -> str:
    """The product version this checkout reports, never guessed from git."""

    if not code_root:
        return "unknown"
    try:
        payload = json.loads((Path(code_root) / "BUILD_INFO.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "unknown"
    version = payload.get("product_version") if isinstance(payload, dict) else None
    return str(version or "unknown")


def instance_id_of(config: Mapping[str, Any] | None) -> str:
    global_settings = (config or {}).get("global") if isinstance(config, Mapping) else None
    if isinstance(global_settings, Mapping):
        value = str(global_settings.get("instance_id") or "").strip()
        if value:
            return value
    return "HASHI"


def load_agent_config(path: Path | str) -> dict[str, Any]:
    """Read ``agents.json`` as written by HASHI (UTF-8, optionally with BOM)."""

    target = Path(path)
    if not target.is_file():
        raise BackupError(
            "hashibackup_no_instance",
            f"No Agent configuration at {target}",
            detail=str(target),
        )
    try:
        payload = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise BackupError(
            "hashibackup_no_instance",
            f"Agent configuration is unreadable: {exc}",
            detail=str(target),
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("agents"), list):
        raise BackupError(
            "hashibackup_no_instance",
            "Agent configuration has no agents list",
            detail=str(target),
        )
    return payload


def slug_for(name: str) -> str:
    cleaned = _SLUG_UNSAFE.sub("-", str(name or "").strip()).strip("-.")
    return cleaned or "agent"


def _unique_workspace_label(label: str, used: set[str]) -> str:
    """``label``, or ``label-2``/``label-3``… when the package already uses it."""

    candidate, counter = label, 1
    while candidate.casefold() in used:
        counter += 1
        candidate = f"{label}-{counter}"
    return candidate


def _safe_workspace_label(value: str, fallback: str) -> str:
    """A single folder name that may be created under ``workspaces/``."""

    text = str(value or "").strip()
    if (
        not text
        or text in (".", "..")
        or "/" in text
        or "\\" in text
        or ":" in text
        or text != text.rstrip(" .")
    ):
        return fallback
    return text


def resolve_agent_workspace(
    record: Mapping[str, Any], bridge_home: Path | str
) -> tuple[Path, str]:
    """Where one Agent actually lives, and the folder name a package carries.

    Resolved through the same resolver the loader uses, so ``@home/...``,
    ``workspaces/name``, an absolute path and a legitimate custom workspace all
    land on the directory HASHI itself would use.  The label is only a folder
    name: a restore writes into *this* instance's ``workspaces/``.
    """

    home = Path(bridge_home)
    name = str(record.get("name") or "").strip()
    fallback = _safe_workspace_label(name, "agent")
    workspaces = home / WORKSPACES_DIR_NAME
    try:
        resolved = resolve_path_value(
            record.get("workspace_dir"), config_dir=home, bridge_home=home
        )
    except (OSError, ValueError):
        resolved = None
    if resolved is None:
        return workspaces / fallback, fallback

    under = _relative_under(workspaces.resolve(), Path(resolved))
    if under and "/" not in under:
        label = _safe_workspace_label(under, fallback)
    else:
        label = _safe_workspace_label(Path(resolved).name, fallback)
    return Path(resolved), label


def sanitize_agent_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return the settings that may travel in a package.

    Credential *values* are dropped; credential *names* (references into
    ``secrets.json``) travel with the Agent so a restore does not quietly unhook
    a channel.
    """

    def clean(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                str(key): clean(item)
                for key, item in value.items()
                if str(key).strip().casefold() not in SECRET_FIELDS
            }
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        return value

    return clean(dict(record))


def allowed_relative_path(relative: str) -> str | None:
    """Canonical form of an in-scope workspace path, else ``None``."""

    text = str(relative or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or ":" in text:
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    joined = "/".join(parts)
    if joined in AGENT_FILES:
        return joined
    if joined.startswith(HABITS_PREFIX + "/") and joined.endswith(".json"):
        return joined
    if joined.startswith(MEMORY_WIKI_PREFIX + "/"):
        return joined
    return None


def _relative_under(root: Path, path: Path) -> str | None:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return None


def _memory_entries(workspace: Path) -> Iterable[str]:
    """Relative paths of the memory files on disk that a package can carry."""

    for name in MEMORY_FILES:
        if (workspace / name).is_file():
            yield name
    for folder in MEMORY_FOLDERS:
        base = workspace / folder
        if not base.is_dir():
            continue
        for path in sorted(p for p in base.rglob("*") if p.is_file()):
            relative = _relative_under(workspace, path)
            if relative and allowed_relative_path(relative):
                yield relative


def unpackaged_scope(
    manifest: Mapping[str, Any],
) -> dict[str, UnpackagedScope]:
    """What each Agent's package says it could not carry, exact and by folder."""

    scope: dict[str, UnpackagedScope] = {}
    for row in manifest.get("skipped") or []:
        if not isinstance(row, Mapping):
            continue
        agent = str(row.get("agent") or "").strip().casefold()
        if not agent:
            continue
        reason = str(row.get("reason") or "")
        current = scope.get(agent) or UnpackagedScope(set(), set())
        if reason in UNPACKED_WHOLE_REASONS:
            scope[agent] = current._replace(whole=True)
            continue
        folder = UNPACKED_FOLDER_REASONS.get(reason)
        if folder is not None:
            current.folders.add(folder)
            scope[agent] = current
            continue
        if reason not in UNPACKED_FILE_REASONS and not reason.startswith("unreadable:"):
            continue
        canonical = allowed_relative_path(str(row.get("path") or ""))
        if canonical:
            current.exact.add(canonical)
        scope[agent] = current
    return scope


def _is_unpackaged(relative: str, scope: UnpackagedScope | None) -> bool:
    """Was this path one the package explicitly could not carry?"""

    if not scope:
        return False
    if scope.whole:
        return True
    if relative in scope.exact:
        return True
    return any(relative == folder or relative.startswith(folder + "/") for folder in scope.folders)


def _displace(target: Path, kept: Path) -> bool:
    """Move one file out of a workspace, keeping it; ``False`` when it was gone."""

    kept.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(25):
        try:
            os.replace(target, kept)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            if attempt == 24:
                raise
            time.sleep(0.04)
    return False


def _add_file(
    collection: Collection,
    *,
    workspace: Path,
    agent: str,
    relative: str,
    kind: str,
) -> None:
    canonical = allowed_relative_path(relative)
    if canonical is None:
        collection.skipped.append({"agent": agent, "path": relative, "reason": "out_of_scope"})
        return
    source = workspace / canonical
    if not source.is_file():
        return
    try:
        size = source.stat().st_size
    except OSError as exc:
        collection.skipped.append({"agent": agent, "path": canonical, "reason": f"unreadable:{exc.__class__.__name__}"})
        return
    if size > MAX_FILE_BYTES:
        collection.skipped.append({"agent": agent, "path": canonical, "reason": "too_large"})
        return
    if len(collection.items) >= MAX_FILES or collection.total_bytes + size > MAX_TOTAL_BYTES:
        collection.skipped.append({"agent": agent, "path": canonical, "reason": "package_full"})
        return
    collection.items.append(
        BackupItem(relative=canonical, source=source, agent=agent, kind=kind, size=size)
    )
    collection.total_bytes += size


def collect(bridge_home: Path | str) -> Collection:
    """Select every in-scope file of every Agent, and nothing else."""

    home = Path(bridge_home)
    config = load_agent_config(agent_config_path(home))
    collection = Collection()
    seen_slugs: set[str] = set()
    #: One landing folder per distinct source directory: two Agents that share a
    #: workspace keep sharing it, but two *different* custom directories that end
    #: in the same folder name must stay apart (see ``_plan_landing``).
    labels_by_dir: dict[str, str] = {}
    used_labels: set[str] = set()

    for record in config.get("agents") or []:
        if not isinstance(record, Mapping):
            continue
        name = str(record.get("name") or "").strip()
        if not name:
            continue
        slug = slug_for(name)
        base_slug, counter = slug, 1
        while slug in seen_slugs:
            counter += 1
            slug = f"{base_slug}-{counter}"
        seen_slugs.add(slug)

        workspace, workspace_label = resolve_agent_workspace(record, home)
        workspace_key = os.path.normcase(str(workspace))
        shared_label = labels_by_dir.get(workspace_key)
        if shared_label is None:
            workspace_label = _unique_workspace_label(workspace_label, used_labels)
            labels_by_dir[workspace_key] = workspace_label
            used_labels.add(workspace_label.casefold())
        else:
            workspace_label = shared_label
        files_before = len(collection.items)
        if workspace.is_dir():
            for relative in AGENT_FILES:
                kind = "settings" if relative == AGENT_SETTINGS_FILE else "memory"
                _add_file(collection, workspace=workspace, agent=name, relative=relative, kind=kind)
            habits = workspace / HABITS_PREFIX
            if habits.is_dir():
                for index, path in enumerate(sorted(habits.glob("*.json"))):
                    if index >= MAX_HABIT_FILES:
                        collection.skipped.append({"agent": name, "path": HABITS_PREFIX, "reason": "too_many_habits"})
                        break
                    relative = _relative_under(workspace, path)
                    if relative:
                        _add_file(collection, workspace=workspace, agent=name, relative=relative, kind="habits")
            wiki = workspace / MEMORY_WIKI_PREFIX
            if wiki.is_dir():
                for index, path in enumerate(sorted(p for p in wiki.rglob("*") if p.is_file())):
                    if index >= MAX_WIKI_FILES:
                        collection.skipped.append({"agent": name, "path": MEMORY_WIKI_PREFIX, "reason": "too_many_wiki_files"})
                        break
                    relative = _relative_under(workspace, path)
                    if relative:
                        _add_file(collection, workspace=workspace, agent=name, relative=relative, kind="memory")
        else:
            collection.skipped.append({"agent": name, "path": workspace_label, "reason": "workspace_missing"})

        collection.agents.append(
            {
                "name": name,
                "slug": slug,
                "workspace": workspace_label,
                "config": {
                    key: value
                    for key, value in sanitize_agent_record(record).items()
                    # The source path is machine-specific; a restore decides
                    # where the copy lives on this instance.
                    if key != "workspace_dir"
                },
                "files": [
                    item.relative
                    for item in collection.items[files_before:]
                ],
            }
        )
    return collection


# --------------------------------------------------------------------------- #
# Building a package
# --------------------------------------------------------------------------- #


def package_file_name(instance_id: str, *, now: float | None = None) -> str:
    stamp = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    safe_instance = slug_for(instance_id or "HASHI")
    return f"hashi-backup-{safe_instance}-{stamp.strftime('%Y%m%d-%H%M%S')}.zip"


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def build_manifest(
    collection: Collection,
    *,
    instance_id: str,
    hashi_version: str,
    created_at: str,
    members: Mapping[str, tuple[int, str]],
) -> dict[str, Any]:
    agents: list[dict[str, Any]] = []
    for agent in collection.agents:
        files = []
        for relative in agent["files"]:
            arcname = _arcname(agent["slug"], relative)
            size, digest = members.get(arcname, (0, ""))
            files.append({"path": relative, "archive": arcname, "bytes": size, "sha256": digest})
        agents.append({**agent, "files": files})
    return {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "created_at": created_at,
        "created_with": {"hashi_version": hashi_version},
        "instance_id": instance_id,
        "agents": agents,
        "counts": {
            "agents": len(agents),
            "files": len(collection.items),
            "bytes": collection.total_bytes,
        },
        "excluded": [
            "software, runtime code and binaries",
            "conversations, transcripts and audit ledgers",
            "backend state, scratch files and screenshots",
            "Workbench and Agent Presence data",
            "dependencies (.venv, node_modules, model weights)",
            "credentials (secrets.json is never read)",
        ],
        "skipped": collection.skipped,
    }


def _arcname(slug: str, relative: str) -> str:
    return f"agents/{slug}/{relative}"


def _snapshot_sqlite(source: Path, scratch: Path, ordinal: int) -> bytes:
    """A consistent copy of a live SQLite database, WAL content included.

    The backup API copies the database as a reader sees it, so committed rows
    still sitting in ``-wal`` travel with the package; ``journal_mode=DELETE``
    turns the copy back into one self-contained file.
    """

    target = scratch / f"snapshot-{ordinal}.sqlite"
    try:
        live = sqlite3.connect(str(source), timeout=SNAPSHOT_TIMEOUT_SECONDS)
        try:
            copy = sqlite3.connect(str(target))
            try:
                live.backup(copy)
                copy.execute("PRAGMA journal_mode=DELETE")
            finally:
                copy.close()
        finally:
            live.close()
        return target.read_bytes()
    except sqlite3.Error as exc:
        raise BackupError(
            "hashibackup_unreadable",
            f"Cannot snapshot {source.name}: {exc}",
            detail=str(source),
        ) from exc
    finally:
        try:
            target.unlink()
        except OSError:
            pass


def _read_payload(item: BackupItem, scratch: Path, ordinal: int) -> bytes:
    """The bytes one package member carries, taken consistently."""

    if item.source is None:
        return item.payload or b""
    if item.source.suffix.lower() in SQLITE_SUFFIXES:
        data = _snapshot_sqlite(item.source, scratch, ordinal)
    else:
        try:
            data = item.source.read_bytes()
        except OSError as exc:
            raise BackupError(
                "hashibackup_unreadable",
                f"Cannot read {item.relative}: {exc.__class__.__name__}",
                detail=str(item.source),
            ) from exc
    if len(data) > MAX_FILE_BYTES:
        raise BackupError(
            "hashibackup_unreadable",
            f"{item.relative} is implausibly large to package",
            detail=str(item.source),
        )
    return data


def build_package(
    bridge_home: Path | str,
    *,
    password: str | None = None,
    now: float | None = None,
    code_root: Path | str | None = None,
    destination: Path | str | None = None,
) -> dict[str, Any]:
    """Write one package and return the receipt the command renders."""

    home = Path(bridge_home)
    if password is not None and not str(password):
        raise BackupError("hashibackup_empty_password", "The password is empty")
    collection = collect(home)
    if not collection.agents:
        raise BackupError("hashibackup_empty", "This instance has no Agents to package")

    created_at = datetime.fromtimestamp(
        time.time() if now is None else now, timezone.utc
    ).isoformat()
    instance_id = instance_id_of(load_agent_config(agent_config_path(home)))
    version = product_version(code_root)

    payloads: list[tuple[str, bytes]] = []
    members: dict[str, tuple[int, str]] = {}
    with tempfile.TemporaryDirectory(prefix="hashibackup-snapshot-") as scratch_name:
        scratch = Path(scratch_name)
        for ordinal, item in enumerate(collection.items):
            data = _read_payload(item, scratch, ordinal)
            arcname = _arcname(slug_for_name(collection, item.agent), item.relative)
            members[arcname] = (len(data), _sha256(data))
            payloads.append((arcname, data))

    manifest = build_manifest(
        collection,
        instance_id=instance_id,
        hashi_version=version,
        created_at=created_at,
        members=members,
    )
    manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
    entries = [(MANIFEST_NAME, manifest_bytes), *payloads]

    target = Path(destination) if destination else backup_dir(home) / package_file_name(instance_id, now=now)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + f".tmp-{os.getpid()}")
    try:
        hashibackup_zip.write_zip(temporary, entries, password=password, stamp=now)
        os.replace(temporary, target)
    except (OSError, ValueError) as exc:
        temporary.unlink(missing_ok=True)
        raise BackupError(
            "hashibackup_write_failed",
            f"Cannot write the package: {exc.__class__.__name__}: {exc}",
            detail=str(target),
        ) from exc

    return {
        "path": str(target),
        "name": target.name,
        "bytes": target.stat().st_size,
        "encrypted": password is not None,
        "instance_id": instance_id,
        "hashi_version": version,
        "created_at": created_at,
        "counts": manifest["counts"],
        "agents": [agent["name"] for agent in manifest["agents"]],
        "skipped": collection.skipped,
    }


def slug_for_name(collection: Collection, agent_name: str) -> str:
    for agent in collection.agents:
        if agent["name"] == agent_name:
            return agent["slug"]
    return slug_for(agent_name)


# --------------------------------------------------------------------------- #
# Reading a package
# --------------------------------------------------------------------------- #


def list_packages(bridge_home: Path | str, *, limit: int = 20) -> list[dict[str, Any]]:
    directory = backup_dir(bridge_home)
    if not directory.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.zip"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            stat = path.stat()
        except OSError:
            continue
        row: dict[str, Any] = {
            "name": path.name,
            "path": str(path),
            "bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            "encrypted": None,
            "instance_id": None,
            "agents": None,
        }
        try:
            with zipfile.ZipFile(path) as archive:
                info = archive.getinfo(MANIFEST_NAME)
                row["encrypted"] = bool(info.flag_bits & 0x1)
                if not row["encrypted"] and info.file_size <= MAX_MANIFEST_BYTES:
                    manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
                    row["instance_id"] = manifest.get("instance_id")
                    row["agents"] = len(manifest.get("agents") or [])
                    row["created_at"] = manifest.get("created_at")
        except (KeyError, OSError, ValueError, zipfile.BadZipFile):
            row["broken"] = True
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


def read_manifest(package: Path | str, password: str | None = None) -> tuple[zipfile.ZipFile, dict[str, Any]]:
    """Open a package and return its manifest, or explain precisely why not."""

    path = Path(package)
    if not path.is_file():
        raise BackupError("hashibackup_missing", f"No package at {path}", detail=str(path))
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise BackupError(
            "hashibackup_format", f"Not a readable ZIP package: {exc}", detail=str(path)
        ) from exc

    try:
        info = archive.getinfo(MANIFEST_NAME)
    except KeyError:
        archive.close()
        raise BackupError(
            "hashibackup_format",
            "This ZIP has no HASHI backup manifest",
            detail=str(path),
        ) from None

    secret = (password.encode("utf-8") if password else None)
    encrypted = bool(info.flag_bits & 0x1)
    if encrypted and not secret:
        archive.close()
        raise BackupError(
            "hashibackup_encrypted",
            "This package is password protected",
            detail=str(path),
        )
    if info.file_size > MAX_MANIFEST_BYTES:
        archive.close()
        raise BackupError("hashibackup_format", "The manifest is implausibly large", detail=str(path))
    try:
        raw = archive.read(MANIFEST_NAME, pwd=secret) if encrypted else archive.read(MANIFEST_NAME)
    except RuntimeError as exc:
        archive.close()
        # zipfile reports both "password required" and "bad password" this way.
        raise BackupError(
            "hashibackup_password", f"Cannot open the package: {exc}", detail=str(path)
        ) from exc
    except (OSError, zipfile.BadZipFile) as exc:
        archive.close()
        raise BackupError("hashibackup_format", f"The manifest is damaged: {exc}", detail=str(path)) from exc

    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        archive.close()
        raise BackupError("hashibackup_format", f"The manifest is not JSON: {exc}", detail=str(path)) from exc

    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        archive.close()
        raise BackupError(
            "hashibackup_format",
            "This ZIP is a HASHI backup of an unknown kind",
            detail=str(path),
        )
    version = manifest.get("format_version")
    if not isinstance(version, int) or version < 1:
        archive.close()
        raise BackupError("hashibackup_format", "The manifest has no usable version", detail=str(path))
    if version > FORMAT_VERSION:
        archive.close()
        raise BackupError(
            "hashibackup_version_newer",
            f"This package was written by a newer HASHI (format {version}); "
            f"this build understands format {FORMAT_VERSION}",
            detail=str(path),
        )
    if not isinstance(manifest.get("agents"), list):
        archive.close()
        raise BackupError("hashibackup_format", "The manifest lists no Agents", detail=str(path))
    return archive, manifest


# --------------------------------------------------------------------------- #
# Restoring
# --------------------------------------------------------------------------- #


def _safe_target(workspace: Path, relative: str) -> Path:
    canonical = allowed_relative_path(relative)
    if canonical is None:
        raise BackupError(
            "hashibackup_package_invalid",
            f"The package asks to write an out-of-scope file: {relative}",
        )
    target = (workspace / canonical).resolve()
    root = workspace.resolve()
    if root not in target.parents and target != root:
        raise BackupError(
            "hashibackup_package_invalid",
            f"The package asks to write outside the Agent workspace: {relative}",
        )
    return target


def _write_atomic(target: Path, payload: bytes, staging: Path, index: int) -> None:
    """Write beside the target, keeping a copy of whatever is there right now.

    The copy is taken here, immediately before the swap, rather than when the
    restore planned its work: a file that appeared in the meantime (another
    Agent handed this folder) must still be recoverable if the restore stops.
    """

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = staging / f"new-{index}"
    temporary.write_bytes(payload)
    if target.exists():
        shutil.copy2(target, staging / f"old-{index}")
    os.replace(temporary, target)


def _package_workspace_label(entry: Mapping[str, Any], home: Path) -> str:
    """The workspace folder one package Agent asks to land in, validated."""

    record = entry.get("config") if isinstance(entry.get("config"), Mapping) else {}
    name = str(entry.get("name") or "").strip()
    label = str(entry.get("workspace") or "").strip()
    if not label:
        label = resolve_agent_workspace(record, home)[1] or slug_for(name)
    if (
        not label
        or "/" in label
        or "\\" in label
        or ":" in label
        or label in (".", "..")
    ):
        raise BackupError(
            "hashibackup_package_invalid",
            f"Agent {name!r} names an unusable workspace",
        )
    return label


def _plan_landing(
    entries: Iterable[Mapping[str, Any]],
    existing_config: Mapping[str, Any] | None,
    home: Path,
    *,
    settings_only: frozenset[str],
) -> dict[str, tuple[str, str | None]]:
    """Where each package Agent lands here, decided before anything is written.

    The package carries one label per distinct source directory, so two Agents
    that shared a workspace on the source still share one landing directory.  A
    label another Agent of *this* instance already occupies is moved aside
    instead of taken over: a restore must never merge two Agents' memory or hand
    one Agent another's settings.
    """

    entries = [entry for entry in entries if isinstance(entry, Mapping)]
    incoming = {
        str(entry.get("name") or "").strip().casefold() for entry in entries
    } - settings_only
    occupied: dict[str, str] = {}
    records = existing_config.get("agents") if isinstance(existing_config, Mapping) else None
    for record in records or []:
        if not isinstance(record, Mapping):
            continue
        name = str(record.get("name") or "").strip()
        if not name or name.casefold() in incoming:
            # Only Agents receiving a workspace can release their current claim.
            continue
        occupied.setdefault(resolve_agent_workspace(record, home)[1].casefold(), name)

    plan: dict[str, tuple[str, str | None]] = {}
    used = set(occupied)
    for entry in entries:
        label = _package_workspace_label(entry, home)
        key = label.casefold()
        if key in plan:
            continue
        candidate, counter, owner = label, 1, None
        while candidate.casefold() in used:
            owner = owner or occupied.get(candidate.casefold())
            counter += 1
            candidate = f"{label}-{counter}"
        used.add(candidate.casefold())
        plan[key] = (candidate, owner)
    return plan


def _landing_drift(
    entries: Iterable[Mapping[str, Any]],
    landing: Mapping[str, tuple[str, str | None]],
    existing: Mapping[str, Any] | None,
    home: Path,
    *,
    settings_only: frozenset[str],
) -> tuple[str, str] | None:
    """The planned folder the instance no longer hands over, and its successor.

    ``agents.json`` is the only thing that says which Agent owns a folder, and a
    save that lands while the restore runs can hand a planned folder to somebody
    else.  Re-planning against the document just read is what turns that into a
    refusal instead of one Agent silently landing on another.
    """

    fresh = _plan_landing(entries, existing, home, settings_only=settings_only)
    for key, (label, _owner) in landing.items():
        current = fresh.get(key, (label, None))[0]
        if current.casefold() != label.casefold():
            return label, current
    return None


def _folder_owner(existing: Mapping[str, Any] | None, folder: str, home: Path) -> str:
    """The Agent this instance gives ``folder`` to, if any."""

    records = existing.get("agents") if isinstance(existing, Mapping) else None
    for record in records or []:
        if not isinstance(record, Mapping):
            continue
        if resolve_agent_workspace(record, home)[1].casefold() == folder.casefold():
            return str(record.get("name") or "").strip()
    return ""


def restore_package(
    bridge_home: Path | str,
    package: Path | str,
    *,
    password: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Restore one package, or change nothing at all."""

    home = Path(bridge_home)
    archive, manifest = read_manifest(package, password)
    secret = password.encode("utf-8") if password else None

    notes: list[str] = []
    created_with = manifest.get("created_with") or {}
    saved_version = str(created_with.get("hashi_version") or "unknown")
    current_version = product_version(Path(__file__).resolve().parents[1])
    if saved_version not in ("unknown", current_version):
        notes.append(
            f"Package was written by HASHI {saved_version}; this build is {current_version}. "
            "Compatibility mode: settings and memory are restored as they are."
        )
    packaged_instance = str(manifest.get("instance_id") or "").strip()
    if packaged_instance:
        notes.append(
            f"Package belongs to instance {packaged_instance}; this instance keeps its own "
            "identity, ports and credentials."
        )

    config_path = agent_config_path(home)
    existing_config: dict[str, Any] | None = None
    if config_path.is_file():
        try:
            existing_config = json.loads(config_path.read_bytes().decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError) as exc:
            archive.close()
            raise BackupError(
                "hashibackup_no_instance", f"agents.json is unreadable: {exc}", detail=str(config_path)
            ) from exc
        if not isinstance(existing_config, dict):
            archive.close()
            raise BackupError(
                "hashibackup_no_instance",
                "agents.json has no agents list",
                detail=str(config_path),
            )

    entries = [entry for entry in manifest["agents"] if isinstance(entry, Mapping)]
    unpackaged = unpackaged_scope(manifest)
    missing_workspaces = frozenset(name for name, scope in unpackaged.items() if scope.whole)
    settings_only = missing_workspaces.intersection(
        str(entry.get("name") or "").strip().casefold()
        for entry in entries
        if not entry.get("files")
    )
    # Agents with settings only keep their current workspace claim.
    landing = _plan_landing(entries, existing_config, home, settings_only=settings_only)

    staging_root = backup_dir(home)
    staging_root.mkdir(parents=True, exist_ok=True)
    # Staging lives beside the packages so every swap is a same-volume rename.
    staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(staging_root)))
    created: list[Path] = []
    replaced: list[tuple[Path, Path]] = []
    written: dict[Path, str] = {}
    set_aside: list[tuple[Path, Path]] = []
    stale_root: Path | None = None
    pending: list[tuple[str, dict[str, Any]]] = []
    report_agents: list[dict[str, Any]] = []
    keep_staging = False

    try:
        index = 0
        for entry in entries:
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            record = entry.get("config") if isinstance(entry.get("config"), Mapping) else {}
            requested = _package_workspace_label(entry, home)
            workspace_name, displaced = landing[requested.casefold()]
            keep_workspace = name.casefold() in settings_only
            if displaced and not keep_workspace:
                notes.append(
                    f"Agent {name} lands in workspaces/{workspace_name}: "
                    f"workspaces/{requested} belongs to {displaced} on this instance."
                )
            workspace = home / "workspaces" / workspace_name
            restored: list[str] = []
            for file_entry in entry.get("files") or []:
                if not isinstance(file_entry, Mapping):
                    continue
                relative = str(file_entry.get("path") or "")
                arcname = str(file_entry.get("archive") or _arcname(slug_for(name), relative))
                target = _safe_target(workspace, relative)
                info = archive.getinfo(arcname)
                if info.file_size > MAX_FILE_BYTES:
                    raise BackupError(
                        "hashibackup_package_invalid",
                        f"{arcname} is implausibly large",
                    )
                try:
                    payload = (
                        archive.read(arcname, pwd=secret)
                        if info.flag_bits & 0x1
                        else archive.read(arcname)
                    )
                except RuntimeError as exc:
                    raise BackupError(
                        "hashibackup_password", f"Cannot decrypt {arcname}: {exc}"
                    ) from exc
                digest = _sha256(payload)
                expected = str(file_entry.get("sha256") or "")
                if expected and digest != expected:
                    raise BackupError(
                        "hashibackup_package_invalid",
                        f"{arcname} does not match its manifest checksum",
                    )

                index += 1
                _write_atomic(target, payload, staging, index)
                written[target] = digest
                backup_copy = staging / f"old-{index}"
                if backup_copy.exists():
                    replaced.append((target, backup_copy))
                else:
                    created.append(target)
                restored.append(relative)

            packaged_files = {
                canonical
                for canonical in (
                    allowed_relative_path(str(item.get("path") or ""))
                    for item in entry.get("files") or []
                    if isinstance(item, Mapping)
                )
                if canonical
            }
            left = [] if keep_workspace else [
                relative
                for relative in _memory_entries(workspace)
                if relative not in packaged_files
            ]
            # "The package does not carry this file" and "the package could not
            # carry it" are different facts: only the first is stale memory.
            agent_scope = unpackaged.get(name.casefold())
            uncarried = [
                relative
                for relative in left
                if _is_unpackaged(relative, agent_scope)
            ]
            stale = [relative for relative in left if relative not in uncarried]
            if keep_workspace:
                notes.append(
                    f"{name}: the package could not read this Agent's workspace "
                    "when it was made. Any existing workspace and memory were kept."
                )
            elif uncarried:
                listed = ", ".join(uncarried[:3])
                if len(uncarried) > 3:
                    listed += ", ..."
                notes.append(
                    f"{name}: the package could not carry {len(uncarried)} memory "
                    f"file(s) ({listed}); this instance's copy at those paths was "
                    f"left in place."
                )
            if stale:
                if stale_root is None:
                    stale_root = Path(
                        tempfile.mkdtemp(prefix="replaced-", dir=str(staging_root))
                    )
                for relative in stale:
                    _displace(workspace / relative, stale_root / workspace_name / relative)
                    set_aside.append(
                        (workspace / relative, stale_root / workspace_name / relative)
                    )
                notes.append(
                    f"{name}: {len(stale)} memory file(s) the package does not carry "
                    f"were moved out of workspaces/{workspace_name} and kept in "
                    f"{stale_root}; the restored memory is the package's copy."
                )

            if record:
                packaged = dict(record)
                # Use the portable landing path for a new record or a restored
                # workspace. A settings-only update keeps the live path at publish.
                packaged["workspace_dir"] = f"{WORKSPACES_DIR_NAME}/{workspace_name}"
                pending.append((name, packaged))
            report_agents.append(
                {
                    "name": name,
                    "workspace": workspace_name,
                    "files": len(restored),
                    "config": "unchanged",
                }
            )

        if pending:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            added, repointed = _publish_restored_records(
                config_path,
                pending,
                entries=entries,
                landing=landing,
                home=home,
                settings_only=settings_only,
            )
            for row in report_agents:
                row["config"] = "added" if row["name"] in added else "updated"
                if row["config"] == "updated" and row["name"].casefold() in settings_only:
                    row["workspace"] = None
            for agent_name in added:
                notes.append(f"Agent {agent_name} was added to {AGENT_CONFIG_NAME}.")
            for agent_name in repointed:
                notes.append(
                    f"Agent {agent_name} now uses its restored workspace on this instance."
                )
    except _PublishedNotDurable as exc:
        # Settings and files are in place; what failed is the directory flush.
        # Keep the copies of what was replaced so going back stays possible.
        keep_staging = True
        raise BackupError(
            "hashibackup_restore_durability",
            f"{AGENT_CONFIG_NAME} was published with the restored settings, but the "
            f"directory could not be flushed: {exc.cause}. The restored files were "
            f"kept to match it; the copies of what was replaced are in {staging}.",
            detail=str(staging),
        ) from exc
    except (BackupError, OSError, KeyError, zipfile.BadZipFile) as exc:
        unrecovered = _rollback(replaced, created, written, set_aside)
        if unrecovered:
            # The instance is *not* back to its previous state.  Keep the copies
            # of what was replaced and say which files are still restored.
            keep_staging = True
            displaced_paths = {str(original) for original, _copy in set_aside}
            kept_root = (
                stale_root
                if any(item in displaced_paths for item in unrecovered)
                else None
            )
            raise _partial_restore_error(unrecovered, staging, kept_root) from exc
        if stale_root is not None:
            # Everything was put back; the kept copies are copies of files that
            # are in place again, so the folder has nothing left to hold.
            shutil.rmtree(stale_root, ignore_errors=True)
        if isinstance(exc, BackupError):
            raise
        if isinstance(exc, PermissionError):
            # Windows refuses to replace a file another process holds open, and
            # an Agent's live memory database is exactly that.  Say which file
            # rather than reporting an anonymous failure.
            raise BackupError(
                "hashibackup_restore_locked",
                f"A file is in use and could not be replaced: {exc.filename or ''}".strip(),
                detail=str(package),
            ) from exc
        raise BackupError(
            "hashibackup_restore_failed",
            f"Restore failed and was rolled back: {exc.__class__.__name__}: {exc}",
            detail=str(package),
        ) from exc
    finally:
        archive.close()
        if not keep_staging:
            shutil.rmtree(staging, ignore_errors=True)

    return {
        "package": Path(package).name,
        "instance_id": manifest.get("instance_id"),
        "created_at": manifest.get("created_at"),
        "restored_at": datetime.fromtimestamp(
            time.time() if now is None else now, timezone.utc
        ).isoformat(),
        "agents": report_agents,
        "files": sum(agent["files"] for agent in report_agents),
        "notes": notes,
    }


def _find_agent_index(records: list[Any], name: str) -> int | None:
    wanted = name.strip().casefold()
    for index, record in enumerate(records):
        if isinstance(record, Mapping) and str(record.get("name") or "").strip().casefold() == wanted:
            return index
    return None


class _PublishedNotDurable(Exception):
    """``agents.json`` carries the merged restore, but its directory was not flushed."""

    def __init__(self, cause: OSError):
        super().__init__(str(cause))
        self.cause = cause


def _merge_record(
    target: Mapping[str, Any], packaged: Mapping[str, Any]
) -> dict[str, Any]:
    """Package settings win, but a field only this machine had is kept — at depth.

    A restored Agent must not lose a nested setting just because the package
    carries the same object with fewer keys.
    """

    merged = dict(target)
    for key, value in packaged.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = _merge_record(current, value)
        else:
            merged[key] = value
    return merged


def _publish_restored_records(
    config_path: Path,
    pending: list[tuple[str, dict[str, Any]]],
    *,
    entries: Iterable[Mapping[str, Any]] = (),
    landing: Mapping[str, tuple[str, str | None]] | None = None,
    home: Path | None = None,
    settings_only: frozenset[str] = frozenset(),
    attempts: int = 5,
) -> tuple[list[str], list[str]]:
    """Merge restored records into ``agents.json`` through the PAO publisher.

    The document is re-read under the publisher's revision guard on every
    attempt, so a save that lands while the restore runs keeps its own writes
    instead of being overwritten by a snapshot taken minutes earlier.  Fields
    only this machine had are kept; package settings win for the rest.
    """

    for attempt in range(1, attempts + 1):
        if config_path.is_file():
            document = read_config_json(config_path)
            payload = dict(document)
            expected = document.revision
        else:
            payload = {"global": {}, "agents": []}
            expected = None
        if landing and home is not None:
            drift = _landing_drift(
                entries, landing, payload, home, settings_only=settings_only
            )
            if drift is not None:
                planned, current = drift
                owner = _folder_owner(payload, planned, home)
                who = f"; it belongs to {owner} here" if owner else ""
                raise BackupError(
                    "hashibackup_restore_conflict",
                    f"workspaces/{planned} changed hands while the restore was "
                    f"running{who}, and this instance now assigns workspaces/{current}. "
                    "The restore stopped and put back what it had written instead of "
                    "writing into another Agent's folder.",
                    detail=str(config_path),
                )
        records = payload.get("agents")
        records = records if isinstance(records, list) else []
        added: list[str] = []
        repointed: list[str] = []
        merged_records = list(records)
        for name, packaged in pending:
            existing = _find_agent_index(merged_records, name)
            if existing is None:
                merged_records.append(dict(packaged))
                added.append(name)
                continue
            target = merged_records[existing]
            if name.casefold() in settings_only:
                packaged = dict(packaged)
                packaged.pop("workspace_dir")
            elif str(target.get("workspace_dir") or "").strip() != packaged["workspace_dir"]:
                repointed.append(name)
            merged_records[existing] = _merge_record(target, packaged)
        payload["agents"] = merged_records
        try:
            write_agent_config_json(config_path, payload, expected_revision=expected)
        except ConfigConflictError:
            if attempt == attempts:
                raise BackupError(
                    "hashibackup_restore_conflict",
                    f"{AGENT_CONFIG_NAME} kept changing while the restore ran; "
                    "the instance was left as it was.",
                    detail=str(config_path),
                )
            time.sleep(0.05 * attempt)
            continue
        except ConfigDurabilityError as exc:
            # The merged document is already on disk (``committed = True``).
            # Rewriting the snapshot taken when the restore began would delete
            # every save that landed since, so leave the published file alone and
            # report the durability failure instead.
            raise _PublishedNotDurable(exc) from exc
        return added, repointed
    raise BackupError(  # pragma: no cover - the loop always returns or raises
        "hashibackup_restore_conflict",
        f"{AGENT_CONFIG_NAME} kept changing while the restore ran.",
        detail=str(config_path),
    )


def _replace_with_retry(
    origin: Path, target: Path, *, attempts: int = 25, delay: float = 0.04
) -> bool:
    """Swap a kept copy back in, tolerating a handle that is closing right now."""

    for attempt in range(attempts):
        try:
            os.replace(origin, target)
            return True
        except OSError:
            if attempt == attempts - 1:
                return False
            time.sleep(delay)
    return False


def _move_without_overwrite(origin: Path, target: Path) -> bool:
    """Put a kept copy back without ever replacing whatever is at ``target``.

    Asking ``target.exists()`` and then calling ``os.replace`` leaves a window:
    a file written in between is silently overwritten.  Linking fails atomically
    when the target exists, so the decision and the move are a single operation.
    """

    target.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(25):
        try:
            os.link(origin, target)
        except FileExistsError:
            return False
        except OSError as exc:
            if getattr(exc, "errno", None) in (errno.EXDEV, errno.EPERM, errno.ENOTSUP):
                break  # not linkable here; fall back to an exclusive create
            if attempt == 24:
                return False
            time.sleep(0.04)
            continue
        _unlink_quietly(origin)
        return True
    try:
        handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except OSError:
        return False
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(origin.read_bytes())
    except OSError:
        return False
    _unlink_quietly(origin)
    return True


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _partial_restore_error(
    unrecovered: list[str], staging: Path, kept: Path | None = None
) -> BackupError:
    listed = ", ".join(Path(item).name for item in unrecovered[:6])
    text = (
        f"Restore failed and {len(unrecovered)} file(s) could not be put back: {listed}. "
        f"The copies of what was replaced are kept in {staging}."
    )
    if kept is not None:
        text += f" The memory taken out of the workspace is kept in {kept}."
    return BackupError("hashibackup_restore_partial", text, detail=str(staging))


def _rollback(
    replaced: Iterable[tuple[Path, Path]],
    created: Iterable[Path],
    written: Mapping[Path, str] | None = None,
    displaced: Iterable[tuple[Path, Path]] = (),
) -> list[str]:
    """Put every already-replaced file back; return the ones that would not go.

    A file whose bytes are no longer the ones this restore wrote belongs to
    somebody else now: it is left alone and named, never overwritten.
    """

    ours = written or {}
    unrecovered: list[str] = []
    for target, backup_copy in reversed(list(replaced)):
        if not _still_ours(target, ours):
            unrecovered.append(str(target))
            continue
        if not _replace_with_retry(backup_copy, target):
            unrecovered.append(str(target))
    for path in created:
        try:
            path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            unrecovered.append(str(path))
            continue
        if not _still_ours(path, ours):
            unrecovered.append(str(path))
            continue
        try:
            path.unlink()
        except OSError:
            unrecovered.append(str(path))
    for original, kept in displaced:
        if not kept.exists():
            continue
        if _same_bytes(original, kept):
            # Already in place again, or somebody wrote the very same bytes.
            _unlink_quietly(kept)
            continue
        if not _move_without_overwrite(kept, original):
            # An Agent wrote there while the restore was running, or the path
            # could not be recreated: its file stays where it is, the older copy
            # stays kept, and the path is named as not put back.
            unrecovered.append(str(original))
    return unrecovered


def _same_bytes(left: Path, right: Path) -> bool:
    try:
        return left.read_bytes() == right.read_bytes()
    except OSError:
        return False


def _still_ours(target: Path, written: Mapping[Path, str]) -> bool:
    try:
        payload = target.read_bytes()
    except OSError:
        return False
    return written.get(target) == _sha256(payload)


def human_size(value: Any) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return ""
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""
