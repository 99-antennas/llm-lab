"""Where the vault, client registry, audit log and agent sockets live.

Everything sits under one data directory (``LABCORE_HOME`` or the platform app-data dir):

    <home>/vaults/<profile>.age      encrypted vault (override: LABCORE_VAULT_PATH)
    <home>/clients.json              agent clients, grants and token hashes
    <home>/audit.jsonl               append-only access log (never values)
    <home>/agent/<client>/agent.sock per-client Unix sockets served by ``labcore vault serve``
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

DEFAULT_PROFILE = "default"
_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def data_dir() -> Path:
    override = os.getenv("LABCORE_HOME")
    if override:
        return Path(override).expanduser()
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "labcore"
    if sys.platform.startswith("win"):
        base = os.getenv("APPDATA")
        return (Path(base) if base else home / "AppData" / "Roaming") / "labcore"
    xdg = os.getenv("XDG_DATA_HOME")
    return (Path(xdg) if xdg else home / ".local" / "share") / "labcore"


def current_profile() -> str:
    return validate_profile(os.getenv("LABCORE_VAULT_PROFILE") or DEFAULT_PROFILE)


def validate_profile(profile: str) -> str:
    if not _PROFILE_RE.match(profile):
        raise ValueError(f"Invalid vault profile name: {profile!r}")
    return profile


def vault_path(profile: str | None = None) -> Path:
    override = os.getenv("LABCORE_VAULT_PATH")
    if override:
        return Path(override).expanduser()
    return (
        data_dir() / "vaults" / f"{validate_profile(profile or current_profile())}.age"
    )


def clients_path() -> Path:
    return data_dir() / "clients.json"


def audit_path() -> Path:
    return data_dir() / "audit.jsonl"


def socket_dir() -> Path:
    return data_dir() / "agent"


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) as 0700 if missing.

    Existing directories are left alone: ``LABCORE_VAULT_PATH`` may point into a directory
    the user owns for other reasons, and we never change permissions we did not create.
    """
    if not path.exists():
        # Create each missing ancestor as 0700 too (mkdir(parents=True) would use the umask).
        missing = [p for p in (path, *path.parents) if not p.exists()]
        for directory in reversed(missing):
            directory.mkdir(exist_ok=True)
            os.chmod(directory, 0o700)
    return path
