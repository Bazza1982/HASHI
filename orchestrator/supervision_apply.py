"""Apply a Supervision configuration overlay to the runtime configuration entries.

A dispatch section is written through the entry the runtime itself reads, never
into a Supervision-owned copy:

* ``model``         -> the Agent row in ``agents.json`` (``model``, ``default_model``,
  ``effort``, and the active backend row's ``model``);
* ``agent.prompt``  -> the ``[sys]`` block of the Agent's canonical PCM document
  (revision checked through ``orchestrator.pcm.update_pcm_text``);
* ``agent.skills``  -> the Agent's own ``skill_state.json`` disabled set, the same
  document ``SkillManager.is_skill_enabled`` reads;
* ``compute_voice`` -> the Agent's ``voice_state.json`` provider/voice name, the
  same document ``VoiceManager.explicit_selection`` reads;
* ``credentials``   -> the provider API key in ``secrets.json``.

Every write carries the document revision it read (compare-and-swap through
``orchestrator.config_json``). ``apply`` returns an undo callable; the caller
runs it when a later section fails or when the Supervision record cannot be
published, so a dispatch either takes effect or leaves nothing behind.

The module owns no switch, no scheduler and no state of its own.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from orchestrator.config_json import (
    ConfigConflictError,
    ConfigDocument,
    ConfigList,
    read_config_json,
    read_managed_json,
    write_config_json,
)


class OverlayError(Exception):
    """A section could not be applied to the runtime configuration."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _snapshot(document: Mapping[str, Any] | ConfigList) -> dict[str, Any]:
    """A plain deep copy is what a rollback publishes again."""

    return json.loads(json.dumps(document))


class OverlayApplication:
    """Write a validated dispatch into the runtime configuration entries."""

    def __init__(
        self,
        *,
        bridge_home: str | Path,
        agents_path: str | Path | None = None,
        secrets_path: str | Path | None = None,
        instance_id: str = "",
    ) -> None:
        self.bridge_home = Path(bridge_home)
        self.agents_path = Path(agents_path or self.bridge_home / "agents.json")
        self.secrets_path = Path(secrets_path or self.bridge_home / "secrets.json")
        self.instance_id = str(instance_id or "")

    # -- entry ------------------------------------------------------------
    def apply(self, changes: Mapping[str, Mapping[str, Any]]) -> Callable[[], None]:
        """Apply every section, or restore whatever was already written."""

        undo: list[Callable[[], None]] = []
        try:
            for section, handler in (
                ("credentials", self._apply_credentials),
                ("model", self._apply_model),
                ("agent", self._apply_agent),
                ("compute_voice", self._apply_compute_voice),
            ):
                fields = changes.get(section)
                if isinstance(fields, Mapping) and fields:
                    handler(dict(fields), undo)
        except BaseException:
            _run_undo(undo)
            raise
        return lambda: _run_undo(undo)

    # -- agents.json ------------------------------------------------------
    def _agents(self) -> ConfigDocument:
        try:
            document = read_config_json(self.agents_path)
        except FileNotFoundError as exc:
            raise OverlayError(
                "configuration_unavailable",
                f"{self.agents_path.name} is not present on this instance; nothing can be applied",
            ) from exc
        if not isinstance(document, ConfigDocument):
            raise OverlayError("configuration_unavailable", f"{self.agents_path.name} is not an object")
        return document

    @staticmethod
    def _row(document: Mapping[str, Any], name: str) -> dict[str, Any]:
        rows = document.get("agents")
        if not isinstance(rows, list):
            raise OverlayError("configuration_unavailable", "agents.json declares no agent list")
        for row in rows:
            if isinstance(row, dict) and str(row.get("name") or "") == name:
                return row
        raise OverlayError(
            "unknown_agent", f"{name} is not declared in this instance's agents.json", status=404
        )

    def _workspace(self, row: Mapping[str, Any]) -> Path:
        from orchestrator.pathing import resolve_path_value

        value = str(row.get("workspace_dir") or "").strip()
        if not value:
            raise OverlayError(
                "unknown_agent", "the Agent row declares no workspace directory", status=409
            )
        resolved = resolve_path_value(
            value, config_dir=self.agents_path.parent, bridge_home=self.bridge_home
        )
        return Path(resolved or (self.agents_path.parent / value))

    def _publish_agents(self, document: ConfigDocument) -> str:
        from orchestrator.agent_config_json import write_agent_config_json

        return str(write_agent_config_json(self.agents_path, document))

    def _apply_model(self, fields: Mapping[str, Any], undo: list[Callable[[], None]]) -> None:
        document = self._agents()
        previous = _snapshot(document)
        row = self._row(document, str(fields.get("agent") or ""))
        model = str(fields.get("default_model") or "").strip()
        if model:
            row["model"] = model
            row["default_model"] = model
            for backend in row.get("allowed_backends") or []:
                if isinstance(backend, dict) and backend.get("engine") == row.get("active_backend"):
                    backend["model"] = model
        if "effort" in fields:
            row["effort"] = str(fields.get("effort") or "").strip()
        revision = self._publish_agents(document)
        undo.append(
            lambda: self._publish_agents(
                _plain_previous(self.agents_path, previous, revision)
            )
        )

    def _apply_agent(self, fields: Mapping[str, Any], undo: list[Callable[[], None]]) -> None:
        name = str(fields.get("agent") or "")
        document = self._agents()
        row = self._row(document, name)
        workspace = self._workspace(row)
        if "prompt" in fields:
            self._apply_prompt(workspace, str(fields.get("prompt") or ""), undo)
        if "skills" in fields:
            self._apply_skills(workspace, list(fields.get("skills") or []), undo)

    def _apply_prompt(self, workspace: Path, prompt: str, undo: list[Callable[[], None]]) -> None:
        from orchestrator.agent_pcm_edit import read_agent_pcm
        from orchestrator.pcm import PCMValidationError, pcm_block_body_span, update_pcm_text

        try:
            previous = read_agent_pcm(workspace)
        except (PCMValidationError, OSError) as exc:
            raise OverlayError(
                "agent_document_invalid",
                f"the Agent document cannot be read: {type(exc).__name__}",
            ) from exc

        def replace(text: str) -> str:
            span = pcm_block_body_span(text, "sys")
            if span is None:
                raise OverlayError(
                    "agent_document_invalid", "the Agent document declares no [sys] block"
                )
            start, end = span
            return text[:start] + (prompt.strip() + "\n" if prompt.strip() else "") + text[end:]

        try:
            update_pcm_text(workspace, replace)
        except PCMValidationError as exc:
            raise OverlayError("agent_document_conflict", str(exc)) from exc
        undo.append(lambda: update_pcm_text_previous(workspace, previous))

    def _apply_skills(
        self, workspace: Path, skills: list[str], undo: list[Callable[[], None]]
    ) -> None:
        path = Path(workspace) / "skill_state.json"
        document, revision = _read_state_document(path)
        previous = _snapshot(document)
        wanted = {str(name).strip() for name in skills if str(name).strip()}
        disabled = document.get("disabled_skills")
        disabled = dict(disabled) if isinstance(disabled, Mapping) else {}
        for name in wanted:
            disabled.pop(name, None)
        for name in _registered_skills(self.bridge_home):
            if name not in wanted:
                disabled.setdefault(name, {"disabled_by": "supervision"})
        document["disabled_skills"] = disabled
        written = write_config_json(path, _plain(document, path, revision))
        undo.append(
            lambda: write_config_json(
                path, previous, expected_revision=written
            )
        )

    # -- voice ------------------------------------------------------------
    def _apply_compute_voice(
        self, fields: Mapping[str, Any], undo: list[Callable[[], None]]
    ) -> None:
        document = self._agents()
        row = self._row(document, str(fields.get("agent") or ""))
        workspace = self._workspace(row)
        path = Path(workspace) / "voice_state.json"
        state, revision = _read_state_document(path)
        previous = _snapshot(state)
        if "voice_provider" in fields:
            state["provider"] = str(fields.get("voice_provider") or "").strip().lower() or None
        if "voice_name" in fields:
            state["voice_name"] = str(fields.get("voice_name") or "").strip() or None
        written = write_config_json(path, _plain(state, path, revision))
        undo.append(lambda: write_config_json(path, previous, expected_revision=written))

    # -- secrets ----------------------------------------------------------
    def _apply_credentials(
        self, fields: Mapping[str, Any], undo: list[Callable[[], None]]
    ) -> None:
        from orchestrator.secret_config_json import write_secrets_json

        try:
            document = read_config_json(self.secrets_path)
        except FileNotFoundError:
            document = ConfigDocument({}, source=self.secrets_path.resolve(), revision=None)
        if not isinstance(document, ConfigDocument):
            raise OverlayError("configuration_unavailable", "secrets.json is not an object")
        previous = _snapshot(document)
        for provider, entry in fields.items():
            if not isinstance(entry, Mapping):
                continue
            key = _secret_key(str(provider))
            document[key] = str(entry.get("api_key") or "")
        written = str(
            write_secrets_json(
                self.secrets_path,
                document,
                instance_root=self.bridge_home,
                instance_id=self.instance_id or None,
            )
        )
        undo.append(
            lambda: write_secrets_json(
                self.secrets_path,
                previous,
                instance_root=self.bridge_home,
                instance_id=self.instance_id or None,
                expected_revision=written,
            )
        )


