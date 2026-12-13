"""Vault file: crypto round-trip, keychain key storage, permissions, atomicity, locking.

All keys live in the in-memory keyring from conftest.py; all files under tmp_path.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
from datetime import UTC, datetime, timedelta

import pyrage
import pytest
from labcore.secrets import FileSecretBackend, SecretManagerError, SecretResolver
from labcore.vault import (
    AuditLog,
    MemoryKeyStore,
    SecretNotFound,
    Vault,
    VaultError,
    VaultNotInitialized,
)
from labcore.vault.fileutil import LockTimeout, file_lock
from labcore.vault.paths import ensure_private_dir, vault_path

SYNTHETIC = "synthetic-test-value-7f3a"  # not a real credential


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def vault(tmp_path):
    v = Vault(path=tmp_path / "v" / "default.age", profile="default")
    v.init()
    return v


def test_init_stores_key_in_keyring_and_writes_empty_vault(
    isolated_labcore_home, tmp_path
):
    v = Vault(path=tmp_path / "v.age", profile="work")
    assert v.init() is True
    stored = isolated_labcore_home.items[("labcore-vault", "work")]
    assert stored.startswith("AGE-SECRET-KEY-1")
    assert v.list() == []
    assert mode(v.path) == 0o600


def test_default_path_is_under_labcore_home(isolated_labcore_home, monkeypatch):
    v = Vault(profile="alpha")
    assert v.path == vault_path("alpha")
    assert str(v.path).endswith("labcore-home/vaults/alpha.age")
    monkeypatch.setenv("LABCORE_VAULT_PATH", "/elsewhere/x.age")
    assert Vault().path.as_posix() == "/elsewhere/x.age"


def test_round_trip_and_ciphertext_hides_values(vault):
    vault.add("google-drive", SYNTHETIC, ["google-drive:readonly"])
    assert vault.get("google-drive") == SYNTHETIC
    raw = vault.path.read_bytes()
    assert SYNTHETIC.encode() not in raw
    assert b"google-drive" not in raw  # names are encrypted too
    assert raw.startswith(b"age-encryption.org/v1")


def test_file_decrypts_with_keychain_identity_only(vault, isolated_labcore_home):
    vault.add("x", SYNTHETIC)
    identity = pyrage.x25519.Identity.from_str(
        isolated_labcore_home.items[("labcore-vault", "default")]
    )
    data = json.loads(pyrage.decrypt(vault.path.read_bytes(), [identity]))
    assert data["secrets"]["x"]["value"] == SYNTHETIC
    other = pyrage.x25519.Identity.generate()
    with pytest.raises(Exception):  # noqa: B017 - pyrage raises its own DecryptError
        pyrage.decrypt(vault.path.read_bytes(), [other])


def test_wrong_key_gives_clear_error(vault, isolated_labcore_home):
    vault.add("x", SYNTHETIC)
    isolated_labcore_home.items[("labcore-vault", "default")] = str(
        pyrage.x25519.Identity.generate()
    )
    fresh = Vault(path=vault.path, profile="default")
    with pytest.raises(VaultError, match="Could not decrypt"):
        fresh.get("x")


def test_missing_key_or_file_is_not_initialized(tmp_path, isolated_labcore_home):
    with pytest.raises(VaultNotInitialized):
        Vault(path=tmp_path / "none.age").list()
    v = Vault(path=tmp_path / "v.age")
    v.init()
    isolated_labcore_home.items.clear()
    with pytest.raises(VaultNotInitialized, match="labcore vault init"):
        Vault(path=v.path).list()


def test_init_refuses_existing_vault_and_reuses_existing_key(
    tmp_path, isolated_labcore_home
):
    v = Vault(path=tmp_path / "a.age", profile="p")
    v.init()
    with pytest.raises(VaultError, match="already exists"):
        Vault(path=v.path, profile="p").init()
    key = isolated_labcore_home.items[("labcore-vault", "p")]
    assert Vault(path=tmp_path / "b.age", profile="p").init() is False
    assert isolated_labcore_home.items[("labcore-vault", "p")] == key


def test_metadata_add_rotate_and_reminders(vault):
    vault.add("slack", SYNTHETIC, ["slack:bot", "slack:bot"])
    info = vault.info("slack")
    assert info.scopes == ("slack:bot",)
    assert not hasattr(info, "value")
    with pytest.raises(VaultError, match="already exists"):
        vault.add("slack", "other")
    vault.rotate("slack", "rotated-synthetic")
    after = vault.info("slack")
    assert vault.get("slack") == "rotated-synthetic"
    assert after.created == info.created
    assert after.rotated >= info.rotated

    future = datetime.now(UTC) + timedelta(days=91)
    assert [i.name for i in vault.due_for_rotation(90, now=future)] == ["slack"]
    assert vault.due_for_rotation(90) == []

    vault.set_scopes("slack", ["slack:read"])
    assert vault.info("slack").scopes == ("slack:read",)


@pytest.mark.parametrize("name", ["", "has space", "a/b", "-lead", "x" * 129])
def test_invalid_names_rejected(vault, name):
    with pytest.raises(VaultError):
        vault.add(name, SYNTHETIC)


def test_empty_value_and_missing_secret(vault):
    with pytest.raises(VaultError, match="empty"):
        vault.add("x", "")
    with pytest.raises(SecretNotFound):
        vault.get("nope")
    with pytest.raises(SecretNotFound):
        vault.rotate("nope", "v")


def test_atomic_write_leaves_no_temp_files_and_keeps_0600(vault):
    for i in range(5):
        vault.add(f"s{i}", SYNTHETIC)
    files = sorted(p.name for p in vault.path.parent.iterdir())
    assert files == ["default.age", "default.age.lock"]
    assert mode(vault.path) == 0o600
    assert mode(vault.path.parent / "default.age.lock") == 0o600
    assert mode(vault.path.parent) == 0o700


def test_failed_write_keeps_previous_vault(vault, monkeypatch):
    vault.add("keep", SYNTHETIC)
    before = vault.path.read_bytes()

    def boom(*a, **k):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr("labcore.vault.fileutil.os.replace", boom)
    with pytest.raises(OSError):
        vault.add("new", SYNTHETIC)
    assert vault.path.read_bytes() == before
    assert sorted(p.name for p in vault.path.parent.iterdir()) == [
        "default.age",
        "default.age.lock",
    ]


def test_existing_directories_keep_their_permissions(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    os.chmod(shared, 0o755)
    ensure_private_dir(shared)
    assert mode(shared) == 0o755
    ensure_private_dir(shared / "new")
    assert mode(shared / "new") == 0o700


def test_concurrent_writers_in_threads_lose_nothing(vault):
    errors: list[Exception] = []

    def writer(i: int) -> None:
        try:
            v = Vault(path=vault.path, profile="default")
            v.add(f"t{i}", f"{SYNTHETIC}-{i}")
        except Exception as exc:  # noqa: BLE001 - surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert {i.name for i in vault.list()} == {f"t{i}" for i in range(16)}


WORKER = textwrap.dedent(
    """
    import sys
    from labcore.vault import MemoryKeyStore, Vault
    path, identity, start = sys.argv[1], sys.argv[2], int(sys.argv[3])
    v = Vault(path=path, profile="default", keystore=MemoryKeyStore({"default": identity}))
    for i in range(start, start + 10):
        v.add(f"p{i}", f"synthetic-{i}")
    """
)


def test_concurrent_writer_processes_lose_nothing(tmp_path):
    identity = str(pyrage.x25519.Identity.generate())
    store = MemoryKeyStore({"default": identity})
    path = tmp_path / "mp.age"
    v = Vault(path=path, profile="default", keystore=store)
    v.init()
    script = tmp_path / "worker.py"
    script.write_text(WORKER)
    procs = [
        subprocess.Popen(
            [sys.executable, str(script), str(path), identity, str(n * 10)]
        )
        for n in range(4)
    ]
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0, 0]
    assert len(v.list()) == 40


def test_lock_timeout(tmp_path):
    target = tmp_path / "x.age"
    with file_lock(target):
        holder_done = threading.Event()
        result: list[Exception] = []

        def contender() -> None:
            try:
                with file_lock(target, timeout=0.1):
                    pass
            except LockTimeout as exc:
                result.append(exc)
            holder_done.set()

        t = threading.Thread(target=contender)
        t.start()
        t.join()
    assert result and isinstance(result[0], LockTimeout)


# --- file:// backend -----------------------------------------------------------------------


def test_file_backend_reads_vault_and_audits_without_values(vault, tmp_path):
    vault.add("db-password", SYNTHETIC)
    audit = AuditLog(tmp_path / "audit.jsonl")
    backend = FileSecretBackend(vault=vault, audit=audit)
    assert backend.get_secret("file://db-password") == SYNTHETIC
    with pytest.raises(SecretManagerError, match="not found"):
        backend.get_secret("file://missing")
    entries = list(audit.entries())
    assert [(e["client"], e["secret"], e["allowed"]) for e in entries] == [
        ("local", "db-password", True),
        ("local", "missing", False),
    ]
    assert SYNTHETIC not in audit.file.read_text()
    assert mode(audit.file) == 0o600


def test_resolver_file_scheme_uses_env_vault_path(tmp_path, monkeypatch):
    path = tmp_path / "env-vault.age"
    monkeypatch.setenv("LABCORE_VAULT_PATH", str(path))
    Vault().init()
    Vault().add("api-key", SYNTHETIC)
    assert SecretResolver().get_secret("file://api-key") == SYNTHETIC


def test_file_backend_wraps_uninitialized_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("LABCORE_VAULT_PATH", str(tmp_path / "absent.age"))
    with pytest.raises(SecretManagerError, match="Local vault error"):
        FileSecretBackend().get_secret("file://x")
