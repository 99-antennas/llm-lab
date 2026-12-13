"""Re-export of the GSM backend, which now lives in labcore (packages/labcore)."""

from labcore.secrets.base import SecretManagerError
from labcore.secrets.gsm import GoogleSecretManager

__all__ = ["GoogleSecretManager", "SecretManagerError"]
