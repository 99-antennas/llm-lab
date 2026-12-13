"""Local credential vault: age-encrypted file, keychain-held key, scoped agent, audit log.

See ``packages/labcore/VAULT.md``. Requires ``labcore[vault]`` (pyrage, keyring).
"""

from labcore.vault.audit import AuditLog
from labcore.vault.clients import Client, ClientRegistry
from labcore.vault.store import (
    KeyringKeyStore,
    KeyStore,
    MemoryKeyStore,
    SecretInfo,
    SecretNotFound,
    Vault,
    VaultError,
    VaultNotInitialized,
)

__all__ = [
    "AuditLog",
    "Client",
    "ClientRegistry",
    "KeyStore",
    "KeyringKeyStore",
    "MemoryKeyStore",
    "SecretInfo",
    "SecretNotFound",
    "Vault",
    "VaultError",
    "VaultNotInitialized",
]
