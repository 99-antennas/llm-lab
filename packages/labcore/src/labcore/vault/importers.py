"""User-initiated importers into the vault: macOS Keychain, 1Password, .env files, GSM.

Each importer yields :class:`Candidate` objects whose value is fetched lazily, only after the
user has said yes to that item (so 1Password / Keychain don't prompt for skipped items).
Importers never write anything themselves; the CLI asks per item and calls ``Vault.add``.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from labcore.vault.store import VaultError

Runner = Callable[[Sequence[str]], str]


@dataclass
class Candidate:
    source: str  # human description shown when asking, never the value
    suggested_name: str
    fetch: Callable[[], str]


def suggest_name(raw: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._:-]+", "-", raw.strip()).strip("-._:").lower()
    return (name or "secret")[:128]


# --- macOS Keychain (explicit items only; we never enumerate the keychain) --------------------


def from_keychain(items: Sequence[str]) -> Iterator[Candidate]:
    """``items`` are ``service/account`` pairs the user named on the command line."""
    for item in items:
        service, sep, account = item.partition("/")
        if not sep or not service or not account:
            raise VaultError(f"Keychain items are service/account, got {item!r}")

        def fetch(service: str = service, account: str = account) -> str:
            try:
                import keyring  # same library and item lookup as keychain://
            except ImportError as exc:
                raise VaultError("Importing from the keychain needs 'keyring'") from exc
            value = keyring.get_password(service, account)
            if value is None:
                raise VaultError(f"Keychain item not found: {service}/{account}")
            return value.strip()

        yield Candidate(f"keychain {service}/{account}", suggest_name(service), fetch)


# --- 1Password via the `op` CLI ----------------------------------------------------------------


def run_command(argv: Sequence[str]) -> str:
    try:
        result = subprocess.run(list(argv), check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise VaultError(f"{argv[0]!r} not found on PATH") from exc
    except subprocess.CalledProcessError as exc:
        # stderr from op is about auth/lookup failures, not values.
        raise VaultError(
            f"{shlex.join(argv[:3])} failed: {exc.stderr.strip()}"
        ) from exc
    return result.stdout


def from_1password(
    *,
    vault: str | None = None,
    tags: str | None = None,
    field: str = "password",
    runner: Runner | None = None,
) -> Iterator[Candidate]:
    run = runner or run_command
    argv = ["op", "item", "list", "--format", "json"]
    if vault:
        argv += ["--vault", vault]
    if tags:
        argv += ["--tags", tags]
    items = json.loads(run(argv) or "[]")
    for item in items:
        item_id = item["id"]
        vault_id = item.get("vault", {}).get("id") or vault
        title = item.get("title") or item_id
        ref = f"op://{vault_id}/{item_id}/{field}"

        def fetch(ref: str = ref) -> str:
            return run(["op", "read", "--no-newline", ref]).strip()

        vault_name = item.get("vault", {}).get("name") or vault_id
        yield Candidate(
            f"1password {vault_name}/{title} [{field}]", suggest_name(title), fetch
        )


# --- .env files --------------------------------------------------------------------------------

_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def parse_env_file(text: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if not match:
            continue
        key, raw = match.groups()
        raw = raw.strip()
        if raw[:1] in ("'", '"'):
            quote = raw[0]
            end = raw.find(quote, 1)
            value = raw[1:end] if end != -1 else raw[1:]
            if quote == '"':
                value = value.replace("\\n", "\n").replace('\\"', '"')
        else:
            value = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
        if value:
            pairs.append((key, value))
    return pairs


def from_env_file(path: Path) -> Iterator[Candidate]:
    for key, value in parse_env_file(Path(path).read_text(encoding="utf-8")):
        yield Candidate(
            f"{Path(path).name} {key}", suggest_name(key), lambda v=value: v
        )


# --- Google Secret Manager ---------------------------------------------------------------------


def from_gsm(
    *,
    refs: Sequence[str] = (),
    project: str | None = None,
    list_secrets: Callable[[str], list[str]] | None = None,
    read: Callable[[str], str] | None = None,
) -> Iterator[Candidate]:
    """Import explicit ``gsm://`` refs and/or every secret's latest version in ``project``."""
    from labcore.secrets.gsm import GoogleSecretManager

    read = read or GoogleSecretManager().get_secret
    all_refs = list(refs)
    if project:
        lister = list_secrets or _gsm_list_secrets
        all_refs += [f"gsm://{project}/{secret}/latest" for secret in lister(project)]
    for ref in all_refs:
        resource = GoogleSecretManager._parse_ref(ref)
        secret_id = resource.split("/")[3]
        yield Candidate(
            f"gsm {resource}", suggest_name(secret_id), lambda r=ref: read(r)
        )


def _gsm_list_secrets(project: str) -> list[str]:  # pragma: no cover - needs real GSM
    import os

    from google.cloud import secretmanager
    from google.oauth2 import service_account

    keyfile = os.getenv("GOOGLE_CLOUD_SM_KEYFILE")
    if not keyfile:
        raise VaultError("Missing GOOGLE_CLOUD_SM_KEYFILE for listing GSM secrets")
    client = secretmanager.SecretManagerServiceClient(
        credentials=service_account.Credentials.from_service_account_file(keyfile)
    )
    return [
        s.name.split("/")[-1] for s in client.list_secrets(parent=f"projects/{project}")
    ]
