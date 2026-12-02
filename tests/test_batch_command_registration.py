"""Targeted regression: /batch is wired into the live command surface.

The command module is only useful if the registry, the scope table and the
locale catalogs know about it.  These checks fail loudly when one of the three
is forgotten, which is how a command silently disappears from the frontends.
"""

from __future__ import annotations

from orchestrator import ui_language
from orchestrator.command_registry import load_runtime_commands
from orchestrator.command_scopes import validate_scope_catalog
from orchestrator.command_specs import COMMAND_SPECS


def _runtime_commands():
    return {command.name: command for command in load_runtime_commands()}


def test_batch_is_a_registered_runtime_command():
    commands = _runtime_commands()
    assert "batch" in commands
    assert commands["batch"].description


def test_batch_has_an_authoritative_scope_row():
    assert validate_scope_catalog((spec.name for spec in COMMAND_SPECS), _runtime_commands()) == []
    assert "batch" in _runtime_commands()


def test_batch_catalog_keys_exist_in_every_locale():
    for locale in ui_language.SUPPORTED_LOCALES:
        catalog = ui_language.load_catalog(locale)
        missing = [
            key
            for key in (
                "batch.scope",
                "batch.usage",
                "batch.submitted",
                "batch.results.overflow_part",
                "batch.error.no_target",
            )
            if key not in catalog.strings
        ]
        assert not missing, f"{locale} is missing {missing}"
        assert "batch" in catalog.commands
        assert "Batch jobs" in catalog.titles
# HASHI-Fingerprint: hfp_c00322eef1f64e1fa8ac2682b43930d6
