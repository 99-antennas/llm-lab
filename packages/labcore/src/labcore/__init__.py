"""Shared foundation for llm-lab and archiver: config, secret backends, local model client.

Attributes are imported lazily so that light consumers (e.g. the Hermes image, which only
ships the GSM backend and the stdlib) can ``import labcore.secrets.gsm`` without pulling in
pyyaml, pydantic or httpx.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__version__ = "0.1.0"

_EXPORTS: dict[str, str] = {
    "ConfigEntry": "labcore.config",
    "ConfigManager": "labcore.config",
    "ConfigManagerError": "labcore.config",
    "SecretBackend": "labcore.secrets",
    "AgentSecretBackend": "labcore.secrets",
    "SecretManagerError": "labcore.secrets",
    "SecretResolver": "labcore.secrets",
    "GoogleSecretManager": "labcore.secrets",
    "KeychainSecretBackend": "labcore.secrets",
    "EnvSecretBackend": "labcore.secrets",
    "FileSecretBackend": "labcore.secrets",
    "get_secret": "labcore.secrets",
    "AsyncModelClient": "labcore.models",
    "ModelClient": "labcore.models",
    "ModelClientError": "labcore.models",
    "ModelRegistry": "labcore.models",
    "ModelRegistryError": "labcore.models",
    "RoleConfig": "labcore.models",
}

__all__ = [
    "AgentSecretBackend",
    "AsyncModelClient",
    "ConfigEntry",
    "ConfigManager",
    "ConfigManagerError",
    "EnvSecretBackend",
    "FileSecretBackend",
    "GoogleSecretManager",
    "KeychainSecretBackend",
    "ModelClient",
    "ModelClientError",
    "ModelRegistry",
    "ModelRegistryError",
    "RoleConfig",
    "SecretBackend",
    "SecretManagerError",
    "SecretResolver",
    "__version__",
    "get_secret",
]


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module 'labcore' has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


if TYPE_CHECKING:  # pragma: no cover
    from labcore.config import ConfigEntry, ConfigManager, ConfigManagerError
    from labcore.models import (
        AsyncModelClient,
        ModelClient,
        ModelClientError,
        ModelRegistry,
        ModelRegistryError,
        RoleConfig,
    )
    from labcore.secrets import (
        AgentSecretBackend,
        EnvSecretBackend,
        FileSecretBackend,
        GoogleSecretManager,
        KeychainSecretBackend,
        SecretBackend,
        SecretManagerError,
        SecretResolver,
        get_secret,
    )
