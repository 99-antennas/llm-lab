from __future__ import annotations

from pathlib import Path

import pytest
from labcore.config import ConfigManager, ConfigManagerError
from labcore.secrets import SecretResolver

CONFIG = """
svc:
  - name: plain
    type: value
    value: 42
  - name: from_env
    type: environment
    env_var: LABCORE_TEST_VALUE
  - name: implicit_env
    type: environment
    default: fallback
  - name: password
    type: secret
    secret_ref: env://LABCORE_TEST_PASSWORD
other:
  - name: x
    type: value
    value: y
"""


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "master_config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    return path


def test_resolves_value_environment_and_secret_entries(config_path, monkeypatch):
    monkeypatch.setenv("LABCORE_TEST_VALUE", "env-value")
    monkeypatch.delenv("SVC_IMPLICIT_ENV", raising=False)
    monkeypatch.setenv("LABCORE_TEST_PASSWORD", "hunter2")
    cfg = ConfigManager(config_path=config_path).load_service("svc")
    assert cfg == {
        "plain": 42,
        "from_env": "env-value",
        "implicit_env": "fallback",
        "password": "hunter2",
    }


def test_implicit_env_var_name_is_service_and_name(config_path, monkeypatch):
    monkeypatch.setenv("LABCORE_TEST_VALUE", "v")
    monkeypatch.setenv("SVC_IMPLICIT_ENV", "set")
    monkeypatch.setenv("LABCORE_TEST_PASSWORD", "p")
    assert (
        ConfigManager(config_path=config_path).load_service("svc")["implicit_env"]
        == "set"
    )


def test_load_all_services(config_path, monkeypatch):
    monkeypatch.setenv("LABCORE_TEST_VALUE", "v")
    monkeypatch.setenv("LABCORE_TEST_PASSWORD", "p")
    assert set(ConfigManager(config_path=config_path).load()) == {"svc", "other"}


def test_default_secret_manager_is_scheme_resolver(config_path):
    assert isinstance(
        ConfigManager(config_path=config_path).secret_manager, SecretResolver
    )


def test_missing_environment_variable(config_path, monkeypatch):
    monkeypatch.delenv("LABCORE_TEST_VALUE", raising=False)
    with pytest.raises(ConfigManagerError, match="LABCORE_TEST_VALUE"):
        ConfigManager(config_path=config_path).load_service("svc")


def test_secret_errors_are_wrapped(config_path, monkeypatch):
    monkeypatch.setenv("LABCORE_TEST_VALUE", "v")
    monkeypatch.delenv("LABCORE_TEST_PASSWORD", raising=False)
    with pytest.raises(ConfigManagerError, match="svc.password"):
        ConfigManager(config_path=config_path).load_service("svc")


def test_injected_secret_manager(tmp_path: Path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "n:\n  - name: s\n    type: secret\n    secret_ref: gsm://p/s/latest\n",
        encoding="utf-8",
    )

    class Fake:
        def get_secret(self, ref: str) -> str:
            return f"fake:{ref}"

    cfg = ConfigManager(config_path=path, secret_manager=Fake()).load_service("n")
    assert cfg == {"s": "fake:gsm://p/s/latest"}


@pytest.mark.parametrize(
    "content, message",
    [
        ("- a\n- b\n", "mapping"),
        ("svc: notalist\n", "list of entries"),
        ("svc:\n  - name: s\n    type: secret\n", "Missing secret_ref"),
        ("svc:\n  - name: s\n    type: bogus\n", "Unsupported entry type"),
    ],
)
def test_invalid_configs(tmp_path: Path, content, message):
    path = tmp_path / "c.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigManagerError, match=message):
        ConfigManager(config_path=path).load()


def test_missing_file_and_unknown_service(tmp_path: Path, config_path):
    with pytest.raises(ConfigManagerError, match="not found"):
        ConfigManager(config_path=tmp_path / "nope.yaml").load()
    with pytest.raises(ConfigManagerError, match="not defined"):
        ConfigManager(config_path=config_path).load_service("missing")
