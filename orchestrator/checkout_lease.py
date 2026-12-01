"""One lease per Git checkout, shared by every instance that publishes from it.

``tools/instance_registry.py`` lets two registered instances share a
``code_root`` as long as their ``bridge_home``, instance id and ports differ.
The checkout pin that holds a checked commit in place, and the deployment lock
that serialises source movement, therefore belong to the *worktree* and not to
an instance's ``bridge_home``: keyed by the instance, a second instance holding
its own private lock could still advance the very checkout the first one had
pinned, and the reboot the first one requested would then adopt a commit nobody
had checked.

The lease is keyed by the normalised checkout path, so instances pointing at the
same worktree share one pin and one lock, while independent worktrees keep
publishing independently.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

#: Written by the automatic upgrade while its reboot is in flight.
PIN_FILENAME = "autoupdate_checkout_pin.json"
#: Serialises every source move that touches this checkout.
LOCK_FILENAME = "source_deployment.lock"
#: Records which checkout this lease belongs to, for operators.
CHECKOUT_FILENAME = "checkout.json"
#: Test and diagnostic override for the machine level state root.
ENV_OVERRIDE = "HASHI_DEPLOYMENT_COORDINATION_DIR"


def checkout_path(code_root: str | Path) -> Path:
    """The canonical path of the worktree a release entry is about to move."""

    return Path(code_root).expanduser().resolve()


def lease_key(code_root: str | Path) -> str:
    """A stable key: same checkout, same key - independent worktrees differ."""

    # ``normcase`` folds Windows case and separators only; POSIX paths stay
    # case sensitive, where two names really are two checkouts.
    text = os.path.normcase(str(checkout_path(code_root)))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _base_dir() -> Path:
    override = os.environ.get(ENV_OVERRIDE, "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        anchor = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        root = Path(anchor) if anchor else Path.home() / "AppData" / "Local"
        return root / "HASHI" / "deployment-coordination"
    state = os.environ.get("XDG_STATE_HOME", "").strip()
    root = Path(state).expanduser() if state else Path.home() / ".local" / "state"
    return root / "hashi" / "deployment-coordination"


def lease_dir(code_root: str | Path) -> Path:
    return _base_dir() / lease_key(code_root)


def ensure_lease_dir(code_root: str | Path) -> Path:
    """Create the lease directory; ``file_write_lock`` needs its parent."""

    directory = lease_dir(code_root)
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / CHECKOUT_FILENAME
    if not marker.exists():
        try:
            marker.write_text(
                json.dumps(
                    {"code_root": str(checkout_path(code_root))},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError:  # a lease without its marker is still a valid lease
            pass
    return directory


def deployment_lock_file(code_root: str | Path) -> Path:
    return lease_dir(code_root) / LOCK_FILENAME


def checkout_pin_file(code_root: str | Path) -> Path:
    return lease_dir(code_root) / PIN_FILENAME



def read_checkout_pin(code_root: Path | str) -> dict | None:
    """Distinguish an absent marker from one whose contents cannot be proved."""

    path = checkout_pin_file(code_root)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        value = None
    if not isinstance(value, dict):
        return {"commit": "", "unreadable": True, "path": str(path)}
    return value


def live_checkout_pin(code_root: Path | str, *, now: float | None = None) -> dict | None:
    """Return the marker that still protects the checkout, failing closed."""

    pin = read_checkout_pin(code_root)
    if pin is None:
        return None
    try:
        expires_at = float(pin.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires_at = 0.0
    moment = time.time() if now is None else now
    if expires_at and moment >= expires_at:
        return None
    return pin
# HASHI-Fingerprint: hfp_1c73dcc83e864abc9f1fd2f257a7bc5d
