"""Registry of vault-agent clients and their grants (``clients.json``, 0600).

A client may read a secret when one of its grants equals one of the secret's scopes
(e.g. ``google-drive:readonly``) or equals ``secret:<name>`` for a single named secret.
Only SHA-256 hashes of bearer tokens are stored; the token itself is written once to a
0600 file chosen by the user and never printed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from labcore.vault.audit import utcnow
from labcore.vault.fileutil import atomic_write, file_lock
from labcore.vault.paths import clients_path
from labcore.vault.store import SecretInfo, VaultError, validate_scope

_CLIENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def validate_client(name: str) -> str:
    if not _CLIENT_RE.match(name):
        raise VaultError(
            f"Invalid client name {name!r}: lowercase letters, digits, _ and - (max 48)"
        )
    return name


def validate_grant(grant: str) -> str:
    if grant.startswith("secret:"):
        from labcore.vault.store import validate_name

        validate_name(grant[len("secret:") :])
        return grant
    return validate_scope(grant)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Client:
    name: str
    grants: tuple[str, ...]
    created: str
    has_token: bool

    def allows(self, secret: SecretInfo) -> bool:
        return f"secret:{secret.name}" in self.grants or bool(
            set(self.grants) & set(secret.scopes)
        )


@dataclass
class ClientRegistry:
    path: Path | None = None

    @property
    def file(self) -> Path:
        return self.path or clients_path()

    def _load(self) -> dict:
        if not self.file.exists():
            return {"version": 1, "clients": {}}
        return json.loads(self.file.read_text(encoding="utf-8"))

    def _save(self, data: dict) -> None:
        atomic_write(
            self.file, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode()
        )

    # -- queries ------------------------------------------------------------------------------

    def all(self) -> list[Client]:
        with file_lock(self.file, shared=True):
            data = self._load()
        return [_client(name, entry) for name, entry in sorted(data["clients"].items())]

    def get(self, name: str) -> Client | None:
        with file_lock(self.file, shared=True):
            entry = self._load()["clients"].get(name)
        return _client(name, entry) if entry else None

    def authenticate(self, token: str) -> Client | None:
        """Return the client owning ``token`` (constant-time hash comparison) or None."""
        if not token:
            return None
        digest = _hash_token(token)
        found = None
        with file_lock(self.file, shared=True):
            data = self._load()
        for name, entry in data["clients"].items():
            stored = entry.get("token_sha256")
            if stored and hmac.compare_digest(stored, digest):
                found = _client(name, entry)
        return found

    # -- mutations ----------------------------------------------------------------------------

    def grant(self, name: str, grants: Iterable[str]) -> Client:
        validate_client(name)
        new = {validate_grant(g) for g in grants}
        with file_lock(self.file):
            data = self._load()
            entry = data["clients"].setdefault(
                name, {"grants": [], "created": utcnow()}
            )
            entry["grants"] = sorted(set(entry["grants"]) | new)
            self._save(data)
        return _client(name, entry)

    def revoke(self, name: str, grants: Iterable[str] = ()) -> Client | None:
        """Remove some grants, or the whole client (grants and token) if none are given."""
        validate_client(name)
        drop = set(grants)
        with file_lock(self.file):
            data = self._load()
            entry = data["clients"].get(name)
            if entry is None:
                raise VaultError(f"Unknown client {name!r}")
            if not drop:
                del data["clients"][name]
                self._save(data)
                return None
            entry["grants"] = sorted(set(entry["grants"]) - drop)
            self._save(data)
        return _client(name, entry)

    def issue_token(self, name: str, token_file: Path) -> None:
        """Create a new bearer token for ``name`` and write it to ``token_file`` (0600)."""
        validate_client(name)
        token = secrets.token_urlsafe(32)
        with file_lock(self.file):
            data = self._load()
            entry = data["clients"].get(name)
            if entry is None:
                raise VaultError(f"Unknown client {name!r}; grant it something first")
            atomic_write(Path(token_file), (token + "\n").encode(), mode=0o600)
            entry["token_sha256"] = _hash_token(token)
            entry["token_issued"] = utcnow()
            self._save(data)


def _client(name: str, entry: dict) -> Client:
    return Client(
        name=name,
        grants=tuple(entry.get("grants", ())),
        created=entry.get("created", ""),
        has_token=bool(entry.get("token_sha256")),
    )
