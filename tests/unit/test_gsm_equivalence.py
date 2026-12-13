"""gsm:// behaviour must match the pre-labcore clients/secret_manager.py exactly.

Expected strings are copied from ``git show main:clients/secret_manager.py`` (before the move
to packages/labcore). Everything is faked; Google Secret Manager is never called.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from clients.config_manager import ConfigManager, ConfigManagerError
from clients.secret_manager import GoogleSecretManager, SecretManagerError

FULL = "Use gsm://projects/<project>/secrets/<secret>/versions/<version>"
SHORT = "Use gsm://<project>/<secret>/<version> or full projects/... format"
SENTINEL = "s3cr3t-SENTINEL-value"


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("gsm://p/s/latest", "projects/p/secrets/s/versions/latest"),
        ("gsm://p/s/3/", "projects/p/secrets/s/versions/3"),
        ("gsm:///p/s/3", "projects/p/secrets/s/versions/3"),
        ("gsm://projects/p/secrets/s/versions/1", "projects/p/secrets/s/versions/1"),
        ("gsm://projects/p/secrets/s/versions/1/", "projects/p/secrets/s/versions/1"),
        # A 3-part short ref whose project is literally "projects" is not the full form.
        ("gsm://projectsX/s/1", "projects/projectsX/secrets/s/versions/1"),
    ],
)
def test_gsm_parse_ok(ref, expected):
    assert GoogleSecretManager._parse_ref(ref) == expected


@pytest.mark.parametrize(
    ("ref", "message"),
    [
        ("gsm:/p/s/1", "Secret reference must start with gsm://"),
        ("GSM://p/s/1", "Secret reference must start with gsm://"),
        (" gsm://p/s/1", "Secret reference must start with gsm://"),
        ("env://X", "Secret reference must start with gsm://"),
        ("gsm://", "Invalid gsm reference"),
        ("gsm:////", "Invalid gsm reference"),
        ("gsm://projects/p/secrets/s/versions", FULL),
        ("gsm://projects/p/secret/s/versions/1", FULL),
        ("gsm://projects/p/secrets/s/version/1", FULL),
        ("gsm://projects/p/secrets/s/versions/1/extra", FULL),
        ("gsm://p/s", SHORT),
        ("gsm://p/s/1/2", SHORT),
        ("gsm://p", SHORT),
    ],
)
def test_gsm_parse_error_messages_unchanged(ref, message):
    with pytest.raises(SecretManagerError) as info:
        GoogleSecretManager._parse_ref(ref)
    assert str(info.value) == message


def _fake_gsm(
    monkeypatch, *, payload: bytes | None = None, error: Exception | None = None
):
    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def access_secret_version(self, name: str):
            if error is not None:
                raise error
            response = type("R", (), {})()
            response.payload = type("P", (), {"data": payload})()
            return response

    monkeypatch.setenv("GOOGLE_CLOUD_SM_KEYFILE", "/nonexistent/fake-sa.json")
    monkeypatch.setattr(
        "google.oauth2.service_account.Credentials.from_service_account_file",
        lambda _: object(),
    )
    monkeypatch.setattr(
        "google.cloud.secretmanager.SecretManagerServiceClient", FakeClient
    )


def test_gsm_fetch_failure_message_unchanged_and_hides_cause_text(monkeypatch):
    _fake_gsm(monkeypatch, error=RuntimeError(f"backend said {SENTINEL}"))
    with pytest.raises(SecretManagerError) as info:
        GoogleSecretManager().get_secret("gsm://p/s/latest")
    assert str(info.value) == "Failed to read secret from GSM: gsm://p/s/latest"
    assert isinstance(info.value.__cause__, RuntimeError)


def test_gsm_empty_value_message_unchanged(monkeypatch):
    _fake_gsm(monkeypatch, payload=b" \n")
    with pytest.raises(SecretManagerError) as info:
        GoogleSecretManager().get_secret("gsm://p/s/latest")
    assert (
        str(info.value) == "Secret reference resolved to empty value: gsm://p/s/latest"
    )


def test_gsm_non_utf8_payload_is_wrapped(monkeypatch):
    _fake_gsm(monkeypatch, payload=b"\xff\xfe")
    with pytest.raises(SecretManagerError, match="^Failed to read secret from GSM: "):
        GoogleSecretManager().get_secret("gsm://p/s/latest")


def _config(tmp_path: Path, ref: str) -> Path:
    path = tmp_path / "master_config.yaml"
    path.write_text(
        f"svc:\n  - name: token\n    type: secret\n    secret_ref: {ref}\n",
        encoding="utf-8",
    )
    return path


def test_config_manager_gsm_resolution_and_error_wrapping(tmp_path, monkeypatch):
    _fake_gsm(monkeypatch, payload=f" {SENTINEL}\n".encode())
    assert ConfigManager(config_path=_config(tmp_path, "gsm://p/s/1")).load_service(
        "svc"
    ) == {"token": SENTINEL}

    _fake_gsm(monkeypatch, error=RuntimeError(SENTINEL))
    with pytest.raises(ConfigManagerError) as info:
        ConfigManager(config_path=_config(tmp_path, "gsm://p/s/1")).load_service("svc")
    assert str(info.value) == (
        "Unable to resolve secret for 'svc.token' from 'gsm://p/s/1': "
        "Failed to read secret from GSM: gsm://p/s/1"
    )
    assert SENTINEL not in str(info.value)


def test_config_manager_bad_gsm_ref_message_unchanged(tmp_path):
    with pytest.raises(ConfigManagerError) as info:
        ConfigManager(config_path=_config(tmp_path, "gsm://p/s")).load_service("svc")
    assert str(info.value) == (
        f"Unable to resolve secret for 'svc.token' from 'gsm://p/s': {SHORT}"
    )
