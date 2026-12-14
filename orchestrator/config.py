from __future__ import annotations

import importlib
import logging
import os
import urllib.parse
from dataclasses import dataclass, field
from orchestrator.fingerprint.models import FingerprintPolicy
from pathlib import Path
from typing import Any

from orchestrator.agent_incarnation import project_lifecycle_identity
from orchestrator.agent_delivery_policy import (
    TELEGRAM_MIRROR_INHERIT,
    normalize_telegram_mirror_policy,
)
from orchestrator.enterprise.profile import (
    parse_profile_context,
    validate_profile_context,
)
from orchestrator.agent_config_json import write_agent_config_json as write_config_json
from orchestrator.config_json import (
    ConfigDurabilityError,
    read_config_json,
)
from orchestrator.pathing import resolve_agy_executable, resolve_command_value, resolve_dsh_executable, resolve_path_value
from orchestrator.pcm import (
    PCMValidationError,
    atomic_write_pcm,
    canonical_agent_md,
    convert_legacy_pcm_text,
    load_pcm_document,
    parse_pcm_text,
)
from orchestrator.runtime_defaults import (
    DEFAULT_API_GATEWAY_PORT,
    DEFAULT_GLOBAL_ALLOWED_TOOLS,
    DEFAULT_HASHI_REMOTE_PORT,
    DEFAULT_WORKBENCH_PORT,
)
from orchestrator.timezone_policy import canonical_timezone_name
from orchestrator.telegram_identity import (
    resolve_owner_scope_id,
    resolve_telegram_owner_id,
    resolve_telegram_token_key,
)

# Valid access_scope values:
#   "workspace" - only the agent's workspace_dir (most restrictive)
#   "project"   - the project root / repo root (sensible default)
#   "drive"     - full drive root e.g. C:\ (least restrictive)
VALID_ACCESS_SCOPES = {"workspace", "project", "drive"}
SESSION_MODE_BACKENDS = frozenset(
    {"claude-cli", "codex-cli", "dsh-cli", "grok-cli", "her-v2", "antigravity-cli"}
)
DEFAULT_AGENT_MODE = "fixed"
SUPPORTED_AGENT_MODES = frozenset({"fixed", "flex"})
RETIRED_AGENT_MODES = frozenset({"wrapper", "audit", "dual-brain"})
# Source tag for turns that begin a fresh session; such turns are excluded from
# episodic/history memory writes.
SESSION_RESET_SOURCE = "session_reset"
LEGACY_FIXED_CONFIG_BACKUP_SUFFIX = ".pre-flex-migration.bak"
LEGACY_PCM_CONFIG_BACKUP_SUFFIX = ".pre-pcm-migration.bak"
config_logger = logging.getLogger("BridgeU.Config")


def default_global_tools_config() -> dict[str, list[str]]:
    """Return the personal-instance Tool policy used when none is declared."""

    return {"allowed": list(DEFAULT_GLOBAL_ALLOWED_TOOLS)}


def _backend_registry():
    # Shared compatibility belongs to the qualified Function catalogue.
    # Instance model/effort opt-ins resolve from local configuration.
    return importlib.import_module("orchestrator.flexible_backend_registry")


def _is_wsl() -> bool:
    return bool(importlib.import_module("orchestrator.process_execution").is_wsl())


def default_agent_mode_for_backend(engine: str | None) -> str:
    """Return the product default while respecting backend capabilities."""

    canonical = _backend_registry().canonical_backend_engine(engine)
    return (
        DEFAULT_AGENT_MODE
        if canonical in SESSION_MODE_BACKENDS
        else "flex"
    )


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def resolve_access_root(scope: str, workspace_dir: Path, project_root: Path) -> Path:
    """Resolve an access_scope string to an actual filesystem path."""
    if scope == "workspace":
        return workspace_dir
    elif scope == "project":
        return project_root if project_root is not None else workspace_dir
    elif scope == "drive":
        if _is_wsl():
            # WSL's filesystem anchor is '/', not the mounted Windows drive.
            # Prefer the drive containing the task/project and never turn a
            # Windows "drive" grant into the whole Linux root filesystem.
            for candidate in (workspace_dir, project_root):
                if candidate is None:
                    continue
                resolved = Path(candidate).expanduser().resolve()
                parts = resolved.parts
                if (
                    len(parts) >= 3
                    and parts[0] == "/"
                    and parts[1] == "mnt"
                    and len(parts[2]) == 1
                    and parts[2].isalpha()
                ):
                    return Path("/mnt") / parts[2].lower()
            return (
                Path(project_root).expanduser().resolve()
                if project_root is not None
                else Path(workspace_dir).expanduser().resolve()
            )
        return Path(workspace_dir.anchor)
    # Safe fallback
    return workspace_dir


def normalize_workbench_frontend_url(raw: Any) -> str:
    """Return a usable http(s) base URL, or ``""`` when the value cannot be used.

    Page capture is optional. A malformed value must never stop the Backend API
    from starting (or break an ordinary observe), so the bad address is dropped
    here and callers simply report capture as unavailable.
    """

    text = str(raw or "").strip().rstrip("/")
    if not text:
        return ""
    try:
        parsed = urllib.parse.urlsplit(text)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    if port is not None and not (0 < port <= 65535):
        return ""
    return text


