from __future__ import annotations

from typing import Protocol, runtime_checkable


class SecretManagerError(RuntimeError):
    pass


@runtime_checkable
class SecretBackend(Protocol):
    """Anything that can turn a secret reference URI into its value."""

    def get_secret(self, secret_ref: str) -> str: ...


def split_ref(secret_ref: str, scheme: str) -> str:
    """Return the part of ``secret_ref`` after ``<scheme>://`` or raise."""
    prefix = f"{scheme}://"
    if not secret_ref.startswith(prefix):
        raise SecretManagerError(f"Secret reference must start with {prefix}")
    return secret_ref[len(prefix) :]
