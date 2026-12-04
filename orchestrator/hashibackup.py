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

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from orchestrator import hashibackup_zip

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

MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_FILES = 20000
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_HABIT_FILES = 2000
MAX_WIKI_FILES = 5000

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


def _workspace_name(record: Mapping[str, Any]) -> str:
    """The folder under ``workspaces/`` for one Agent, never a path."""

    raw = str(record.get("workspace_dir") or "").strip()
    if raw:
        candidate = Path(raw)
        if not candidate.is_absolute() and ".." not in candidate.parts and len(candidate.parts) == 1:
            return candidate.name
    return str(record.get("name") or "").strip()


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
    workspaces = home / "workspaces"
    collection = Collection()
    seen_slugs: set[str] = set()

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

        workspace = workspaces / _workspace_name(record)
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
            collection.skipped.append({"agent": name, "path": _workspace_name(record), "reason": "workspace_missing"})

        collection.agents.append(
            {
                "name": name,
                "slug": slug,
                "workspace": _workspace_name(record),
                "config": sanitize_agent_record(record),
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
    for item in collection.items:
        try:
            data = item.source.read_bytes() if item.source else (item.payload or b"")
        except OSError as exc:
            raise BackupError(
                "hashibackup_unreadable",
                f"Cannot read {item.relative}: {exc.__class__.__name__}",
                detail=str(item.source),
            ) from exc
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
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = staging / f"new-{index}"
    temporary.write_bytes(payload)
    os.replace(temporary, target)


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
    config: dict[str, Any] | None = None
    config_snapshot: bytes | None = None
    if config_path.is_file():
        config_snapshot = config_path.read_bytes()
        try:
            config = json.loads(config_snapshot.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError) as exc:
            archive.close()
            raise BackupError(
                "hashibackup_no_instance", f"agents.json is unreadable: {exc}", detail=str(config_path)
            ) from exc
    config = config if isinstance(config, dict) else {"global": {}, "agents": []}
    records = config.get("agents")
    if not isinstance(records, list):
        records = []
        config["agents"] = records

    staging_root = backup_dir(home)
    staging_root.mkdir(parents=True, exist_ok=True)
    # Staging lives beside the packages so every swap is a same-volume rename.
    staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(staging_root)))
    created: list[Path] = []
    replaced: list[tuple[Path, Path]] = []
    report_agents: list[dict[str, Any]] = []

    try:
        index = 0
        for entry in manifest["agents"]:
            if not isinstance(entry, Mapping):
                continue
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            record = entry.get("config") if isinstance(entry.get("config"), Mapping) else {}
            workspace_name = str(entry.get("workspace") or "").strip() or _workspace_name(record) or name
            if not workspace_name or "/" in workspace_name or "\\" in workspace_name or workspace_name in (".", ".."):
                raise BackupError(
                    "hashibackup_package_invalid",
                    f"Agent {name!r} names an unusable workspace",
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
                expected = str(file_entry.get("sha256") or "")
                if expected and _sha256(payload) != expected:
                    raise BackupError(
                        "hashibackup_package_invalid",
                        f"{arcname} does not match its manifest checksum",
                    )

                if target.exists():
                    backup_copy = staging / f"old-{index}"
                    shutil.copy2(target, backup_copy)
                    replaced.append((target, backup_copy))
                else:
                    created.append(target)
                index += 1
                _write_atomic(target, payload, staging, index)
                restored.append(relative)

            existing = _find_agent_index(records, name)
            if record:
                if existing is None:
                    records.append(dict(record))
                    notes.append(f"Agent {name} was added to {AGENT_CONFIG_NAME}.")
                else:
                    records[existing] = dict(record)
            report_agents.append(
                {
                    "name": name,
                    "workspace": workspace_name,
                    "files": len(restored),
                    "config": "added" if existing is None else "updated",
                }
            )

        if report_agents:
            config_bytes = json.dumps(config, indent=2, ensure_ascii=False).encode("utf-8")
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_tmp = staging / "agents.json.new"
            config_tmp.write_bytes(config_bytes)
            os.replace(config_tmp, config_path)
    except BackupError:
        _rollback(replaced, created, config_path, config_snapshot)
        archive.close()
        raise
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        _rollback(replaced, created, config_path, config_snapshot)
        archive.close()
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


def _rollback(
    replaced: Iterable[tuple[Path, Path]],
    created: Iterable[Path],
    config_path: Path,
    config_snapshot: bytes | None,
) -> None:
    for target, backup_copy in reversed(list(replaced)):
        try:
            os.replace(backup_copy, target)
        except OSError:  # pragma: no cover - a rollback must keep going
            continue
    for path in created:
        try:
            path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            continue
    try:
        if config_snapshot is not None:
            config_path.write_bytes(config_snapshot)
        elif config_path.exists():
            # The package created the only configuration this instance had; a
            # rolled-back restore must not leave that behind either.
            config_path.unlink()
    except OSError:  # pragma: no cover
        pass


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
