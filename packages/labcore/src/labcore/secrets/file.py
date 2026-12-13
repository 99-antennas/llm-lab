"""Encrypted local vault backend (``file://<secret-name>``).

Reads directly from the age-encrypted vault on this machine (see ``labcore.vault``); the
vault key comes from the OS keychain, so no network call is made. The vault file is
``LABCORE_VAULT_PATH`` or ``<app-data>/labcore/vaults/<LABCORE_VAULT_PROFILE|default>.age``.
Each read is recorded in the audit log as client ``local``.

Containers should use ``agent://<secret-name>`` instead, which goes through the scoped
vault agent. Requires ``labcore[vault]``; nothing beyond the stdlib is imported until a
secret is read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from labcore.secrets.base import SecretManagerError, split_ref


@dataclass
class FileSecretBackend:
    vault: Any = None  # a labcore.vault.Vault; created from the environment when None
    audit: Any = None  # a labcore.vault.AuditLog; the default log when None
    client: str = "local"
    _default_vault: Any = field(default=None, init=False, repr=False)

    def get_secret(self, secret_ref: str) -> str:
        name = split_ref(secret_ref, "file").strip("/")
        if not name or "/" in name or "#" in name:
            raise SecretManagerError(
                "Use file://<secret-name> (the vault path comes from LABCORE_VAULT_PATH)"
            )
        from labcore.vault.audit import AuditLog
        from labcore.vault.store import SecretNotFound, Vault, VaultError

        vault = self.vault or self._default_vault
        if vault is None:
            try:
                vault = self._default_vault = Vault()
            except ValueError as exc:
                raise SecretManagerError(str(exc)) from exc
        audit = self.audit or AuditLog()
        try:
            value = vault.get(name)
        except SecretNotFound as exc:
            audit.record(
                client=self.client, secret=name, allowed=False, reason="not_found"
            )
            raise SecretManagerError(
                f"Secret not found in local vault: {secret_ref}"
            ) from exc
        except VaultError as exc:
            raise SecretManagerError(
                f"Local vault error for {secret_ref}: {exc}"
            ) from exc
        audit.record(client=self.client, secret=name, allowed=True)
        value = value.strip()
        if not value:
            raise SecretManagerError(
                f"Secret reference resolved to empty value: {secret_ref}"
            )
        return value
