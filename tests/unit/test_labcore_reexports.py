import labcore

from clients import config_manager, secret_manager


def test_clients_reexport_labcore_objects():
    assert config_manager.ConfigManager is labcore.ConfigManager
    assert config_manager.ConfigManagerError is labcore.ConfigManagerError
    assert secret_manager.GoogleSecretManager is labcore.GoogleSecretManager
    assert secret_manager.SecretManagerError is labcore.SecretManagerError
