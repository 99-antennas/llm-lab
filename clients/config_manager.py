"""Re-export of ConfigManager, which now lives in labcore (packages/labcore)."""

from labcore.config import ConfigEntry, ConfigManager, ConfigManagerError

__all__ = ["ConfigEntry", "ConfigManager", "ConfigManagerError"]