def _run_undo(undo: list[Callable[[], None]]) -> None:
    for step in reversed(undo):
        try:
            step()
        except Exception:  # a rollback is best effort; the caller reports the failure
            pass


def _plain(value: Mapping[str, Any], path: Path, revision: str | None) -> ConfigDocument:
    return ConfigDocument(dict(value), source=Path(path).expanduser().resolve(), revision=revision)


def _plain_previous(path: Path, value: Mapping[str, Any], revision: str) -> ConfigDocument:
    return ConfigDocument(dict(value), source=Path(path).expanduser().resolve(), revision=revision)


def _read_state_document(path: Path) -> tuple[ConfigDocument, str | None]:
    try:
        document = read_managed_json(path)
    except FileNotFoundError:
        return ConfigDocument({}, source=path.resolve(), revision=None), None
    if isinstance(document, ConfigList):
        raise OverlayError("configuration_unavailable", f"{path.name} is not an object")
    return document, document.revision


def _secret_key(provider: str) -> str:
    try:
        from orchestrator.flexible_backend_registry import get_secret_lookup_order

        order = [key for key in get_secret_lookup_order(provider, "") if key]
    except Exception:  # an unknown engine still has an obvious key
        order = []
    return order[0] if order else f"{provider}_key"


def _registered_skills(bridge_home: Path) -> list[str]:
    registry = Path(bridge_home) / "state" / "skill_registry.json"
    try:
        document = read_config_json(registry)
    except (FileNotFoundError, ValueError, OSError):
        return []
    skills = document.get("skills")
    return [str(name) for name in skills] if isinstance(skills, Mapping) else []


def update_pcm_text_previous(workspace: Path, previous: Mapping[str, str]) -> None:
    """Restore the Agent document captured before this dispatch."""

    from orchestrator.agent_pcm_edit import replace_agent_pcm

    replace_agent_pcm(
        workspace, str(previous.get("revision") or ""), str(previous.get("content") or "")
    )


# HASHI-Fingerprint: hfp_pending