@dataclass
class GlobalConfig:
    authorized_id: int
    deployment_profile: str = "personal"
    organization_id: str | None = None
    base_logs_dir: Path | None = None
    base_media_dir: Path | None = None
    instance_id: str = "HASHI"
    display_name: str = "HASHI Instance"
    ui_language: str = "en"
    timezone: str | None = None
    api_host: str = "127.0.0.1"
    remote_port: int = DEFAULT_HASHI_REMOTE_PORT
    project_root: Path = None
    bridge_home: Path = None
    config_path: Path = None
    secrets_path: Path = None
    # Functions-only scheduling; every Worker still performs full Core admission.
    startup_agent_concurrency: int = 8
    workbench_port: int = DEFAULT_WORKBENCH_PORT
    # Base URL of the Workbench front-end Node service. It, not this
    # Backend API, serves the page-capture route Blackboard screenshots go
    # through, so the endpoint registry publishes it under its own name.
    workbench_frontend_url: str = ""
    api_gateway_port: int = DEFAULT_API_GATEWAY_PORT
    claude_cmd: str = "claude"
    codex_cmd: str = "codex"
    agy_cmd: str = "agy"
    agy_launch_mode: str = "direct"
    grok_cmd: str = "grok"
    dsh_cmd: str = "dsh"
    gh_copilot_cmd: str = "gh copilot"
    hermes_home: str | None = None
    openrouter_url: str = "https://openrouter.ai/api/v1/chat/completions"
    # Minimal network-outage auto-resume: after a turn dies on a connection or
    # timeout error, probe connectivity and then nudge the Agent to re-check.
    network_auto_resume: bool = True
    her_providers: dict[str, Any] = field(default_factory=dict)
    permission_service: dict[str, Any] | None = None
    permission_frontend: dict[str, Any] | None = None
    enterprise_auth_providers: list[dict[str, Any]] = field(default_factory=list)
    enterprise_database_url: str | None = None
    enterprise_scheduler_lease_enabled: bool = False
    enterprise_scheduler_lease_backend: str = "db"
    enterprise_scheduler_lease_name: str = "superloop-scheduler"
    enterprise_scheduler_lease_holder: str | None = None
    enterprise_scheduler_lease_ttl_seconds: int = 60
    enterprise_scheduler_lease_kubernetes_namespace: str | None = None
    enterprise_scheduler_lease_kubernetes_in_cluster: bool = True
    enterprise_scheduler_lease_kubeconfig_path: str | None = None
    enterprise_scheduler_lease_pool_enabled: bool = False
    enterprise_scheduler_lease_pool_min_size: int = 1
    enterprise_scheduler_lease_pool_max_size: int = 4
    wiki_provider: dict[str, Any] = field(default_factory=dict)
    central_memory: dict[str, Any] = field(default_factory=dict)
    canonical_audit: dict[str, Any] = field(default_factory=dict)
    fingerprint: FingerprintPolicy = field(default_factory=FingerprintPolicy)
    # The qualified persistent Session/attachment contract is standard for a
    # personal instance.  An explicit false remains an operator opt-out.
    # Media is available by default; qualified targets and user permissions
    # still determine which input/output path can actually run.
    persistent_session_v1: bool = True
    native_audio_chat_v1: bool = True
    desktop_enabled: bool = True
    live_voice_v1: bool = True
    native_audio_retention_seconds: int | str = 3600
    # Stable PAO owner scope.  Telegram account replacement must not fork the
    # same person's Sessions, Workzones, or owner-scoped preferences.
    owner_scope_id: str | None = None
    # Scheduler policy is free-form here so the operating manual can document
    # ``scheduler.self_heartbeat_cancel: normal | restricted`` without a
    # schema bump; the deletion path validates the value it reads.
    scheduler: dict[str, Any] = field(default_factory=dict)

@dataclass
class AgentConfig:
    """Concrete one-backend adapter configuration built by Flex runtime."""

    name: str
    engine: str
    workspace_dir: Path
    system_md: Path
    model: str
    is_active: bool
    access_scope: str = "project"
    extra: dict[str, Any] = None
    project_root: Path = field(default=None, repr=False)

    def resolve_access_root(self) -> Path:
        return resolve_access_root(self.access_scope, self.workspace_dir, self.project_root)

    @property
    def agent_md(self) -> Path:
        """Canonical PCM path; ``system_md`` is a runtime compatibility alias."""

        return canonical_agent_md(self.workspace_dir)

@dataclass
class FlexibleAgentConfig:
    name: str
    workspace_dir: Path
    system_md: Path
    telegram_token_key: str
    allowed_backends: list[dict[str, Any]]
    active_backend: str
    is_active: bool = True
    type: str = "flex"
    default_mode: str = DEFAULT_AGENT_MODE
    access_scope: str = "project"
    extra: dict[str, Any] = None
    project_root: Path = field(default=None, repr=False)
    telegram_mirror_policy: str = TELEGRAM_MIRROR_INHERIT
    permission_settings: Any = field(default=None, repr=False)
    permission_settings_present: bool = field(default=False, repr=False)
    permission_settings_conflict: bool = field(default=False, repr=False)

    def resolve_access_root(self) -> Path:
        return resolve_access_root(self.access_scope, self.workspace_dir, self.project_root)

    @property
    def agent_md(self) -> Path:
        """Canonical PCM path; ``system_md`` is a runtime compatibility alias."""

        return canonical_agent_md(self.workspace_dir)

