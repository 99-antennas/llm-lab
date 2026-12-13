from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from labcore.secrets.agent import AgentSecretBackend
from labcore.secrets.base import SecretBackend, SecretManagerError
from labcore.secrets.env import EnvSecretBackend
from labcore.secrets.file import FileSecretBackend
from labcore.secrets.gsm import GoogleSecretManager
from labcore.secrets.keychain import KeychainSecretBackend


def default_backends() -> dict[str, SecretBackend]:
    return {
        "gsm": GoogleSecretManager(),
        "keychain": KeychainSecretBackend(),
        "env": EnvSecretBackend(),
        "file": FileSecretBackend(),
        "agent": AgentSecretBackend(),
    }


@dataclass
class SecretResolver:
    """Dispatches a secret reference to a backend chosen by its URI scheme."""

    backends: Mapping[str, SecretBackend] = field(default_factory=default_backends)

    def get_secret(self, secret_ref: str) -> str:
        scheme, sep, _ = secret_ref.partition("://")
        if not sep or not scheme:
            raise SecretManagerError(
                "Secret reference must be a URI such as gsm://..., keychain://<service>/<account>"
                ", env://<VAR>, file://<name> or agent://<name>"
            )
        backend = self.backends.get(scheme)
        if backend is None:
            supported = ", ".join(f"{name}://" for name in sorted(self.backends))
            raise SecretManagerError(
                f"Unsupported secret scheme '{scheme}://' (supported: {supported})"
            )
        return backend.get_secret(secret_ref)


def get_secret(secret_ref: str) -> str:
    """Resolve ``secret_ref`` with the default backends."""
    return SecretResolver().get_secret(secret_ref)
