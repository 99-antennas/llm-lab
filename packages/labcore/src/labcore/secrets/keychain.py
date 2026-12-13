"""OS keychain backend (``keychain://<service>/<account>``) via the ``keyring`` library.

On macOS this reads generic passwords from the login Keychain (same item as
``security find-generic-password -s <service> -a <account>``). Install with
``labcore[keychain]``.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote

from labcore.secrets.base import SecretManagerError, split_ref


@dataclass
class KeychainSecretBackend:
    def get_secret(self, secret_ref: str) -> str:
        service, account = self._parse_ref(secret_ref)
        try:
            import keyring
        except ImportError as exc:
            raise SecretManagerError(
                "keychain:// references need the 'keyring' package (pip install labcore[keychain])"
            ) from exc

        try:
            value = keyring.get_password(service, account)
        except Exception as exc:
            raise SecretManagerError(
                f"Failed to read secret from keychain: {secret_ref}"
            ) from exc

        if value is None:
            raise SecretManagerError(f"Keychain item not found: {secret_ref}")
        value = value.strip()
        if not value:
            raise SecretManagerError(
                f"Secret reference resolved to empty value: {secret_ref}"
            )
        return value

    @staticmethod
    def _parse_ref(secret_ref: str) -> tuple[str, str]:
        path = split_ref(secret_ref, "keychain").strip("/")
        parts = path.split("/")
        if len(parts) != 2 or not all(parts):
            raise SecretManagerError("Use keychain://<service>/<account>")
        # Allow percent-encoding for services/accounts containing '/' or spaces.
        return unquote(parts[0]), unquote(parts[1])
