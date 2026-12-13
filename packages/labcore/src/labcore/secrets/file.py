"""Encrypted local vault backend (``file://``). Not implemented yet.

Planned (ARCHITECTURE.md §2): an age/libsodium-encrypted local vault for customers who use
neither GSM nor an OS keychain.
"""

from __future__ import annotations

from dataclasses import dataclass

from labcore.secrets.base import split_ref


@dataclass
class FileSecretBackend:
    def get_secret(self, secret_ref: str) -> str:
        split_ref(secret_ref, "file")
        raise NotImplementedError(
            "file:// secret references (encrypted local vault) are not implemented yet; "
            "use keychain://<service>/<account>, env://<VAR> or gsm://... instead"
        )
