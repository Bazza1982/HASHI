"""HERV3 ships Habit and Meditation off; every explicit enable path still works."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.her_habits import HabitMeditationConfig
from adapters.her_v2 import HERv2Adapter

ROOT = Path(__file__).resolve().parents[1]


def _global_config(habit_meditation=None):
    her = {} if habit_meditation is None else {"habit_meditation": habit_meditation}
    return SimpleNamespace(her_providers=her)


def _adapter(workspace: Path, global_config, extra=None) -> HERv2Adapter:
    config = SimpleNamespace(
        name="yun",
        workspace_dir=workspace,
        model="test-model",
        engine="her-v2",
        extra={"her_v2": {}} if extra is None else extra,
        resolve_access_root=lambda: workspace,
    )
    return HERv2Adapter(config, global_config, api_key="test")


def test_the_factory_default_is_off(tmp_path):
    assert HabitMeditationConfig().enabled is False
    assert HabitMeditationConfig.resolve(_global_config(), {}, environ={}).enabled is False
    assert (
        _adapter(tmp_path, _global_config())._habit_meditation_config().enabled is False
    ), "a fresh instance must not run the Habit loop or Meditation"


def test_an_operator_can_turn_the_instance_default_on(tmp_path):
    global_config = _global_config({"enabled": True})
    assert HabitMeditationConfig.resolve(global_config, {}, environ={}).enabled is True
    assert _adapter(tmp_path, global_config)._habit_meditation_config().enabled is True


def test_a_backend_entry_can_turn_it_on(tmp_path):
    nested = {"her_v2": {}, "habit_meditation": {"enabled": True}}
    assert (
        _adapter(tmp_path, _global_config(), nested)._habit_meditation_config().enabled
        is True
    )
    legacy = {"her_v2": {"meditation_enabled": True}}
    assert (
        _adapter(tmp_path, _global_config(), legacy)._habit_meditation_config().enabled
        is True
    ), "her_v2.meditation_enabled remains an explicit enable"


def test_the_owning_agent_override_still_wins(tmp_path):
    on = {"her_v2": {}, "habit_meditation_enabled": True}
    assert (
        _adapter(tmp_path, _global_config(), on)._habit_meditation_config().enabled is True
    )
    off = {"her_v2": {}, "habit_meditation_enabled": False}
    assert (
        _adapter(tmp_path, _global_config({"enabled": True}), off)
        ._habit_meditation_config()
        .enabled
        is False
    ), "/habit off keeps the loop off even when the instance default is on"


def test_the_environment_still_turns_it_on_and_off():
    assert (
        HabitMeditationConfig.resolve(
            _global_config(), {}, environ={"HASHI_HER_HABIT_MEDITATION": "on"}
        ).enabled
        is True
    )
    assert (
        HabitMeditationConfig.resolve(
            _global_config({"enabled": True}),
            {},
            environ={"HASHI_HER_HABIT_MEDITATION": "off"},
        ).enabled
        is False
    )


@pytest.mark.parametrize(
    "relative",
    [
        "packaging/portable_windows/templates/agents.json",
        "packaging/trial_starter/agents.trial.json",
    ],
)
def test_every_shipped_template_ships_the_loop_off(relative):
    data = json.loads((ROOT / relative).read_text(encoding="utf-8"))
    habit = data["global"]["her_providers"]["habit_meditation"]
    assert habit["enabled"] is False, f"{relative} must ship Habit/Meditation off"
