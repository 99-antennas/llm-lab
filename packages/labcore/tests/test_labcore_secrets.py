from __future__ import annotations

import sys
import types

import pytest
from labcore.secrets import (
    EnvSecretBackend,
    FileSecretBackend,
    GoogleSecretManager,
    KeychainSecretBackend,
    SecretManagerError,
    SecretResolver,
    get_secret,
)

# --- gsm:// (Google Secret Manager is always mocked; never called for real) -----------------


def test_gsm_parses_short_and_full_ref_formats():
    assert (
        GoogleSecretManager._parse_ref("gsm://project-1/secret-name/latest")
        == "projects/project-1/secrets/secret-name/versions/latest"
    )
    assert (
        GoogleSecretManager._parse_ref(
            "gsm://projects/project-1/secrets/secret-name/versions/3"
        )
        == "projects/project-1/secrets/secret-name/versions/3"
    )


@pytest.mark.parametrize(
    "ref",
    [
        "not-gsm-ref",
        "gsm://",
        "gsm://project-1/secret-name",
        "gsm://projects/project-1/secret/secret-name/versions/1",
    ],
)
def test_gsm_rejects_bad_refs(ref):
    with pytest.raises(SecretManagerError):
        GoogleSecretManager._parse_ref(ref)


def _fake_gsm(monkeypatch, payload: bytes, seen: list[str]):
    class FakePayload:
        data = payload

    class FakeResponse:
        pass

    FakeResponse.payload = FakePayload  # type: ignore[attr-defined]

    class FakeClient:
        def __init__(self, **kwargs):
            assert "credentials" in kwargs

        def access_secret_version(self, name: str):
            seen.append(name)
            return FakeResponse()

    monkeypatch.setenv("GOOGLE_CLOUD_SM_KEYFILE", "/nonexistent/fake-sa.json")
    monkeypatch.setattr(
        "google.oauth2.service_account.Credentials.from_service_account_file",
        lambda _: object(),
    )
    monkeypatch.setattr(
        "google.cloud.secretmanager.SecretManagerServiceClient", FakeClient
    )


def test_gsm_fetches_and_strips_secret(monkeypatch):
    seen: list[str] = []
    _fake_gsm(monkeypatch, b" secret-value\n", seen)
    assert GoogleSecretManager().get_secret("gsm://p/s/latest") == "secret-value"
    assert seen == ["projects/p/secrets/s/versions/latest"]


def test_gsm_empty_value_is_an_error(monkeypatch):
    _fake_gsm(monkeypatch, b"  ", [])
    with pytest.raises(SecretManagerError, match="empty"):
        GoogleSecretManager().get_secret("gsm://p/s/latest")


def test_gsm_requires_keyfile(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_SM_KEYFILE", raising=False)
    with pytest.raises(SecretManagerError, match="GOOGLE_CLOUD_SM_KEYFILE"):
        GoogleSecretManager().get_secret("gsm://p/s/latest")


# --- keychain:// (keyring is replaced by a fake module) --------------------------------------


@pytest.fixture
def fake_keyring(monkeypatch):
    store: dict[tuple[str, str], str] = {}
    module = types.ModuleType("keyring")
    module.get_password = lambda service, account: store.get((service, account))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", module)
    return store


def test_keychain_reads_service_and_account(fake_keyring):
    fake_keyring[("archiver", "db-password")] = "pw\n"
    assert KeychainSecretBackend().get_secret("keychain://archiver/db-password") == "pw"


def test_keychain_percent_decodes_parts(fake_keyring):
    fake_keyring[("my service", "a/b")] = "x"
    assert KeychainSecretBackend().get_secret("keychain://my%20service/a%2Fb") == "x"


def test_keychain_missing_item(fake_keyring):
    with pytest.raises(SecretManagerError, match="not found"):
        KeychainSecretBackend().get_secret("keychain://archiver/missing")


@pytest.mark.parametrize(
    "ref", ["keychain://only-service", "keychain://a/b/c", "keychain:///b"]
)
def test_keychain_rejects_bad_refs(fake_keyring, ref):
    with pytest.raises(SecretManagerError, match="keychain://<service>/<account>"):
        KeychainSecretBackend().get_secret(ref)


def test_keychain_backend_errors_are_wrapped(monkeypatch):
    module = types.ModuleType("keyring")

    def boom(service, account):
        raise RuntimeError("locked")

    module.get_password = boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", module)
    with pytest.raises(SecretManagerError, match="Failed to read"):
        KeychainSecretBackend().get_secret("keychain://a/b")


def test_keychain_without_keyring_installed(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)  # makes `import keyring` fail
    with pytest.raises(SecretManagerError, match="labcore\\[keychain\\]"):
        KeychainSecretBackend().get_secret("keychain://a/b")


# --- env:// ----------------------------------------------------------------------------------


def test_env_reads_variable(monkeypatch):
    monkeypatch.setenv("LABCORE_TEST_SECRET", "abc")
    assert EnvSecretBackend().get_secret("env://LABCORE_TEST_SECRET") == "abc"


def test_env_missing_and_empty(monkeypatch):
    monkeypatch.delenv("LABCORE_TEST_SECRET", raising=False)
    with pytest.raises(SecretManagerError, match="not set"):
        EnvSecretBackend().get_secret("env://LABCORE_TEST_SECRET")
    monkeypatch.setenv("LABCORE_TEST_SECRET", " ")
    with pytest.raises(SecretManagerError, match="empty"):
        EnvSecretBackend().get_secret("env://LABCORE_TEST_SECRET")


def test_env_rejects_invalid_names():
    with pytest.raises(SecretManagerError):
        EnvSecretBackend().get_secret("env://not a var")


# --- file:// (full coverage in test_vault_store.py) -------------------------------------------


@pytest.mark.parametrize("ref", ["file://", "file://a/b", "file://vault.age#db"])
def test_file_backend_rejects_bad_refs(ref):
    with pytest.raises(SecretManagerError, match="file://<secret-name>"):
        FileSecretBackend().get_secret(ref)


# --- resolver --------------------------------------------------------------------------------


def test_resolver_dispatches_by_scheme(monkeypatch, fake_keyring):
    monkeypatch.setenv("LABCORE_TEST_SECRET", "from-env")
    fake_keyring[("svc", "acct")] = "from-keychain"
    monkeypatch.setattr(
        GoogleSecretManager, "get_secret", lambda self, ref: f"gsm:{ref}"
    )

    resolver = SecretResolver()
    assert resolver.get_secret("env://LABCORE_TEST_SECRET") == "from-env"
    assert resolver.get_secret("keychain://svc/acct") == "from-keychain"
    assert resolver.get_secret("gsm://p/s/1") == "gsm:gsm://p/s/1"
    assert get_secret("env://LABCORE_TEST_SECRET") == "from-env"
    with pytest.raises(SecretManagerError, match="file://<secret-name>"):
        resolver.get_secret("file://vault#x")


@pytest.mark.parametrize("ref", ["plain-text", "vault://x/y", "://x"])
def test_resolver_rejects_unknown_or_missing_scheme(ref):
    with pytest.raises(SecretManagerError):
        SecretResolver().get_secret(ref)


def test_resolver_accepts_custom_backends():
    class Static:
        def get_secret(self, ref: str) -> str:
            return "static"

    assert (
        SecretResolver(backends={"static": Static()}).get_secret("static://x")
        == "static"
    )
