"""Immutable Function Worker generation qualification.

HASHI Core never imports a candidate into its active module space. This module
compiles and hashes the complete Agent-function closure plus its static assets,
validates that closure in a disposable interpreter, and returns an immutable
receipt which a persistent per-Agent Worker must re-verify.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import re
import stat
import subprocess
import sys
import time
import traceback
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator.function_contract import (
    FUNCTION_MODULE_PREFIXES,
    FunctionContractError,
    discover_loaded_function_modules,
    function_module_order_key,
    is_function_module_name,
    validate_function_contract,
)
from orchestrator.kernel_artifact import manifest_digest
from orchestrator.kernel_import_guard import candidate_import_guard as stable_import_guard
from orchestrator.manager_registry import FUNCTION_MANAGER_SPECS
from orchestrator.post_turn_registry import BUNDLED_OBSERVERS
from orchestrator.runtime_contract import (
    RuntimeContractError,
    RuntimeFingerprint,
    compare_runtime_fingerprints,
    current_runtime_fingerprint,
    enforce_runtime_contract,
    load_runtime_policy,
    validate_standard_dependencies,
)
from orchestrator.runtime_fingerprint_cache import cached_current_runtime_fingerprint

PROBE_RESULT_PREFIX = "HASHI_FUNCTION_PROBE_RESULT="
DEFAULT_PROBE_TIMEOUT_SECONDS = 180.0
FUNCTION_GENERATION_SCHEMA_VERSION = 2
_ROOT_PACKAGES = tuple(prefix[:-1] for prefix in FUNCTION_MODULE_PREFIXES)
logger = logging.getLogger("BridgeU.Orchestrator")

# A cold Core deliberately need not import Agent modules. These roots define
# the operational surface; static closure and the probe expand them.
FUNCTION_GENERATION_ENTRYPOINTS = (
    "orchestrator.runtime_app_host",
    "orchestrator.runtime_release",
    "orchestrator.function_worker_host",
    "orchestrator.admin_local_testing",
    "orchestrator.flexible_agent_runtime",
    "orchestrator.runtime_command_binding",
    "orchestrator.voice_manager",
    # Imported lazily inside the Workbench API HAL setup block; seed it so the
    # static closure cannot silently drop hal.* when that block changes.
    "hal.service",
    "tools.registry",
    "transports.chat_router",
    "transports.whatsapp",
    "remote.main",
)

# Platform launchers execute outside the Python import graph but are part of
# the Function lifecycle contract. A broad /reboot must reject a generation
# whose Remote/restart path is absent, modified, or uncommitted.
REQUIRED_FUNCTION_ASSETS = (
    "bin/bridge-u.bat",
    "bin/bridge_ctl.ps1",
    "bin/hashi_remote_ctl.ps1",
    "bin/hashi_remote_task_runner.ps1",
    "bin/hashi_restart_ctl.ps1",
    "bin/hashi_restart_task_runner.ps1",
    "scripts/check_runtime_contract.py",
    "scripts/resolve_instance_runtime.py",
)

_ASSET_EXCLUDED_PREFIXES = ("flow/runs/",)
_ASSET_EXCLUDED_PARTS = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
_GIT_COMMIT = re.compile(r"[0-9a-f]{40,64}")


class FunctionGenerationError(FunctionContractError):
    """A candidate function generation cannot safely enter a Worker."""


class UncommittedFunctionSourceError(FunctionGenerationError):
    """Qualified Function source is not yet committed."""


def compare_function_candidate_runtime(
    expected: RuntimeFingerprint,
    candidate: RuntimeFingerprint,
    *,
    code_root: Path,
) -> None:
    """Compare a Function candidate while ignoring only unrelated extras.

    The standard lock remains authoritative and is checked in the process
    whose fingerprint is being accepted.  The all-distributions digest is
    deliberately not an equality gate because optional tools may add packages
    without changing any locked runtime dependency.
    """

    policy = load_runtime_policy(code_root)
    validate_standard_dependencies(code_root, policy)
    if expected.dependency_digest != candidate.dependency_digest:
        logger.info(
            "Function candidate has unrelated distribution drift; "
            "the exact standard lock remains satisfied"
        )
    compare_runtime_fingerprints(
        replace(expected, dependency_digest=candidate.dependency_digest),
        candidate,
    )


@dataclass(frozen=True)
class SourceEntry:
    module: str
    relative_path: str
    sha256: str


@dataclass(frozen=True)
class AssetEntry:
    relative_path: str
    sha256: str
    executable: bool


@dataclass(frozen=True)
class SourceManifest:
    generation_id: str
    entries: tuple[SourceEntry, ...]
    assets: tuple[AssetEntry, ...] = ()

    @property
    def module_names(self) -> tuple[str, ...]:
        return tuple(entry.module for entry in self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": FUNCTION_GENERATION_SCHEMA_VERSION,
            "generation_id": self.generation_id,
            "entries": [asdict(entry) for entry in self.entries],
            "assets": [asdict(asset) for asset in self.assets],
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> SourceManifest:
        try:
            if int(value["schema_version"]) != FUNCTION_GENERATION_SCHEMA_VERSION:
                raise FunctionGenerationError(
                    "Serialized function manifest schema is unsupported"
                )
            entries = tuple(
                SourceEntry(
                    module=str(entry["module"]),
                    relative_path=str(entry["relative_path"]),
                    sha256=str(entry["sha256"]),
                )
                for entry in value.get("entries", ())
            )
            assets = tuple(
                AssetEntry(
                    relative_path=str(asset["relative_path"]),
                    sha256=str(asset["sha256"]),
                    executable=bool(asset["executable"]),
                )
                for asset in value.get("assets", ())
            )
            manifest = cls(
                generation_id=str(value["generation_id"]),
                entries=entries,
                assets=assets,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise FunctionGenerationError(
                "Serialized function manifest is malformed"
            ) from exc
        if manifest != build_source_manifest_from_entries(entries, assets=assets):
            raise FunctionGenerationError(
                "Serialized function manifest has an invalid generation digest"
            )
        return manifest


@dataclass(frozen=True)
class CandidateProbeReceipt:
    generation_id: str
    module_names: tuple[str, ...]
    runtime: RuntimeFingerprint
    probe_pid: int
    source_commit: str = ""
    # Whole manifest the isolated Worker derived from its own import closure.
    # Reusing it lets Core verify bytes instead of re-parsing every module a
    # third time; it never replaces Core's own byte and commit gates.
    manifest: SourceManifest | None = field(default=None, compare=False, repr=False)
    # Diagnostics from the disposable probe; not part of the generation identity.
    stage_timings_ms: tuple[tuple[str, float], ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class VerifiedFunctionGeneration:
    """Disposable-probe receipt for exact source and asset bytes."""

    code_root: Path
    manifest: SourceManifest
    receipt: CandidateProbeReceipt

    def verify(self, expected_runtime: RuntimeFingerprint) -> None:
        policy = load_runtime_policy(self.code_root)
        live_runtime = cached_current_runtime_fingerprint(
            policy, code_root=self.code_root
        )
        compare_function_candidate_runtime(
            expected_runtime,
            live_runtime,
            code_root=self.code_root,
        )
        compare_function_candidate_runtime(
            self.receipt.runtime,
            live_runtime,
            code_root=self.code_root,
        )
        verify_source_manifest(self.manifest, code_root=self.code_root)
        source_commit = verify_manifest_source_commit(
            self.manifest,
            code_root=self.code_root,
        )
        if source_commit != self.receipt.source_commit:
            raise FunctionGenerationError(
                "Function generation source commit changed after qualification"
            )

    def verify_qualified_source(self, expected_runtime: RuntimeFingerprint) -> None:
        """Revalidate exact bytes already accepted by the isolated probe.

        ``verify()`` rebuilds and recompiles the complete static dependency
        closure.  That work is required while qualifying a *new* generation,
        but repeating it for every Worker adds no evidence once the probe has
        accepted this immutable manifest.  At that point an exact source and
        asset byte comparison, plus the unchanged Core runtime fingerprint,
        proves that the qualified generation is still the one being used.
        """

        policy = load_runtime_policy(self.code_root)
        live_runtime = cached_current_runtime_fingerprint(
            policy, code_root=self.code_root
        )
        compare_function_candidate_runtime(
            expected_runtime,
            live_runtime,
            code_root=self.code_root,
        )
        compare_function_candidate_runtime(
            self.receipt.runtime,
            live_runtime,
            code_root=self.code_root,
        )
        verify_qualified_manifest_bytes(self.manifest, code_root=self.code_root)
        source_commit = verify_manifest_source_commit(
            self.manifest,
            code_root=self.code_root,
        )
        if source_commit != self.receipt.source_commit:
            raise FunctionGenerationError(
                "Function generation source commit changed after qualification"
            )

    def verify_qualification_seal(
        self, expected_runtime: RuntimeFingerprint
    ) -> None:
        """Cheaply prove that a qualified checkout and runtime are unchanged.

        The isolated probe already bound the manifest to exact bytes.  On a
        cache hit, the Git commit plus a clean qualified path set proves those
        tracked bytes still match HEAD without reading the full closure again.
        The protected Worker bootstrap remains the authority for bytes in each
        process artifact.
        """

        policy = load_runtime_policy(self.code_root)
        live_runtime = cached_current_runtime_fingerprint(
            policy, code_root=self.code_root
        )
        compare_function_candidate_runtime(
            expected_runtime,
            live_runtime,
            code_root=self.code_root,
        )
        compare_function_candidate_runtime(
            self.receipt.runtime,
            live_runtime,
            code_root=self.code_root,
        )
        source_commit = verify_manifest_source_commit(
            self.manifest,
            code_root=self.code_root,
        )
        if source_commit != self.receipt.source_commit:
            raise FunctionGenerationError(
                "Function generation source commit changed after qualification"
            )

    def refresh_qualification_seal(
        self, expected_runtime: RuntimeFingerprint
    ) -> VerifiedFunctionGeneration:
        """Admit an unchanged content generation after checkout provenance moves.

        A content-addressed Function generation may remain byte-for-byte
        identical across a documentation-only commit.  At cache admission we
        first retain the cheap runtime and clean-checkout proof.  Only when the
        Git identity moved do we hash the already-qualified manifest once and
        bind a new receipt to the current commit.  The strict
        ``verify_qualification_seal`` remains the final cutover guard, so a
        source change during one reboot transaction is still rejected.
        """

        policy = load_runtime_policy(self.code_root)
        live_runtime = cached_current_runtime_fingerprint(
            policy, code_root=self.code_root
        )
        compare_function_candidate_runtime(
            expected_runtime,
            live_runtime,
            code_root=self.code_root,
        )
        compare_function_candidate_runtime(
            self.receipt.runtime,
            live_runtime,
            code_root=self.code_root,
        )
        source_commit = verify_manifest_source_commit(
            self.manifest,
            code_root=self.code_root,
        )
        if source_commit == self.receipt.source_commit:
            return self
        verify_qualified_manifest_bytes(self.manifest, code_root=self.code_root)
        return replace(
            self,
            receipt=replace(self.receipt, source_commit=source_commit),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "code_root": str(self.code_root),
            "manifest": self.manifest.to_dict(),
            "receipt": {
                "generation_id": self.receipt.generation_id,
                "module_names": list(self.receipt.module_names),
                "runtime": self.receipt.runtime.to_dict(),
                "probe_pid": self.receipt.probe_pid,
                "source_commit": self.receipt.source_commit,
            },
        }


def _function_source_index(code_root: Path) -> dict[str, Path]:
    root = Path(code_root).resolve()
    indexed: dict[str, Path] = {}
    for package in _ROOT_PACKAGES:
        package_root = root / package
        if not package_root.is_dir():
            continue
        for source in package_root.rglob("*.py"):
            relative = source.relative_to(root)
            parts = list(relative.with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            if parts:
                indexed[".".join(parts)] = source.resolve()
    return indexed


def _module_source_path(
    name: str,
    code_root: Path,
    modules: Mapping[str, ModuleType] | None,
    source_index: Mapping[str, Path],
) -> Path | None:
    indexed = source_index.get(name)
    if indexed is not None:
        return indexed
    module = (modules or {}).get(name)
    raw_file = getattr(module, "__file__", None) if module is not None else None
    if not raw_file:
        return None
    path = Path(raw_file)
    if path.suffix in {".pyc", ".pyo"}:
        path = Path(str(path)[:-1])
    try:
        resolved = path.resolve()
        resolved.relative_to(Path(code_root).resolve())
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_file() and resolved.suffix == ".py" else None


def _declared_function_imports(
    module_name: str,
    source_path: Path,
    *,
    code_root: Path,
    source_index: Mapping[str, Path],
    tree: ast.AST | None = None,
) -> set[str]:
    """Return function imports anywhere in the AST, including lazy branches."""

    relative = source_path.relative_to(code_root).as_posix()
    package = (
        module_name
        if relative.endswith("/__init__.py")
        else module_name.rpartition(".")[0]
    )
    if tree is None:
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    candidates: list[str] = []

    class AllImportVisitor(ast.NodeVisitor):
        def visit_Import(self, node: ast.Import) -> None:
            candidates.extend(alias.name for alias in node.names)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            base = node.module or ""
            if node.level:
                try:
                    base = importlib.util.resolve_name(
                        "." * node.level + base,
                        package,
                    )
                except (ImportError, ValueError):
                    return
            if base:
                candidates.append(base)
                candidates.extend(
                    f"{base}.{alias.name}"
                    for alias in node.names
                    if alias.name != "*"
                )

        def visit_Call(self, node: ast.Call) -> None:
            dynamic_name: str | None = None
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "importlib"
                and node.func.attr == "import_module"
            ):
                dynamic_name = (
                    node.args[0].value
                    if node.args and isinstance(node.args[0], ast.Constant)
                    else None
                )
            elif isinstance(node.func, ast.Name) and node.func.id == "__import__":
                dynamic_name = (
                    node.args[0].value
                    if node.args and isinstance(node.args[0], ast.Constant)
                    else None
                )
            if isinstance(dynamic_name, str):
                candidates.append(dynamic_name)
            self.generic_visit(node)

    AllImportVisitor().visit(tree)
    declared: set[str] = set()
    for candidate in candidates:
        probe = candidate
        while probe:
            if is_function_module_name(probe) and probe in source_index:
                declared.add(probe)
                break
            probe = probe.rpartition(".")[0]
    return declared


def _module_scope_dependencies(
    entry: SourceEntry,
    *,
    code_root: Path,
    available: set[str],
    tree: ast.AST | None = None,
) -> set[str]:
    source = code_root / entry.relative_path
    if tree is None:
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    package = (
        entry.module
        if entry.relative_path.endswith("/__init__.py")
        else entry.module.rpartition(".")[0]
    )
    candidates: list[str] = []

    class ModuleImportVisitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            del node

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            del node

        def visit_Lambda(self, node: ast.Lambda) -> None:
            del node

        def visit_Import(self, node: ast.Import) -> None:
            candidates.extend(alias.name for alias in node.names)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            base = node.module or ""
            if node.level:
                try:
                    base = importlib.util.resolve_name(
                        "." * node.level + base,
                        package,
                    )
                except (ImportError, ValueError):
                    return
            if base:
                candidates.append(base)
                candidates.extend(
                    f"{base}.{alias.name}"
                    for alias in node.names
                    if alias.name != "*"
                )

    ModuleImportVisitor().visit(tree)
    dependencies: set[str] = set()
    for candidate in candidates:
        probe = candidate
        while probe:
            if probe in available and probe != entry.module:
                dependencies.add(probe)
                break
            probe = probe.rpartition(".")[0]
    return dependencies


def _order_source_entries(
    entries: list[SourceEntry],
    code_root: Path,
    *,
    dependencies: Mapping[str, set[str]] | None = None,
) -> list[SourceEntry]:
    by_name = {entry.module: entry for entry in entries}
    available = set(by_name)
    dependencies = {name: set(values) & available for name, values in dependencies.items()} if dependencies is not None else {
        name: _module_scope_dependencies(
            entry,
            code_root=code_root,
            available=available,
        )
        for name, entry in by_name.items()
    }
    ordered: list[SourceEntry] = []
    remaining = set(by_name)
    while remaining:
        ready = [name for name in remaining if not (dependencies[name] & remaining)]
        if not ready:
            ready = [min(remaining, key=function_module_order_key)]
        for name in sorted(ready, key=function_module_order_key):
            if name in remaining:
                ordered.append(by_name[name])
                remaining.remove(name)
    return ordered


def _asset_entries(
    code_root: Path,
    *,
    require_lifecycle_assets: bool = False,
) -> tuple[AssetEntry, ...]:
    root = Path(code_root).resolve()
    publishable = _git_clean_tracked_paths(root)
    full_product = (root / "orchestrator" / "runtime_app.py").is_file()
    assets: list[AssetEntry] = []
    recorded: set[str] = set()
    skipped_optional = 0

    def append_asset(source: Path, relative_text: str) -> None:
        if source.is_symlink():
            raise FunctionGenerationError(
                f"Function asset must not be a symbolic link: {relative_text}"
            )
        mode = source.stat().st_mode
        assets.append(
            AssetEntry(
                relative_path=relative_text,
                sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                executable=bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)),
            )
        )
        recorded.add(relative_text)

    if require_lifecycle_assets:
        for relative_text in REQUIRED_FUNCTION_ASSETS:
            source = root.joinpath(*PurePosixPath(relative_text).parts)
            if not source.is_file():
                if full_product:
                    raise FunctionGenerationError(
                        f"Required Function lifecycle asset is missing: {relative_text}"
                    )
                continue
            append_asset(source, relative_text)

    # Documentation is an on-demand Function resource, never automatic prompt
    # inclusion. Keep the same clean-Git publication rule as other assets.
    from orchestrator.agent_documentation import ROOT_DOCUMENTS

    for relative_text in sorted(ROOT_DOCUMENTS):
        source = root / relative_text
        if not source.is_file():
            continue
        if publishable is not None and relative_text not in publishable:
            skipped_optional += 1
            continue
        append_asset(source, relative_text)

    for package in (*_ROOT_PACKAGES, "locales", "docs"):
        package_root = root / package
        if not package_root.is_dir():
            continue
        for source in package_root.rglob("*"):
            if not source.is_file():
                continue
            relative = source.relative_to(root)
            relative_text = relative.as_posix()
            if relative_text in recorded:
                continue
            if source.suffix in {".py", ".pyc", ".pyo"}:
                continue
            if any(part in _ASSET_EXCLUDED_PARTS for part in relative.parts):
                continue
            if relative_text.startswith(_ASSET_EXCLUDED_PREFIXES):
                continue
            if publishable is not None and relative_text not in publishable:
                skipped_optional += 1
                continue
            append_asset(source, relative_text)
    if skipped_optional:
        logger.warning(
            "Continuing Function startup without %s local or modified optional "
            "asset(s)",
            skipped_optional,
        )
    return tuple(sorted(assets, key=lambda item: item.relative_path))


def build_source_manifest_from_entries(
    entries: tuple[SourceEntry, ...] | list[SourceEntry],
    *,
    assets: tuple[AssetEntry, ...] | list[AssetEntry] = (),
) -> SourceManifest:
    canonical_entries = tuple(entries)
    canonical_assets = tuple(assets)
    return SourceManifest(
        generation_id=manifest_digest([asdict(e) for e in canonical_entries], [asdict(a) for a in canonical_assets]),
        entries=canonical_entries,
        assets=canonical_assets,
    )


def _collect_source_closure(
    module_names: Iterable[str],
    *,
    code_root: Path,
    modules: Mapping[str, ModuleType] | None = None,
    source_index: Mapping[str, Path] | None = None,
    known: Iterable[str] = (),
) -> tuple[list[SourceEntry], dict[str, set[str]], set[str]]:
    """Parse one function closure once and keep the dependency graph it used.

    The dependency graph is returned with the entries so a later frame that
    discovers extra modules can re-order the union without re-parsing the
    closure it already has.
    """

    root = Path(code_root).resolve()
    index = _function_source_index(root) if source_index is None else source_index
    entries: list[SourceEntry] = []
    dependencies: dict[str, set[str]] = {}
    missing: list[str] = []
    pending = sorted(set(module_names), key=function_module_order_key)
    # Modules an earlier parse already qualified keep their entry and their
    # graph edges; a delta parse must not read them again.
    visited: set[str] = set(known)
    while pending:
        name = pending.pop(0)
        if name in visited:
            continue
        visited.add(name)
        if not is_function_module_name(name):
            continue
        path = _module_source_path(name, root, modules, index)
        if path is None:
            missing.append(name)
            continue
        data = path.read_bytes()
        try:
            tree = ast.parse(data, filename=str(path))
            compile(tree, str(path), "exec", dont_inherit=True)
        except SyntaxError as exc:
            raise FunctionGenerationError(
                f"Candidate source does not compile: {name}: {exc.msg} "
                f"(line {exc.lineno})"
            ) from exc
        entries.append(
            SourceEntry(
                module=name,
                relative_path=path.relative_to(root).as_posix(),
                sha256=hashlib.sha256(data).hexdigest(),
            )
        )
        discovered = _declared_function_imports(
            name,
            path,
            code_root=root,
            source_index=index,
            tree=tree,
        )
        dependencies[name] = _module_scope_dependencies(
            entries[-1], code_root=root, available=set(index), tree=tree,
        )
        pending.extend(
            sorted(
                discovered - visited - set(pending),
                key=function_module_order_key,
            )
        )
    if missing:
        raise FunctionGenerationError(
            f"Candidate function modules have no project source: {sorted(missing)}"
        )
    return entries, dependencies, visited


def _assemble_source_manifest(
    entries: list[SourceEntry],
    dependencies: Mapping[str, set[str]],
    visited: set[str],
    *,
    code_root: Path,
) -> SourceManifest:
    # A legacy shared generation can only qualify an Agent Worker closure.
    # Keep that closure compatible with its historical asset rules so the
    # new Worker can request the one-time Core handoff. The Core-qualified
    # whole-Function release explicitly seeds ``remote.main`` and therefore
    # requires and fingerprints the Remote/restart launcher chain.
    return build_source_manifest_from_entries(
        _order_source_entries(entries, code_root, dependencies=dependencies),
        assets=_asset_entries(
            code_root,
            require_lifecycle_assets="remote.main" in visited,
        ),
    )


def build_source_manifest(
    module_names: list[str] | tuple[str, ...],
    *,
    code_root: Path,
    modules: Mapping[str, ModuleType] | None = None,
) -> SourceManifest:
    entries, dependencies, visited = _collect_source_closure(
        module_names,
        code_root=code_root,
        modules=modules,
    )
    return _assemble_source_manifest(
        entries, dependencies, visited, code_root=Path(code_root).resolve()
    )


def build_source_manifest_with_dependencies(
    module_names: Iterable[str],
    *,
    code_root: Path,
    modules: Mapping[str, ModuleType] | None = None,
) -> tuple[SourceManifest, dict[str, tuple[str, ...]]]:
    """Build one closure and hand back the dependency graph that ordered it."""

    root = Path(code_root).resolve()
    entries, dependencies, visited = _collect_source_closure(
        module_names,
        code_root=root,
        modules=modules,
    )
    manifest = _assemble_source_manifest(entries, dependencies, visited, code_root=root)
    return manifest, {
        name: tuple(sorted(values)) for name, values in dependencies.items()
    }


def extend_source_manifest(
    manifest: SourceManifest,
    discovered_module_names: Iterable[str],
    *,
    code_root: Path,
    dependencies: Mapping[str, Iterable[str]],
) -> SourceManifest:
    """Qualify a wider runtime closure by parsing only the modules it added.

    ``dependencies`` is the graph the original parse used. The union is
    re-ordered with that graph, so the result is the manifest a full parse of
    the union would have produced, while the closure itself is parsed once.
    """

    root = Path(code_root).resolve()
    known = set(manifest.module_names)
    covered = set(dependencies)
    if not known <= covered:
        raise FunctionGenerationError(
            "Qualified closure was handed an incomplete dependency graph"
        )
    added = {
        str(name)
        for name in discovered_module_names
        if str(name) not in known and is_function_module_name(str(name))
    }
    if not added:
        return manifest
    extra_entries, extra_dependencies, visited_extra = _collect_source_closure(
        tuple(sorted(added, key=function_module_order_key)),
        code_root=root,
        known=known,
    )
    merged_dependencies: dict[str, set[str]] = {
        name: set(values) for name, values in dependencies.items()
    }
    merged_dependencies.update(extra_dependencies)
    merged_entries = [
        *manifest.entries,
        *(entry for entry in extra_entries if entry.module not in known),
    ]
    return _assemble_source_manifest(
        merged_entries,
        merged_dependencies,
        known | visited_extra,
        code_root=root,
    )


def verify_source_manifest(manifest: SourceManifest, *, code_root: Path) -> None:
    current = build_source_manifest(manifest.module_names, code_root=code_root)
    if current != manifest:
        raise FunctionGenerationError(
            "Candidate source or asset changed after verification; "
            "no Function Worker was committed"
        )


def _git_output(code_root: Path, *args: str) -> bytes:
    root = Path(code_root).resolve()
    environment = os.environ.copy()
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *args],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            env=environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise FunctionGenerationError(
            "Function generation source commit could not be verified"
        ) from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise FunctionGenerationError(
            "Function generation source commit could not be verified"
            + (f": {detail[-500:]}" if detail else "")
        )
    return bytes(completed.stdout)


def _nul_paths(payload: bytes) -> set[str]:
    return {
        item.decode("utf-8", errors="surrogateescape").replace("\\", "/")
        for item in payload.split(b"\0")
        if item
    }


def _git_clean_tracked_paths(code_root: Path) -> set[str] | None:
    """Return clean files published by HEAD, or ``None`` outside a checkout.

    Non-Python files found under broad Function roots are optional resources,
    not boot requirements.  A real checkout therefore packages only resources
    that are both committed and unchanged.  Local, ignored, untracked, nested
    repository, and modified resources remain available to their owners on
    disk but cannot make the whole HASHI instance fail qualification.
    """

    try:
        checkout = _git_output(
            code_root,
            "rev-parse",
            "--show-toplevel",
        ).decode("utf-8", errors="replace").strip()
        if not checkout or Path(checkout).resolve() != Path(code_root).resolve():
            return None
        tracked = _nul_paths(
            _git_output(code_root, "ls-tree", "-r", "--name-only", "-z", "HEAD")
        )
        changed = _nul_paths(
            _git_output(code_root, "diff", "--name-only", "-z", "HEAD", "--")
        )
        return tracked - changed
    except FunctionGenerationError:
        # Non-repository unit fixtures retain the historical asset behavior.
        # A real qualification still fails closed in the commit gate below.
        return None


def verify_manifest_source_commit(
    manifest: SourceManifest,
    *,
    code_root: Path,
) -> str:
    """Require every qualified source/asset byte to belong to clean Git HEAD."""

    root = Path(code_root).resolve()
    try:
        checkout = _git_output(root, "rev-parse", "--show-toplevel").decode(
            "utf-8", errors="replace"
        ).strip()
    except FunctionGenerationError:
        if (root / ".git").exists() or (root / ".git").is_symlink():
            raise  # A broken/unavailable checkout can never become a package.
        checkout = ""
    if not checkout or Path(checkout).resolve() != root:
        from orchestrator.function_source_publication import verify_published_manifest
        from orchestrator.runtime_contract import RuntimeContractError
        try:
            return verify_published_manifest(manifest, root)
        except (OSError, ValueError, RuntimeContractError) as exc:
            raise FunctionGenerationError(
                "Function generation must be qualified from a Git repository root "
                "or an installer-published sealed source: " + str(exc)
            ) from exc
    commit = _git_output(root, "rev-parse", "--verify", "HEAD").decode(
        "ascii", errors="replace"
    ).strip().lower()
    if _GIT_COMMIT.fullmatch(commit) is None:
        raise FunctionGenerationError(
            "Function generation source commit could not be verified"
        )

    qualified = {
        item.relative_path for item in (*manifest.entries, *manifest.assets)
    }
    tracked = _nul_paths(
        _git_output(root, "ls-tree", "-r", "--name-only", "-z", "HEAD")
    )
    changed = _nul_paths(
        _git_output(root, "diff", "--name-only", "-z", "HEAD", "--")
    )
    # HEAD membership already rejects every unpublished qualified path, including
    # untracked or ignored source. Enumerating unrelated local trees adds no
    # evidence and can time out in checkouts holding large test fixtures.
    invalid = sorted((qualified - tracked) | (qualified & changed))
    if invalid:
        raise UncommittedFunctionSourceError(
            "Function generation manifest contains files that are not committed: "
            + ", ".join(invalid[:20])
        )
    return commit


def _verified_manifest_path(code_root: Path, relative_path: str) -> Path:
    root = Path(code_root).resolve()
    relative = PurePosixPath(str(relative_path))
    if (
        relative.is_absolute()
        or not relative.parts
        or "\\" in str(relative_path)
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise FunctionGenerationError(
            f"Function manifest path escapes its generation root: {relative_path}"
        )
    candidate = root.joinpath(*relative.parts)
    if not candidate.is_file() or candidate.is_symlink():
        raise FunctionGenerationError(
            f"Function manifest file is missing or unsafe: {relative_path}"
        )
    return candidate


def verify_qualified_manifest_bytes(
    manifest: SourceManifest,
    *,
    code_root: Path,
) -> None:
    """Verify an already-qualified generation without rebuilding its AST graph.

    Every source byte that could have changed the dependency closure is hashed.
    Assets are rediscovered as a set so additions, removals, executable-bit
    changes, and content changes are also rejected.  This is deliberately only
    for manifests carrying a prior isolated-probe receipt; initial generation
    qualification continues to use :func:`verify_source_manifest`.
    """

    root = Path(code_root).resolve()
    try:
        parent_paths = {
            parent
            for item in (*manifest.entries, *manifest.assets)
            for relative in (PurePosixPath(item.relative_path),)
            for parent in relative.parents
            if parent.parts
        }
        for relative in parent_paths:
            if root.joinpath(*relative.parts).is_symlink():
                raise FunctionGenerationError(str(relative))
        for entry in manifest.entries:
            source = _verified_manifest_path(root, entry.relative_path)
            if hashlib.sha256(source.read_bytes()).hexdigest() != entry.sha256:
                raise FunctionGenerationError(entry.relative_path)
        if _asset_entries(
            root,
            require_lifecycle_assets="remote.main" in manifest.module_names,
        ) != manifest.assets:
            raise FunctionGenerationError("asset set")
    except (FunctionGenerationError, OSError) as exc:
        raise FunctionGenerationError(
            "Candidate source or asset changed after verification; "
            "no Function Worker was committed"
        ) from exc


def candidate_import_guard():
    return stable_import_guard(error_type=FunctionGenerationError)


_candidate_import_guard = candidate_import_guard


def run_candidate_probe(
    *,
    code_root: Path,
    module_names: tuple[str, ...],
    expected_runtime: RuntimeFingerprint,
    timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    expected_manifest: SourceManifest | None = None,
    expected_dependencies: Mapping[str, Iterable[str]] | None = None,
) -> CandidateProbeReceipt:
    payload = {
        "code_root": str(Path(code_root).resolve()),
        "module_names": list(module_names),
        "expected_runtime": expected_runtime.to_dict(),
        # Core already parsed this closure once.  Handing it to the isolated
        # Worker, together with the dependency graph that ordered it, lets the
        # probe re-hash the same bytes, or parse only the modules a dynamic
        # import added, instead of rebuilding the closure a second time.
        "expected_manifest": (
            expected_manifest.to_dict() if expected_manifest is not None else None
        ),
        "expected_dependencies": (
            {
                name: list(values)
                for name, values in expected_dependencies.items()
            }
            if expected_dependencies is not None
            else None
        ),
        "probe_entrypoint": json.loads(
            (Path(code_root) / "runtime-entry.json").read_text(encoding="utf-8"))["candidate_probe"],
    }
    from orchestrator.runtime_process import run_protected_call
    try:
        result = run_protected_call(
            {**payload, "runtime": enforce_runtime_contract(Path(code_root)).to_dict()},
            purpose="candidate-probe", timeout=timeout_seconds)
    except TimeoutError as exc:
        raise FunctionGenerationError(
            f"Candidate staging Worker exceeded {timeout_seconds:.1f}s") from exc
    except RuntimeContractError as exc:
        raise FunctionGenerationError(f"Candidate staging Worker rejected generation: {exc}") from exc
    if not result.get("ok"):
        detail = str(result.get("error") or "candidate rejected")
        probe_traceback = str(result.get("traceback") or "").strip()
        if probe_traceback:
            detail = f"{detail}\n{probe_traceback}"
        raise FunctionGenerationError(
            f"Candidate staging Worker rejected generation: {detail}"
        )
    runtime = RuntimeFingerprint.from_mapping(result["runtime"])
    compare_function_candidate_runtime(
        expected_runtime,
        runtime,
        code_root=code_root,
    )
    probe_manifest = result.get("manifest")
    return CandidateProbeReceipt(
        generation_id=str(result["generation_id"]),
        module_names=tuple(str(name) for name in result["module_names"]),
        runtime=runtime,
        probe_pid=int(result["probe_pid"]),
        source_commit=str(result["source_commit"]),
        manifest=(
            SourceManifest.from_mapping(probe_manifest)
            if isinstance(probe_manifest, Mapping)
            else None
        ),
        stage_timings_ms=tuple(
            (str(name), float(elapsed_ms))
            for name, elapsed_ms in result.get("stage_timings_ms", {}).items()
        ),
    )


def adopt_expanded_probe_closure(
    manifest: SourceManifest,
    *,
    code_root: Path,
) -> SourceManifest:
    """Accept the isolated Worker's wider closure after re-hashing every byte.

    The probe derived this manifest from its own import closure.  Core re-hashes
    each source byte and rediscovers the asset set, so a source or asset that
    drifted still fails qualification; only the third full AST pass disappears.
    Manifests carrying no probe receipt never reach here.
    """

    verify_qualified_manifest_bytes(manifest, code_root=code_root)
    return manifest


def probe_function_generation(
    kernel: Any,
    *,
    module_names: list[str] | tuple[str, ...] | None = None,
    probe_runner=run_candidate_probe,
    timing_callback=None,
) -> VerifiedFunctionGeneration:
    """Qualify exact source/assets without importing them into HASHI Core."""

    def timed(name, function, *args, **kwargs):
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            if timing_callback is not None:
                timing_callback(name, (time.perf_counter() - started) * 1000)

    code_root = Path(kernel.paths.code_root).resolve()
    expected_runtime = getattr(kernel, "runtime_fingerprint", None)
    if not isinstance(expected_runtime, RuntimeFingerprint):
        raise FunctionGenerationError(
            "Core runtime fingerprint is unavailable; Function Worker reboot is disabled"
        )
    requested = set(FUNCTION_GENERATION_ENTRYPOINTS)
    requested.update(spec.module for spec in FUNCTION_MANAGER_SPECS)
    requested.update(module for module, _attribute in BUNDLED_OBSERVERS.values())
    # The shared process's live ``sys.modules`` set is timing-dependent: after Workbench
    # starts it contains shared-service modules that are absent during cold
    # bootstrap. Seeding a Function generation from that set makes /reboot
    # absorb unrelated loaded modules and produces a different artifact from a
    # cold start. Explicit roots plus static closure and the isolated probe are
    # the single deterministic qualification path for both cases.
    if module_names is not None:
        requested.update(module_names)
    initial_manifest, initial_dependencies = timed(
        "initial_manifest",
        build_source_manifest_with_dependencies,
        tuple(sorted(requested, key=function_module_order_key)),
        code_root=code_root,
    )
    source_commit = timed(
        "initial_commit_check",
        verify_manifest_source_commit,
        initial_manifest,
        code_root=code_root,
    )
    receipt = timed(
        "isolated_probe",
        probe_runner,
        code_root=code_root,
        module_names=initial_manifest.module_names,
        expected_runtime=expected_runtime,
        # Reuse the manifest just built here instead of parsing it again inside
        # the isolated Worker.
        expected_manifest=initial_manifest,
        # The graph that ordered it. A wider runtime closure is re-ordered from
        # this graph after parsing only the modules it added.
        expected_dependencies=initial_dependencies,
    )
    if timing_callback is not None:
        for name, elapsed_ms in receipt.stage_timings_ms:
            timing_callback(f"isolated_probe.{name}", elapsed_ms)
    if set(receipt.module_names) == set(initial_manifest.module_names):
        # The independent interpreter accepted the exact generation digest and
        # commit produced above.  The final Git gate below closes source drift;
        # re-reading the whole closure here would add no independent evidence.
        manifest = initial_manifest
    elif receipt.manifest is not None and (
        set(receipt.manifest.module_names) == set(receipt.module_names)
    ):
        # A dynamic import expanded the closure inside the isolated Worker.  Its
        # manifest is re-digested by ``SourceManifest.from_mapping`` and every
        # byte is re-hashed here, so Core still refuses any source or asset that
        # drifted; only the third AST pass disappears.
        manifest = timed(
            "final_manifest_bytes",
            adopt_expanded_probe_closure,
            receipt.manifest,
            code_root=code_root,
        )
    else:
        # An older probe returned no manifest: qualify its graph normally.
        manifest = timed(
            "final_manifest", build_source_manifest, receipt.module_names, code_root=code_root
        )
    if manifest.generation_id != receipt.generation_id:
        raise FunctionGenerationError(
            "Candidate source/assets differ between Core and staging Worker"
        )
    if receipt.source_commit != source_commit:
        raise FunctionGenerationError(
            "Candidate source commit differs between Core and staging Worker"
        )
    if timed(
        "final_commit_check", verify_manifest_source_commit, manifest,
        code_root=code_root,
    ) != source_commit:
        raise FunctionGenerationError(
            "Candidate source commit changed during Function qualification"
        )
    generation = VerifiedFunctionGeneration(
        code_root=code_root,
        manifest=manifest,
        receipt=receipt,
    )
    return generation


def probe_candidate_payload(payload: dict) -> dict:
    stage_timings_ms: dict[str, float] = {}

    def timed(name, function, *args, **kwargs):
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            stage_timings_ms[name] = round(
                (time.perf_counter() - started) * 1000, 1
            )

    try:
        code_root = Path(payload["code_root"]).resolve()
        sys.path.insert(0, str(code_root))
        policy = load_runtime_policy(code_root)
        runtime = timed(
            "runtime_fingerprint",
            current_runtime_fingerprint,
            policy, code_root=code_root,
        )
        expected = RuntimeFingerprint.from_mapping(payload["expected_runtime"])
        compare_function_candidate_runtime(
            expected,
            runtime,
            code_root=code_root,
        )
        requested = tuple(str(name) for name in payload["module_names"])
        def import_and_validate():
            with candidate_import_guard():
                for name in requested:
                    importlib.import_module(name)
                validate_function_contract()

        timed("imports_contract", import_and_validate)
        expanded = timed(
            "loaded_module_discovery",
            discover_loaded_function_modules,
            code_root=code_root,
        )
        # The parent parsed this closure before staging.  When every module the
        # probe actually imported is inside that manifest, re-hash the bytes
        # instead of rebuilding an identical AST graph: the drift check stays,
        # the second full parse disappears.
        reused = None
        delta_modules = 0
        expected_mapping = payload.get("expected_manifest")
        dependencies_mapping = payload.get("expected_dependencies")
        if isinstance(expected_mapping, Mapping):
            adopted = SourceManifest.from_mapping(expected_mapping)
            qualified = set(adopted.module_names)
            if set(expanded) <= qualified:
                timed(
                    "manifest_bytes",
                    verify_qualified_manifest_bytes,
                    adopted,
                    code_root=code_root,
                )
                reused = adopted
            elif isinstance(dependencies_mapping, Mapping) and qualified <= set(
                dependencies_mapping
            ):
                # A dynamic import widened the closure.  Parse only the added
                # modules and re-order the union from Core's graph: the closure
                # itself is parsed once.  Core re-hashes every byte of the
                # result in ``adopt_expanded_probe_closure``.
                delta_modules = len(set(expanded) - qualified)
                reused = timed(
                    "manifest_delta",
                    extend_source_manifest,
                    adopted,
                    tuple(expanded),
                    code_root=code_root,
                    dependencies={
                        str(name): tuple(str(value) for value in values)
                        for name, values in dependencies_mapping.items()
                    },
                )
        if reused is None and isinstance(expected_mapping, Mapping):
            # Core's manifest could not be reused or extended.  Qualification is
            # still correct, but this costs a second full parse, so make the
            # cause visible instead of paying it silently on every reboot.
            logger.warning(
                "Function qualification could not reuse the Core source manifest "
                "(%s modules discovered, %s qualified, dependency graph %s)",
                len(set(expanded)),
                len(expected_mapping.get("entries") or ()),
                "missing"
                if not isinstance(dependencies_mapping, Mapping)
                else "incomplete",
            )
        manifest = (
            reused
            if reused is not None
            else timed(
                "manifest", build_source_manifest, tuple(expanded), code_root=code_root
            )
        )

        source_commit = timed(
            "commit_check",
            verify_manifest_source_commit,
            manifest,
            code_root=code_root,
        )
        result = {
            "ok": True,
            "generation_id": manifest.generation_id,
            "module_names": list(manifest.module_names),
            # Core re-derives this digest from the entries and re-hashes every
            # byte; shipping it only removes a redundant third AST pass.
            "manifest": manifest.to_dict(),
            # True when the probe re-hashed Core's manifest, or parsed only the
            # modules a dynamic import added, instead of parsing the closure a
            # second time.
            "manifest_reused": reused is not None,
            # How many modules the delta parse covered; 0 when Core's manifest
            # already covered the runtime closure.
            "manifest_delta_modules": delta_modules,
            "runtime": runtime.to_dict(),
            "probe_pid": os.getpid(),
            "source_commit": source_commit,
            "stage_timings_ms": stage_timings_ms,
        }
        return result
    except Exception as exc:
        result = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(limit=20),
            "probe_pid": os.getpid(),
            "stage_timings_ms": stage_timings_ms,
        }
        return result


def _probe_main() -> int:
    result = probe_candidate_payload(json.loads(sys.stdin.read()))
    print(PROBE_RESULT_PREFIX + json.dumps(result, sort_keys=True), flush=True)
    return 0 if result.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args(argv)
    if args.probe:
        return _probe_main()
    parser.error("function_generation is an internal Functions module")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
# HASHI-Fingerprint: hfp_ace9e962fbdc4b788ef579b2d372d163
