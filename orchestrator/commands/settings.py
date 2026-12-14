"""/settings command module (registry-scanned public command module).

The formatting/validation logic lives in :mod:`orchestrator.settings_command`;
this module only re-exports the RuntimeCommand so the registry picks it up.
"""
from __future__ import annotations

from orchestrator.command_registry import RuntimeCommand
from orchestrator.settings_command import COMMANDS, settings_command

# Re-export the exact RuntimeCommand objects already defined there; the
# registry scans for module-level ``COMMANDS`` lists.
COMMANDS = COMMANDS  # noqa: PLW0127  (re-export for the registry scanner)

__all__ = ["COMMANDS", "RuntimeCommand", "settings_command"]
