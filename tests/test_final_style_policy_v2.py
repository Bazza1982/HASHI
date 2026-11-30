"""Contract tests for the HERV3 final-style policy (version 2)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import final_style_policy


def _runtime(tmp_path: Path, *, extra: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        workspace_dir=tmp_path,
        config=SimpleNamespace(extra=dict(extra or {})),
    )


def _write_state(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "state" / "final_style.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_version_one_file_still_reads_as_enabled_follow_main(tmp_path):
    _write_state(tmp_path, {"version": 1, "enabled": True})

    settings = final_style_policy.read_settings(_runtime(tmp_path))

    assert settings.enabled is True
    assert settings.source == "persisted override"
    assert settings.model.mode == final_style_policy.STYLE_MODEL_FOLLOW_MAIN
    assert settings.length == ""
    assert settings.detail == ""
    assert settings.custom_prompt == ""


def test_toggle_preserves_model_and_preferences(tmp_path):
    runtime = _runtime(tmp_path)
    final_style_policy.set_model(
        runtime,
        final_style_policy.FinalStyleModel(
            mode="fixed", engine="deepseek-api", model="deepseek-chat"
        ),
    )
    final_style_policy.set_length(runtime, "concise")
    final_style_policy.set_detail(runtime, "outcome")
    final_style_policy.set_custom_prompt(runtime, "Three sentences at most.")
    final_style_policy.set_enabled(runtime, True)

    stored = json.loads((tmp_path / "state" / "final_style.json").read_text("utf-8"))
    assert stored["version"] == final_style_policy.FINAL_STYLE_POLICY_VERSION
    assert stored["enabled"] is True
    assert stored["model"]["model"] == "deepseek-chat"

    reloaded = final_style_policy.read_settings(runtime)
    assert reloaded.enabled is True
    assert reloaded.model.is_fixed
    assert reloaded.model.identity == "deepseek-api:deepseek-chat"
    assert reloaded.length == "concise"
    assert reloaded.detail == "outcome"
    assert reloaded.custom_prompt == "Three sentences at most."


def test_reset_clears_preferences_but_keeps_the_switch(tmp_path):
    runtime = _runtime(tmp_path)
    final_style_policy.set_enabled(runtime, True)
    final_style_policy.set_model(
        runtime,
        final_style_policy.FinalStyleModel(mode="fixed", engine="x-api", model="m1"),
    )
    final_style_policy.set_length(runtime, "detailed")
    final_style_policy.set_custom_prompt(runtime, "Be blunt.")

    final_style_policy.reset_preferences(runtime)

    settings = final_style_policy.read_settings(runtime)
    assert settings.enabled is True
    assert settings.model.mode == final_style_policy.STYLE_MODEL_FOLLOW_MAIN
    assert settings.length == ""
    assert settings.detail == ""
    assert settings.custom_prompt == ""


def test_config_defaults_supply_values_the_file_does_not_set(tmp_path):
    runtime = _runtime(
        tmp_path,
        extra={
            "final_style": {
                "enabled": True,
                "model": {"engine": "deepseek-api", "model": "deepseek-chat"},
                "length": "concise",
                "prompt": "Report only outcomes.",
            }
        },
    )

    settings = final_style_policy.read_settings(runtime)

    assert settings.enabled is True
    assert settings.source == "config default"
    assert settings.model.identity == "deepseek-api:deepseek-chat"
    assert settings.length == "concise"
    assert settings.custom_prompt == "Report only outcomes."


def test_unknown_preset_is_rejected_instead_of_silently_ignored(tmp_path):
    runtime = _runtime(tmp_path)

    with pytest.raises(final_style_policy.FinalStylePreferenceError):
        final_style_policy.set_length(runtime, "verbose")

    with pytest.raises(final_style_policy.FinalStylePreferenceError):
        final_style_policy.set_detail(runtime, "everything")


def test_fixed_model_needs_an_exact_model_name():
    with pytest.raises(final_style_policy.FinalStylePreferenceError):
        final_style_policy.FinalStyleModel(mode="fixed", engine="deepseek-api", model="")


def test_corrupt_state_reads_as_disabled_instead_of_raising(tmp_path):
    path = tmp_path / "state" / "final_style.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    settings = final_style_policy.read_settings(_runtime(tmp_path))

    assert settings.enabled is False
    assert settings.model.mode == final_style_policy.STYLE_MODEL_FOLLOW_MAIN


def test_clearing_the_instruction_does_not_fall_back_to_the_config_default(tmp_path):
    runtime = _runtime(
        tmp_path, extra={"final_style": {"prompt": "Report only outcomes."}}
    )
    assert final_style_policy.read_settings(runtime).custom_prompt == "Report only outcomes."

    final_style_policy.set_custom_prompt(runtime, None)

    cleared = final_style_policy.read_settings(runtime)
    assert cleared.custom_prompt == ""
    assert not any(
        "Report only outcomes." in line
        for line in final_style_policy.style_guidance(cleared)
    )
    # Reset is what returns to the configured default.
    final_style_policy.reset_preferences(runtime)
    assert final_style_policy.read_settings(runtime).custom_prompt == "Report only outcomes."


def test_two_saves_prepared_from_the_same_snapshot_both_survive(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    final_style_policy.set_length(runtime, "concise")
    real_write = final_style_policy.write_config_json
    raced = {"done": False}

    def racing_write(path, payload, **kwargs):
        if not raced["done"]:
            raced["done"] = True
            # Another frontend publishes a different setting between this
            # save's read and its write.
            final_style_policy.set_detail(runtime, "outcome")
        return real_write(path, payload, **kwargs)

    monkeypatch.setattr(final_style_policy, "write_config_json", racing_write)
    final_style_policy.set_custom_prompt(runtime, "Three sentences at most.")

    settings = final_style_policy.read_settings(runtime)
    assert settings.length == "concise"
    assert settings.detail == "outcome"
    assert settings.custom_prompt == "Three sentences at most."


def test_the_first_save_does_not_replace_a_file_created_meanwhile(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    real_write = final_style_policy.write_config_json
    raced = {"done": False}

    def racing_write(path, payload, **kwargs):
        if not raced["done"]:
            raced["done"] = True
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps({"version": 2, "enabled": True, "length": "detailed"}),
                encoding="utf-8",
            )
        return real_write(path, payload, **kwargs)

    monkeypatch.setattr(final_style_policy, "write_config_json", racing_write)
    final_style_policy.set_custom_prompt(runtime, "Be brief.")

    settings = final_style_policy.read_settings(runtime)
    assert settings.enabled is True
    assert settings.length == "detailed"
    assert settings.custom_prompt == "Be brief."


def test_a_save_that_keeps_conflicting_is_reported_not_dropped(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)

    def always_conflict(path, payload, **kwargs):
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"version": 2, "prompt": "theirs"}), encoding="utf-8"
        )
        raise final_style_policy.ConfigConflictError("changed")

    monkeypatch.setattr(final_style_policy, "write_config_json", always_conflict)

    with pytest.raises(final_style_policy.FinalStyleConflictError):
        final_style_policy.set_custom_prompt(runtime, "mine")

    assert final_style_policy.read_settings(runtime).custom_prompt == "theirs"


def _guidance(**kwargs) -> str:
    settings = final_style_policy.FinalStyleSettings(
        enabled=True,
        **kwargs,
    )
    return " ".join(final_style_policy.style_guidance(settings))


def test_guidance_is_empty_when_no_preference_is_set():
    assert final_style_policy.style_guidance(
        final_style_policy.FinalStyleSettings(enabled=True)
    ) == ()


def test_guidance_carries_length_detail_and_the_user_instruction():
    text = _guidance(
        length="concise",
        detail="outcome",
        custom_prompt="Keep it to three sentences and call me boss.",
    )

    assert "few short sentences" in text
    assert "Report the outcome" in text
    assert "unless the user asked for them" in text
    assert "Keep it to three sentences and call me boss." in text
    assert "expression only" in text


def test_guidance_for_full_detail_keeps_paths_and_numbers():
    text = _guidance(detail="full")

    assert "Keep the technical detail" in text
    assert "file paths" not in text.lower() or "name the files" in text
# HASHI-Fingerprint: hfp_740ac7b6bcc14c4f8318fedebb71ea9a
