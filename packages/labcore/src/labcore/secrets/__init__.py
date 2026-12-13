"""Secret backends selected by URI scheme: gsm://, keychain://, env://, file://, agent://.

Every module here imports only the stdlib at import time; backend libraries
(google-cloud-secret-manager, keyring, pyrage) are imported when a secret is read.
"""

from labcore.secrets.agent import AgentSecretBackend
from labcore.secrets.base import SecretBackend, SecretManagerError
from labcore.secrets.env import EnvSecretBackend
from labcore.secrets.file import FileSecretBackend
from labcore.secrets.gsm import GoogleSecretManager
from labcore.secrets.keychain import KeychainSecretBackend
from labcore.secrets.resolver import SecretResolver, default_backends, get_secret

__all__ = [
    "AgentSecretBackend",
    "EnvSecretBackend",
    "FileSecretBackend",
    "GoogleSecretManager",
    "KeychainSecretBackend",
    "SecretBackend",
    "SecretManagerError",
    "SecretResolver",
    "default_backends",
    "get_secret",
]