def _is_pure_shadow_agent(active_backend: Any, allowed_backends: Any) -> bool:
    """Return True when an agent is configured solely with the shadow relay backend."""
    if str(active_backend or "").strip().lower() != "shadow":
        return False
    if not isinstance(allowed_backends, list) or not allowed_backends:
        return False
    for entry in allowed_backends:
        if isinstance(entry, dict):
            engine = str(entry.get("engine") or "").strip().lower()
        else:
            engine = str(entry or "").strip().lower()
        if engine != "shadow":
            return False
    return True


class ConfigManager:
    def __init__(self, config_path: Path, secrets_path: Path, bridge_home: Path | None = None, *, code_root: Path | None = None):
        module_path = Path(__file__).resolve()
        generation_root = os.environ.get("HASHI_FUNCTION_GENERATION_ROOT")
        source_root = os.environ.get("HASHI_SOURCE_ROOT")
        if code_root is None and generation_root and source_root and module_path.is_relative_to(Path(generation_root).resolve()):
            code_root = Path(source_root).resolve()
        self.code_root = code_root or module_path.parent.parent
        self.config_path = config_path
        self.secrets_path = secrets_path
        self.bridge_home = bridge_home or config_path.parent
        # Agents skipped by the last ``load()`` because their own document
        # could not be read or validated.  The startup surfaces report them;
        # they never abort every other Agent's startup.  Isolation is keyed by
        # row position, never by name: a row without a usable name must not be
        # able to shadow a healthy Agent that shares its placeholder.
        self.isolated_agents: list[tuple[str, str]] = []
        self.isolated_rows: set[int] = set()

    def _isolate_agent(self, index: int, row: object, reason: str) -> None:
        """Record one Agent row's blocking defect and let the others start.

        The reported label falls back to the row position when the row has no
        usable name, so a bad row can never be reported under - and therefore
        never hide - a healthy Agent's name.
        """

        raw_name = row.get("name") if isinstance(row, dict) else None
        label = (
            raw_name
            if isinstance(raw_name, str) and raw_name.strip()
            else f"agents[{index}]"
        )
        self.isolated_rows.add(int(index))
        self.isolated_agents.append((label, str(reason)))
        config_logger.error(
            "Agent '%s' was isolated during startup: %s", label, reason
        )

    def _migrate_legacy_fixed_agents(self, raw_cfg: dict) -> list[str]:
        """Convert explicit legacy fixed rows to the sole Flex runtime shape.

        The migration is deliberately limited to explicit ``type: fixed`` rows.
        Missing types remain invalid so a typo can never select a runtime by
        accident. Session-capable CLI backends retain their old conversational
        behavior through Flex's supported ``default_mode: fixed`` contract.
        """

        migrated_names: list[str] = []
        for index, original in enumerate(raw_cfg.get("agents", [])):
            if not isinstance(original, dict) or original.get("type") != "fixed":
                continue
            if not original.get("is_active", True):
                # A disabled Agent cannot start, so its retired row must not
                # be able to raise and take the enabled Agents down with it.
                continue
            row = dict(original)
            name = str(row.get("name") or f"agent-{index}")
            engine = _backend_registry().canonical_backend_engine(
                row.pop("engine", None)
            )
            if not engine:
                # The defect belongs to this retired row alone: report it and
                # start the healthy Agents instead of rejecting the instance.
                self._isolate_agent(
                    index,
                    row,
                    "agent_config_invalid: Agent "
                    f"'{name}' uses legacy type='fixed' but has no engine to migrate.",
                )
                continue
            if reason := _backend_registry().removed_backend_reason(engine):
                self._isolate_agent(index, row, f"agent_config_invalid: {reason}")
                continue
            model = row.pop("model", "default")
            row.pop("resume_policy", None)
            row["type"] = "flex"
            row.setdefault("telegram_token_key", name)
            row["active_backend"] = engine
            if not row.get("allowed_backends"):
                backend = {"engine": engine}
                if model and model != "default":
                    backend["model"] = model
                row["allowed_backends"] = [backend]
            row["default_mode"] = (
                "fixed" if engine in SESSION_MODE_BACKENDS else "flex"
            )
            raw_cfg["agents"][index] = row
            migrated_names.append(name)
            config_logger.warning(
                "Migrated retired type='fixed' agent '%s' to Flex runtime "
                "(backend=%s, default_mode=%s).",
                name,
                engine,
                row["default_mode"],
            )
        return migrated_names

    def _persist_legacy_fixed_migration(self, raw_cfg: dict) -> None:
        """Atomically persist the one-time config migration with a local backup."""

        backup_path = self.config_path.with_name(
            self.config_path.name + LEGACY_FIXED_CONFIG_BACKUP_SUFFIX
        )
        if not backup_path.exists():
            backup_path.write_bytes(self.config_path.read_bytes())
        write_config_json(self.config_path, raw_cfg)

    def _validate_pcm_migration_preconditions(self, raw_cfg: dict) -> None:
        """Validate configuration before any one-time PCM write.

        Defects confined to one Agent are isolated (see
        ``_validate_active_agent_row``) so a single bad row cannot abort the
        healthy Agents; global configuration and shared writes stay fatal.
        """

        g_raw = raw_cfg.get("global")
        if not isinstance(g_raw, dict):
            raise ValueError("global configuration must be an object")
        profile_ctx = parse_profile_context(g_raw)
        validate_profile_context(profile_ctx)
        if "claw_providers" in g_raw:
            raise ValueError(
                "global.claw_providers has been removed; rename the active provider "
                "configuration to global.her_providers."
            )
        agents = raw_cfg.get("agents", [])
        if not isinstance(agents, list):
            raise ValueError("agents configuration must be a list")
        configured_audit = g_raw.get("canonical_audit") or {}
        configured_audit_root = (
            configured_audit.get("root")
            if isinstance(configured_audit, dict)
            else None
        )
        audit_root = (
            resolve_path_value(
                configured_audit_root,
                config_dir=self.config_path.parent,
                bridge_home=self.bridge_home,
            ).resolve(strict=False)
            if configured_audit_root
            else (self.bridge_home / "state" / "canonical_audit").resolve(
                strict=False
            )
        )
        for index, row in enumerate(agents):
            if not isinstance(row, dict):
                raise ValueError(f"Agent row {index} must be an object.")
            if not row.get("is_active", True):
                # A disabled Agent cannot start, so its configuration must not
                # be able to reject startup for the enabled ones.
                continue
            raw_name = row.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                # A row whose name is missing (or not a usable string) cannot be
                # built or looked up: isolate it by row position, so it can never
                # shadow a healthy Agent that shares its placeholder.
                self._isolate_agent(
                    index,
                    row,
                    f"agent_config_invalid: Agent row {index} has no usable name "
                    f"({type(raw_name).__name__}).",
                )
                continue
            name = str(raw_name)
            if index in self.isolated_rows:
                # Already isolated by the legacy fixed migration above.
                continue
            try:
                workspace = self._validate_active_agent_row(name, row)
            except ValueError as exc:
                # A defect confined to this Agent is reported and skipped: one
                # bad row must never take the healthy Agents down with it.
                self._isolate_agent(index, row, f"agent_config_invalid: {exc}")
                continue
            try:
                audit_root.relative_to(workspace)
            except ValueError:
                pass
            else:
                # ``global.canonical_audit.root`` belongs to the whole instance,
                # so a misplaced audit root still fails startup for everyone.
                raise ValueError(
                    "global.canonical_audit.root must be outside every mutable "
                    f"Agent workspace; it is inside Agent '{name}'."
                )

    def _validate_active_agent_row(self, name: str, row: dict) -> Path:
        """Validate one enabled Agent's own row and return its workspace.

        Raises ``ValueError`` for defects that belong to this Agent alone; the
        caller isolates it and keeps loading the healthy ones.  Constraints
        that belong to the whole instance are checked outside this method.
        """

        project_lifecycle_identity(name, row, row.get("extra"))
        agent_type = row.get("type")
        if agent_type is None:
            raise ValueError(
                f"Agent '{name}' has no explicit type. Set type='flex' for active agents; "
                "legacy fixed runtime no longer accepts accidental fallback."
            )
        if not isinstance(agent_type, str) or agent_type not in {"flex", "limited"}:
            # Check the value's type before testing membership: a list or object
            # raises TypeError there, which would escape the per-Agent isolation.
            raise ValueError(
                f"Agent '{name}' has unsupported type '{agent_type}'. Expected 'flex' or 'limited'."
            )
        if not row.get("workspace_dir"):
            raise ValueError(f"Agent '{name}' has no workspace_dir.")
        workspace = resolve_path_value(
            row["workspace_dir"],
            config_dir=self.config_path.parent,
            bridge_home=self.bridge_home,
        ).resolve(strict=False)
        registry = _backend_registry()
        allowed = registry.normalize_allowed_backends(row.get("allowed_backends"))
        active = registry.migrate_provider_only_active_backend(
            row.get("active_backend"), allowed
        )
        if active not in {item.get("engine") for item in allowed}:
            raise ValueError(
                f"Agent '{name}' active_backend '{active}' is not allowed."
            )
        configured_default = row.get("default_mode")
        default_mode = (
            str(configured_default).strip().lower()
            if configured_default
            else default_agent_mode_for_backend(active)
        )
        if default_mode not in SUPPORTED_AGENT_MODES:
            raise ValueError(
                f"Agent '{name}' has unsupported default_mode '{default_mode}'."
            )
        if default_mode == "fixed" and active not in SESSION_MODE_BACKENDS:
            raise ValueError(
                f"Agent '{name}' requests fixed mode with stateless backend '{active}'."
            )
        return workspace

    def _write_config_atomic(self, raw_cfg: dict, *, label: str) -> None:
        # Keep the compatibility method name for migration tests and callers;
        # encoding, locking, revision checks and publication have one owner.
        del label
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        write_config_json(self.config_path, raw_cfg)

    def _migrate_pcm_agents(self, raw_cfg: dict) -> list[str]:
        """Validate and atomically migrate every configured Agent to ``agent.md``.

        All source documents are converted in memory before the first write.
        Files already written are restored if any later filesystem or config
        operation fails, so a rejected migration cannot leave mixed authority.
        """

        config_dir = self.config_path.parent
        staged: list[tuple[int, dict, str, Path, str]] = []
        legacy_pending: list[tuple[str, dict]] = []
        migrated_names: list[str] = []

        for index, original in enumerate(raw_cfg.get("agents", [])):
            if not isinstance(original, dict):
                raise ValueError(f"Agent row {index} must be an object.")
            if not original.get("is_active", True):
                continue
            name = str(original.get("name") or f"agent-{index}")
            if index in self.isolated_rows:
                # An isolated Agent's document must not be migrated either.
                continue
            if _is_pure_shadow_agent(
                original.get("active_backend"),
                original.get("allowed_backends"),
            ):
                continue
            workspace_raw = original.get("workspace_dir")
            if not workspace_raw:
                raise ValueError(f"Agent '{name}' has no workspace_dir.")
            workspace = resolve_path_value(
                workspace_raw,
                config_dir=config_dir,
                bridge_home=self.bridge_home,
            )
            target = canonical_agent_md(workspace)
            legacy_raw = original.get("system_md")
            source = (
                resolve_path_value(
                    legacy_raw,
                    config_dir=config_dir,
                    bridge_home=self.bridge_home,
                )
                if legacy_raw
                else target
            )

            try:
                raw_bytes = source.read_bytes()
            except OSError as exc:
                self._isolate_agent(
                    index, original, f"pcm_migration_source_unreadable: {exc}"
                )
                continue
            try:
                source_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                self._isolate_agent(index, original, f"pcm_invalid_utf8: {exc}")
                continue

            if legacy_raw is None:
                # The migration flag is the retired config field itself. Once
                # it is gone, malformed canonical PCM is isolated instead of
                # being normalised, so one broken Agent cannot abort the load.
                try:
                    load_pcm_document(target, workspace_dir=workspace)
                except PCMValidationError as exc:
                    self._isolate_agent(index, original, f"{exc.code}: {exc}")
                    continue
                # A canonical document that already validates is authoritative
                # exactly as written: startup never repairs its trailing
                # newline, so a read-only file cannot fail a good Agent.
                converted = source_text
            else:
                converted = convert_legacy_pcm_text(source_text)
            if target.exists() and source.resolve(strict=False) != target.resolve(strict=False):
                try:
                    existing = target.read_text(encoding="utf-8")
                    load_pcm_document(target, workspace_dir=workspace)
                except (OSError, UnicodeDecodeError) as exc:
                    self._isolate_agent(
                        index, original, f"pcm_migration_target_unreadable: {exc}"
                    )
                    continue
                except PCMValidationError as exc:
                    self._isolate_agent(
                        index, original, f"pcm_migration_target_invalid: {exc}"
                    )
                    continue
                if existing.rstrip("\n") != converted.rstrip("\n"):
                    # Both documents stay on disk untouched: choosing between
                    # them is a human decision, so only this Agent is isolated.
                    self._isolate_agent(
                        index,
                        original,
                        "pcm_migration_conflict: Agent "
                        f"'{name}' legacy source conflicts with canonical agent.md",
                    )
                    continue

            # Validates the converted target and its required blocks now.
            try:
                parse_pcm_text(converted, path=target)
            except PCMValidationError as exc:
                self._isolate_agent(index, original, f"{exc.code}: {exc}")
                continue
            needs_write = not target.exists() or target.read_bytes() != converted.encode("utf-8")
            if needs_write:
                staged.append((index, original, name, target, converted))
            if legacy_raw is not None:
                # The retired field is dropped only once the document is
                # written, so a failed write keeps the legacy source declared.
                legacy_pending.append((name, original))

        # A pending legacy migration still has to retire its config field
        # even when the canonical document is already byte-identical.
        config_changed = bool(legacy_pending)
        if not staged and not config_changed:
            return []

        backup_path = self.config_path.with_name(
            self.config_path.name + LEGACY_PCM_CONFIG_BACKUP_SUFFIX
        )
        original_config = self.config_path.read_bytes()
        originals: dict[Path, tuple[bool, bytes, int]] = {}
        written: list[str] = []
        try:
            if not backup_path.exists():
                backup_path.write_bytes(original_config)
            for index, original, name, target, converted in staged:
                existed = target.exists()
                originals[target] = (
                    existed,
                    target.read_bytes() if existed else b"",
                    target.stat().st_mode if existed else 0,
                )
                try:
                    atomic_write_pcm(target, converted)
                except OSError as exc:
                    # One Agent's unwritable document keeps its file and is
                    # isolated; the remaining Agents still migrate.
                    originals.pop(target, None)
                    self._isolate_agent(
                        index, original, f"pcm_migration_write_failed: {exc}"
                    )
                    continue
                written.append(name)
            # A legacy row whose document was already byte-identical needs no
            # write, but its retired field is still retired.
            unwritten = {
                name for _index, _original, name, _target, _converted in staged
            }
            for name, original in legacy_pending:
                if name in unwritten and name not in written:
                    continue
                original.pop("system_md", None)
                migrated_names.append(name)
            if written or migrated_names:
                self._write_config_atomic(raw_cfg, label="pcm-migration")
        except ConfigDurabilityError:
            # The configuration replacement is already committed.  Retaining
            # the matching PCM files is the only non-destructive outcome.
            raise
        except Exception:
            for target, (existed, content, mode) in reversed(list(originals.items())):
                if existed:
                    target.write_bytes(content)
                    os.chmod(target, mode)
                else:
                    target.unlink(missing_ok=True)
            raise

        for name in written:
            if name not in migrated_names:
                migrated_names.append(name)
        return migrated_names

    def load(
        self,
        *,
        bootstrap_local_api_credential: bool = False,
    ) -> tuple[GlobalConfig, list[FlexibleAgentConfig], dict]:
        """Load configuration, with credential maintenance only by explicit owner.

        Function Workers and ordinary readers must remain side-effect free.
        The shared Function bootstrap opts in once before any Workers start.
        """
        raw_cfg = read_config_json(self.config_path)
        self.isolated_agents = []
        self.isolated_rows = set()

        migrated_fixed_agents = self._migrate_legacy_fixed_agents(raw_cfg)
        self._validate_pcm_migration_preconditions(raw_cfg)
        migrated_pcm_agents = self._migrate_pcm_agents(raw_cfg)
        if migrated_pcm_agents:
            config_logger.warning(
                "Migrated HASHI PCM for configured Agent(s): %s",
                ", ".join(migrated_pcm_agents),
            )
        elif migrated_fixed_agents:
            self._persist_legacy_fixed_migration(raw_cfg)

        secrets = read_config_json(self.secrets_path)

        g_raw = raw_cfg["global"]
        profile_ctx = parse_profile_context(g_raw)
        validate_profile_context(profile_ctx)
        config_dir = self.config_path.parent
        code_root = self.code_root
        bridge_home = self.bridge_home

        # ``telegram_owner_id`` is the canonical Telegram actor when present.
        # Older installs fall back to the private onboarding value and then the
        # legacy global field.  ``owner_scope_id`` deliberately remains stable
        # when the Telegram account changes so the same human keeps one PAO
        # Session/Workzone/preference scope.
        _auth_id = resolve_telegram_owner_id(g_raw, secrets) or 0
        _owner_scope_id = resolve_owner_scope_id(g_raw, _auth_id)

        startup_agent_concurrency = g_raw.get("startup_agent_concurrency", 8)
        if type(startup_agent_concurrency) is not int or not 1 <= startup_agent_concurrency <= 16:
            raise ValueError("global.startup_agent_concurrency must be an integer from 1 to 16")
        workbench_port = int(g_raw.get("workbench_port", DEFAULT_WORKBENCH_PORT))
        workbench_frontend_url = normalize_workbench_frontend_url(
            g_raw.get("workbench_frontend_url")
        )
        api_gateway_port = int(g_raw.get("api_gateway_port", workbench_port + 1))
        enterprise_database_url = (
            os.environ.get("HASHI_ENTERPRISE_DATABASE_URL")
            or g_raw.get("enterprise_database_url")
            or None
        )
        enterprise_scheduler_lease_enabled = _truthy(
            os.environ.get(
                "HASHI_ENTERPRISE_SCHEDULER_LEASE_ENABLED",
                g_raw.get("enterprise_scheduler_lease_enabled", False),
            )
        )
        enterprise_scheduler_lease_backend = str(
            os.environ.get(
                "HASHI_ENTERPRISE_SCHEDULER_LEASE_BACKEND",
                g_raw.get("enterprise_scheduler_lease_backend", "db"),
            )
            or "db"
        ).strip().lower()
        enterprise_scheduler_lease_name = str(
            os.environ.get(
                "HASHI_ENTERPRISE_SCHEDULER_LEASE_NAME",
                g_raw.get("enterprise_scheduler_lease_name", "superloop-scheduler"),
            )
            or "superloop-scheduler"
        )
        enterprise_scheduler_lease_holder = (
            os.environ.get("HASHI_ENTERPRISE_SCHEDULER_LEASE_HOLDER")
            or g_raw.get("enterprise_scheduler_lease_holder")
            or None
        )
        enterprise_scheduler_lease_ttl_seconds = max(
            1,
            int(
                os.environ.get(
                    "HASHI_ENTERPRISE_SCHEDULER_LEASE_TTL_SECONDS",
                    g_raw.get("enterprise_scheduler_lease_ttl_seconds", 60),
                )
                or 60
            ),
        )
        enterprise_scheduler_lease_kubernetes_namespace = (
            os.environ.get("HASHI_ENTERPRISE_SCHEDULER_LEASE_K8S_NAMESPACE")
            or os.environ.get("POD_NAMESPACE")
            or g_raw.get("enterprise_scheduler_lease_kubernetes_namespace")
            or None
        )
        enterprise_scheduler_lease_kubernetes_in_cluster = _truthy(
            os.environ.get(
                "HASHI_ENTERPRISE_SCHEDULER_LEASE_K8S_IN_CLUSTER",
                g_raw.get("enterprise_scheduler_lease_kubernetes_in_cluster", True),
            )
        )
        enterprise_scheduler_lease_kubeconfig_path = (
            os.environ.get("HASHI_ENTERPRISE_SCHEDULER_LEASE_KUBECONFIG")
            or g_raw.get("enterprise_scheduler_lease_kubeconfig_path")
            or None
        )
        enterprise_scheduler_lease_pool_enabled = _truthy(
            os.environ.get(
                "HASHI_ENTERPRISE_SCHEDULER_LEASE_POOL_ENABLED",
                g_raw.get("enterprise_scheduler_lease_pool_enabled", False),
            )
        )
        enterprise_scheduler_lease_pool_min_size = max(
            1,
            int(
                os.environ.get(
                    "HASHI_ENTERPRISE_SCHEDULER_LEASE_POOL_MIN_SIZE",
                    g_raw.get("enterprise_scheduler_lease_pool_min_size", 1),
                )
                or 1
            ),
        )
        enterprise_scheduler_lease_pool_max_size = max(
            enterprise_scheduler_lease_pool_min_size,
            int(
                os.environ.get(
                    "HASHI_ENTERPRISE_SCHEDULER_LEASE_POOL_MAX_SIZE",
                    g_raw.get("enterprise_scheduler_lease_pool_max_size", 4),
                )
                or 4
            ),
        )

        if "claw_providers" in g_raw:
            raise ValueError(
                "global.claw_providers has been removed; rename the active provider "
                "configuration to global.her_providers."
            )

        canonical_audit_config = dict(g_raw.get("canonical_audit") or {})
        if canonical_audit_config.get("root"):
            canonical_audit_config["root"] = str(
                resolve_path_value(
                    canonical_audit_config["root"],
                    config_dir=config_dir,
                    bridge_home=bridge_home,
                )
            )

        configured_timezone = str(g_raw.get("timezone") or "").strip()
        if configured_timezone:
            configured_timezone = canonical_timezone_name(configured_timezone)

        global_cfg = GlobalConfig(
            authorized_id=_auth_id,
            owner_scope_id=_owner_scope_id,
            deployment_profile=profile_ctx.profile.value,
            organization_id=profile_ctx.organization_id,
            base_logs_dir=resolve_path_value(
                g_raw.get("base_logs_dir", "logs"),
                config_dir=config_dir,
                bridge_home=bridge_home,
            ) or (bridge_home / "logs"),
            base_media_dir=resolve_path_value(
                g_raw.get("base_media_dir", "media"),
                config_dir=config_dir,
                bridge_home=bridge_home,
            ) or (bridge_home / "media"),
            instance_id=g_raw.get("instance_id", "HASHI"),
            display_name=g_raw.get("display_name", "HASHI Instance"),
            ui_language=str(g_raw.get("ui_language", "en") or "en"),
            timezone=configured_timezone or None,
            api_host=g_raw.get("api_host", "127.0.0.1"),
            remote_port=int(g_raw.get("remote_port", DEFAULT_HASHI_REMOTE_PORT)),
            project_root=code_root,
            bridge_home=bridge_home,
            config_path=self.config_path,
            secrets_path=self.secrets_path,
            startup_agent_concurrency=startup_agent_concurrency,
            workbench_port=workbench_port,
            api_gateway_port=api_gateway_port,
            workbench_frontend_url=workbench_frontend_url,
            claude_cmd=resolve_command_value(
                g_raw.get("claude_cmd", "claude"),
                config_dir=config_dir,
                bridge_home=bridge_home,
            ),
            codex_cmd=resolve_command_value(
                g_raw.get("codex_cmd", "codex"),
                config_dir=config_dir,
                bridge_home=bridge_home,
            ),
            grok_cmd=resolve_command_value(
                g_raw.get("grok_cmd", "grok"),
                config_dir=config_dir,
                bridge_home=bridge_home,
            ),
            dsh_cmd=resolve_command_value(
                resolve_dsh_executable(g_raw.get("dsh_cmd")),
                config_dir=config_dir,
                bridge_home=bridge_home,
            ),
            agy_cmd=resolve_command_value(
                resolve_agy_executable(g_raw.get("agy_cmd")),
                config_dir=config_dir,
                bridge_home=bridge_home,
            ),
            agy_launch_mode=g_raw.get("agy_launch_mode", "direct"),
            gh_copilot_cmd=resolve_command_value(
                g_raw.get("gh_copilot_cmd", "gh copilot"),
                config_dir=config_dir,
                bridge_home=bridge_home,
            ),
            hermes_home=g_raw.get("hermes_home"),
            openrouter_url=g_raw.get("openrouter_url", "https://openrouter.ai/api/v1/chat/completions"),
            network_auto_resume=_truthy(g_raw.get("network_auto_resume", True)),
            her_providers=dict(g_raw.get("her_providers") or {}),
            permission_service=g_raw.get("permission_service"),
            permission_frontend=g_raw.get("permission_frontend"),
            enterprise_auth_providers=list(g_raw.get("enterprise_auth_providers") or []),
            enterprise_database_url=enterprise_database_url,
            enterprise_scheduler_lease_enabled=enterprise_scheduler_lease_enabled,
            enterprise_scheduler_lease_backend=enterprise_scheduler_lease_backend,
            enterprise_scheduler_lease_name=enterprise_scheduler_lease_name,
            enterprise_scheduler_lease_holder=enterprise_scheduler_lease_holder,
            enterprise_scheduler_lease_ttl_seconds=enterprise_scheduler_lease_ttl_seconds,
            enterprise_scheduler_lease_kubernetes_namespace=enterprise_scheduler_lease_kubernetes_namespace,
            enterprise_scheduler_lease_kubernetes_in_cluster=enterprise_scheduler_lease_kubernetes_in_cluster,
            enterprise_scheduler_lease_kubeconfig_path=enterprise_scheduler_lease_kubeconfig_path,
            enterprise_scheduler_lease_pool_enabled=enterprise_scheduler_lease_pool_enabled,
            enterprise_scheduler_lease_pool_min_size=enterprise_scheduler_lease_pool_min_size,
            enterprise_scheduler_lease_pool_max_size=enterprise_scheduler_lease_pool_max_size,
            wiki_provider=dict(g_raw.get("wiki_provider") or {}),
            central_memory=dict(g_raw.get("central_memory") or {}),
            scheduler=dict(g_raw.get("scheduler") or {}),
            canonical_audit=canonical_audit_config,
            fingerprint=FingerprintPolicy.from_mapping(g_raw.get("fingerprint", {})),
            persistent_session_v1=_truthy(
                g_raw.get("persistent_session_v1", True)
            ),
            desktop_enabled=_truthy(g_raw.get("desktop_enabled", True)),
            native_audio_chat_v1=_truthy(
                g_raw.get("native_audio_chat_v1", True)
            ),
            live_voice_v1=_truthy(g_raw.get("live_voice_v1", True)),
            native_audio_retention_seconds=g_raw.get(
                "native_audio_retention_seconds", 3600
            ),
        )

        agents = []
        for index, agent_raw in enumerate(raw_cfg.get("agents", [])):
            if not agent_raw.get("is_active", True):
                continue
            if index in self.isolated_rows:
                # Isolated rows never reach a Worker, whatever their shape.
                continue

            a_raw = dict(agent_raw)
            agent_type = a_raw.pop("type", None)
            if agent_type is None:
                raise ValueError(
                    "Agent '%s' has no explicit type. Set type='flex' for active agents; "
                    "legacy fixed runtime no longer accepts accidental fallback."
                    % a_raw.get("name", "<unnamed>")
                )
            if agent_type not in {"flex", "limited"}:
                raise ValueError(
                    "Agent '%s' has unsupported type '%s'. Expected 'flex' or 'limited'."
                    % (a_raw.get("name", "<unnamed>"), agent_type)
                )
            name = a_raw.pop("name")
            workspace_dir = resolve_path_value(
                a_raw.pop("workspace_dir"),
                config_dir=config_dir,
                bridge_home=bridge_home,
            )
            # ``system_md`` is retired from persisted configuration.  Keep the
            # attribute as an internal compatibility alias while adapters move
            # to the canonical lower-case PCM path.
            a_raw.pop("system_md", None)
            system_md = canonical_agent_md(workspace_dir)
            telegram_token_key = resolve_telegram_token_key(
                a_raw.pop("telegram_token_key", None), name
            )
            registry = _backend_registry()
            allowed_backends = registry.normalize_allowed_backends(
                a_raw.pop("allowed_backends")
            )
            active_backend = registry.migrate_provider_only_active_backend(
                a_raw.pop("active_backend"), allowed_backends
            )
            if not _is_pure_shadow_agent(active_backend, allowed_backends):
                try:
                    load_pcm_document(system_md, workspace_dir=workspace_dir)
                except PCMValidationError as exc:
                    self._isolate_agent(index, agent_raw, f"{exc.code}: {exc}")
                    continue
            is_active = a_raw.pop("is_active", True)
            configured_default = a_raw.pop("default_mode", None)
            default_mode = (
                str(configured_default).strip().lower()
                if configured_default
                else default_agent_mode_for_backend(active_backend)
            )
            if default_mode not in SUPPORTED_AGENT_MODES:
                raise ValueError(
                    f"Agent '{name}' has unsupported default_mode '{default_mode}'. "
                    "Expected 'flex' or 'fixed'."
                )
            if default_mode == "fixed" and active_backend not in SESSION_MODE_BACKENDS:
                raise ValueError(
                    f"Agent '{name}' requests default_mode='fixed' with stateless backend "
                    f"'{active_backend}'. Use default_mode='flex'."
                )
            access_scope = a_raw.pop("access_scope", "project")
            if access_scope not in VALID_ACCESS_SCOPES:
                config_logger.warning(
                    f"Agent '{name}': invalid access_scope '{access_scope}', defaulting to 'workspace'"
                )
                access_scope = "workspace"

            telegram_mirror_policy = normalize_telegram_mirror_policy(
                a_raw.pop("telegram_mirror_policy", TELEGRAM_MIRROR_INHERIT)
            )

            permission_settings_present = "permission_settings" in a_raw
            permission_settings = a_raw.pop("permission_settings", None)
            permission_settings_conflict = False
            extra = a_raw.pop("extra", None) or a_raw or None
            if isinstance(extra, dict) and "permission_settings" in extra:
                extra = dict(extra)
                nested_settings = extra.pop("permission_settings")
                if permission_settings_present:
                    permission_settings_conflict = True
                else:
                    permission_settings_present = True
                    permission_settings = nested_settings
                extra = extra or None
            extra = project_lifecycle_identity(name, a_raw, extra)
            cfg = FlexibleAgentConfig(
                name=name, workspace_dir=workspace_dir, system_md=system_md,
                telegram_token_key=telegram_token_key, allowed_backends=allowed_backends,
                active_backend=active_backend, is_active=is_active, type=agent_type,
                default_mode=default_mode, access_scope=access_scope, extra=extra,
                project_root=code_root,
                telegram_mirror_policy=telegram_mirror_policy,
                permission_settings=permission_settings,
                permission_settings_present=permission_settings_present,
                permission_settings_conflict=permission_settings_conflict,
            )
            agents.append(cfg)

        if bootstrap_local_api_credential:
            from orchestrator.workbench_auth import ensure_local_api_credential
            secrets = ensure_local_api_credential(
                secrets,
                profile=profile_ctx.profile.value,
                # The instance this runtime serves, so Remote is looked up in
                # the instance directory even when the legacy layout keeps
                # secrets.json elsewhere.
                instance_root=bridge_home,
                instance_id=getattr(global_cfg, "instance_id", None),
            )
        return global_cfg, agents, secrets
# HASHI-Fingerprint: hfp_0c64bda3dc654ffabe8cf0faabcaf9fb
