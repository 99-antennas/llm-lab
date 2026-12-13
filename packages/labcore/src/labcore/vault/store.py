"""Age-encrypted (X25519) per-profile vault file whose key lives in the OS keychain.

File format: an age ciphertext (binary) of UTF-8 JSON::

    {"version": 1, "profile": "default",
     "secrets": {"<name>": {"value": "...", "scopes": [...], "created": iso, "rotated": iso}}}

The age identity (``AGE-SECRET-KEY-1...``) is stored via ``keyring`` under service
``labcore-vault`` and account ``<profile>``; on macOS that is a login-Keychain item, so
unlocking needs only the user's login. ``pyrage`` and ``keyring`` are imported on use so
``labcore.secrets`` stays stdlib-only at import time.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from labcore.vault.audit import utcnow
from labcore.vault.fileutil import atomic_write, file_lock
from labcore.vault.paths import current_profile, validate_profile, vault_path

KEYRING_SERVICE = "labcore-vault"
FORMAT_VERSION = 1
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class VaultError(RuntimeError):
    pass


class VaultNotInitialized(VaultError):
    pass


class SecretNotFound(VaultError):
    pass


def validate_name(name: str) -> str:
    if not _NAME_RE.match(name):
        raise VaultError(
            f"Invalid secret name {name!r}: use letters, digits and . _ : - (max 128)"
        )
    return name


def validate_scope(scope: str) -> str:
    if not _SCOPE_RE.match(scope):
        raise VaultError(f"Invalid scope {scope!r}: e.g. google-drive:readonly")
    return scope


# --- key storage -------------------------------------------------------------------------------


class KeyStore(Protocol):
    def get(self, profile: str) -> str | None: ...

    def set(self, profile: str, identity: str) -> None: ...


@dataclass
class KeyringKeyStore:
    """Vault identities in the OS keychain via ``keyring`` (service ``labcore-vault``)."""

    service: str = KEYRING_SERVICE

    @staticmethod
    def _keyring():
        try:
            import keyring
        except ImportError as exc:
            raise VaultError(
                "The vault needs the 'keyring' package (pip install labcore[vault])"
            ) from exc
        return keyring

    def get(self, profile: str) -> str | None:
        try:
            return self._keyring().get_password(self.service, profile)
        except VaultError:
            raise
        except Exception as exc:
            raise VaultError(
                f"Could not read the vault key from the keychain: {exc}"
            ) from exc

    def set(self, profile: str, identity: str) -> None:
        try:
            self._keyring().set_password(self.service, profile, identity)
        except VaultError:
            raise
        except Exception as exc:
            raise VaultError(
                f"Could not store the vault key in the keychain: {exc}"
            ) from exc


@dataclass
class MemoryKeyStore:
    """In-process key storage, for tests and embedding (nothing touches the OS keychain)."""

    keys: dict[str, str] = field(default_factory=dict)

    def get(self, profile: str) -> str | None:
        return self.keys.get(profile)

    def set(self, profile: str, identity: str) -> None:
        self.keys[profile] = identity


def _pyrage():
    try:
        import pyrage
    except ImportError as exc:
        raise VaultError(
            "The vault needs 'pyrage' (pip install labcore[vault])"
        ) from exc
    return pyrage


# --- vault -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SecretInfo:
    """Metadata about a secret. Deliberately has no ``value`` field."""

    name: str
    scopes: tuple[str, ...]
    created: str
    rotated: str

    def rotated_at(self) -> datetime:
        return datetime.fromisoformat(self.rotated)


@dataclass
class Vault:
    path: Path | None = None
    profile: str | None = None
    keystore: KeyStore = field(default_factory=KeyringKeyStore)
    lock_timeout: float = 10.0
    _identity: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.profile = validate_profile(self.profile or current_profile())
        self.path = Path(self.path) if self.path else vault_path(self.profile)

    # -- lifecycle --------------------------------------------------------------------------

    def exists(self) -> bool:
        assert self.path is not None
        return self.path.exists()

    def init(self) -> bool:
        """Create an empty vault. Returns True if a new key was generated (False if reused)."""
        assert self.path is not None and self.profile is not None
        pyrage = _pyrage()
        with file_lock(self.path, timeout=self.lock_timeout):
            if self.path.exists():
                raise VaultError(f"Vault already exists: {self.path}")
            existing = self.keystore.get(self.profile)
            if existing:
                identity = pyrage.x25519.Identity.from_str(existing.strip())
                created = False
            else:
                identity = pyrage.x25519.Identity.generate()
                self.keystore.set(self.profile, str(identity))
                created = True
            self._identity = identity
            self._write(
                {"version": FORMAT_VERSION, "profile": self.profile, "secrets": {}}
            )
        return created

    # -- reads ------------------------------------------------------------------------------

    def get(self, name: str) -> str:
        data = self._load_locked()
        entry = data["secrets"].get(validate_name(name))
        if entry is None:
            raise SecretNotFound(
                f"No secret named {name!r} in vault profile {self.profile!r}"
            )
        return entry["value"]

    def info(self, name: str) -> SecretInfo:
        data = self._load_locked()
        entry = data["secrets"].get(validate_name(name))
        if entry is None:
            raise SecretNotFound(
                f"No secret named {name!r} in vault profile {self.profile!r}"
            )
        return _info(name, entry)

    def list(self) -> list[SecretInfo]:
        data = self._load_locked()
        return [_info(name, entry) for name, entry in sorted(data["secrets"].items())]

    def due_for_rotation(
        self, max_age_days: int = 90, now: datetime | None = None
    ) -> list[SecretInfo]:
        cutoff = (now or datetime.now(UTC)) - timedelta(days=max_age_days)
        return [info for info in self.list() if info.rotated_at() <= cutoff]

    # -- writes -----------------------------------------------------------------------------

    def add(
        self,
        name: str,
        value: str,
        scopes: list[str] | tuple[str, ...] = (),
        *,
        overwrite: bool = False,
    ) -> None:
        validate_name(name)
        scopes = sorted({validate_scope(s) for s in scopes})
        if not value:
            raise VaultError("Refusing to store an empty value")
        with file_lock(self.path, timeout=self.lock_timeout):  # type: ignore[arg-type]
            data = self._load()
            now = utcnow()
            current = data["secrets"].get(name)
            if current is not None and not overwrite:
                raise VaultError(
                    f"Secret {name!r} already exists (use rotate to replace it)"
                )
            data["secrets"][name] = {
                "value": value,
                "scopes": scopes,
                "created": current["created"] if current else now,
                "rotated": now,
            }
            self._write(data)

    def rotate(self, name: str, value: str) -> None:
        validate_name(name)
        if not value:
            raise VaultError("Refusing to store an empty value")
        with file_lock(self.path, timeout=self.lock_timeout):  # type: ignore[arg-type]
            data = self._load()
            entry = data["secrets"].get(name)
            if entry is None:
                raise SecretNotFound(f"No secret named {name!r}")
            entry["value"] = value
            entry["rotated"] = utcnow()
            self._write(data)

    def set_scopes(self, name: str, scopes: list[str]) -> None:
        validate_name(name)
        clean = sorted({validate_scope(s) for s in scopes})
        with file_lock(self.path, timeout=self.lock_timeout):  # type: ignore[arg-type]
            data = self._load()
            entry = data["secrets"].get(name)
            if entry is None:
                raise SecretNotFound(f"No secret named {name!r}")
            entry["scopes"] = clean
            self._write(data)

    # -- internals --------------------------------------------------------------------------

    def _identity_obj(self):
        if self._identity is None:
            assert self.profile is not None
            raw = self.keystore.get(self.profile)
            if not raw:
                raise VaultNotInitialized(
                    f"No vault key in the keychain for profile {self.profile!r};"
                    " run `labcore vault init`"
                )
            try:
                self._identity = _pyrage().x25519.Identity.from_str(raw.strip())
            except Exception as exc:
                raise VaultError(
                    "The stored vault key is not a valid age identity"
                ) from exc
        return self._identity

    def _load_locked(self) -> dict:
        with file_lock(self.path, shared=True, timeout=self.lock_timeout):  # type: ignore[arg-type]
            return self._load()

    def _load(self) -> dict:
        assert self.path is not None
        if not self.path.exists():
            raise VaultNotInitialized(
                f"No vault at {self.path}; run `labcore vault init`"
            )
        ciphertext = self.path.read_bytes()
        try:
            plaintext = _pyrage().decrypt(ciphertext, [self._identity_obj()])
        except VaultError:
            raise
        except Exception as exc:
            raise VaultError(
                f"Could not decrypt {self.path} with the keychain key for profile"
                f" {self.profile!r}"
            ) from exc
        data = json.loads(plaintext.decode("utf-8"))
        if data.get("version") != FORMAT_VERSION or "secrets" not in data:
            raise VaultError(f"Unsupported vault format in {self.path}")
        return data

    def _write(self, data: dict) -> None:
        assert self.path is not None
        identity = self._identity_obj()
        plaintext = json.dumps(data, sort_keys=True).encode("utf-8")
        ciphertext = _pyrage().encrypt(plaintext, [identity.to_public()])
        atomic_write(self.path, ciphertext, mode=0o600)


def _info(name: str, entry: dict) -> SecretInfo:
    return SecretInfo(
        name=name,
        scopes=tuple(entry.get("scopes", ())),
        created=entry["created"],
        rotated=entry.get("rotated") or entry["created"],
    )
