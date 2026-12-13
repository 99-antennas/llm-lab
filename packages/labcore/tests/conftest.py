from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

try:  # keyring is part of labcore[vault], installed in the dev group
    import keyring
    from keyring.backend import KeyringBackend
except ImportError:  # pragma: no cover
    keyring = None
    KeyringBackend = object  # type: ignore[assignment,misc]


class InMemoryKeyring(KeyringBackend):  # type: ignore[misc,valid-type]
    """A keyring backend that never touches the OS keychain."""

    priority = 1

    def __init__(self) -> None:
        super().__init__()
        self.items: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.items.get((service, username))

    def set_password(self, service, username, password):
        self.items[(service, username)] = password

    def delete_password(self, service, username):
        self.items.pop((service, username), None)


@pytest.fixture(autouse=True)
def isolated_labcore_home(tmp_path, monkeypatch):
    """Every test gets its own LABCORE_HOME and an in-memory keyring backend."""
    monkeypatch.setenv("LABCORE_HOME", str(tmp_path / "labcore-home"))
    for var in (
        "LABCORE_VAULT_PATH",
        "LABCORE_VAULT_PROFILE",
        "LABCORE_AGENT_SOCKET",
        "LABCORE_AGENT_ADDR",
        "LABCORE_AGENT_TOKEN",
        "LABCORE_AGENT_TOKEN_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    if keyring is None:  # pragma: no cover
        yield None
        return
    fake = InMemoryKeyring()
    previous = keyring.core._keyring_backend  # don't trigger backend discovery
    keyring.set_keyring(fake)
    assert keyring.get_keyring() is fake
    try:
        yield fake
    finally:
        keyring.core._keyring_backend = previous


@pytest.fixture
def short_tmp():
    """A short directory for AF_UNIX sockets (sun_path is limited to ~104 bytes)."""
    path = Path(tempfile.mkdtemp(prefix="lcv-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
