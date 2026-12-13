"""Environment variable backend (``env://VAR``)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from labcore.secrets.base import SecretManagerError, split_ref

_VAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass
class EnvSecretBackend:
    def get_secret(self, secret_ref: str) -> str:
        name = self._parse_ref(secret_ref)
        value = os.getenv(name)
        if value is None:
            raise SecretManagerError(f"Environment variable not set: {name}")
        value = value.strip()
        if not value:
            raise SecretManagerError(
                f"Secret reference resolved to empty value: {secret_ref}"
            )
        return value

    @staticmethod
    def _parse_ref(secret_ref: str) -> str:
        name = split_ref(secret_ref, "env").strip("/")
        if not _VAR_NAME.match(name):
            raise SecretManagerError("Use env://<VARIABLE_NAME>")
        return name
