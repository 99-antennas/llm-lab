"""`labcore vault ...` CLI flows and (mocked) importers. Values only via stdin, never argv."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys

import pytest
from labcore import cli
from labcore.secrets import GoogleSecretManager
from labcore.vault import AuditLog, ClientRegistry, Vault, importers

SYNTHETIC = "synthetic-cli-value-9b1c"


@pytest.fixture
def run(monkeypatch, capsys):
    def _run(*argv: str, stdin: str = "", answers: list[str] | None = None):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        queue = list(answers or [])
        monkeypatch.setattr(cli, "_ask", lambda prompt: queue.pop(0))
        code = cli.main(["vault", *argv])
        out, err = capsys.readouterr()
        assert not queue, f"unused answers: {queue}"
        return code, out, err

    return _run


@pytest.fixture
def initialized(run):
    assert run("init")[0] == 0
    return run


def test_init_add_list_never_prints_values(initialized, isolated_labcore_home):
    run = initialized
    code, out, _ = run(
        "add", "google-drive", "-s", "google-drive:readonly", stdin=SYNTHETIC + "\n"
    )
    assert code == 0
    assert Vault().get("google-drive") == SYNTHETIC  # trailing newline stripped
    code, out, _ = run("list")
    assert code == 0
    assert "google-drive" in out and "google-drive:readonly" in out
    assert SYNTHETIC not in out
    assert ("labcore-vault", "default") in isolated_labcore_home.items


def test_init_twice_fails(initialized):
    code, _, err = initialized("init")
    assert code == 1 and "already exists" in err


def test_add_requires_value_and_force_to_replace(initialized):
    run = initialized
    assert run("add", "x", stdin="")[0] == 1
    assert run("add", "x", stdin="v1")[0] == 0
    code, _, err = run("add", "x", stdin="v2")
    assert code == 1 and "already exists" in err
    assert run("add", "x", "--force", stdin="v2")[0] == 0
    assert Vault().get("x") == "v2"


def test_value_is_not_accepted_on_argv(initialized):
    with pytest.raises(SystemExit):
        initialized("add", "x", SYNTHETIC)


def test_profiles_are_separate(run, isolated_labcore_home):
    assert run("--profile", "work", "init")[0] == 0
    assert run("--profile", "work", "add", "k", stdin=SYNTHETIC)[0] == 0
    assert ("labcore-vault", "work") in isolated_labcore_home.items
    code, _, err = run("list")
    assert code == 1 and "init" in err


def test_rotate_and_rotate_reminders(initialized):
    run = initialized
    run("add", "old", stdin="v1")
    assert run("rotate", "old", stdin="v2")[0] == 0
    assert Vault().get("old") == "v2"
    code, out, _ = run("rotate-reminders", "--days", "0")
    assert code == 0 and "old" in out and "v2" not in out
    code, out, _ = run("rotate-reminders")
    assert "No secrets older than 90 days" in out
    assert run("rotate", "missing", stdin="x")[0] == 2


def test_set_scopes(initialized):
    initialized("add", "s", stdin="v")
    assert initialized("set-scopes", "s", "a:read", "b:write")[0] == 0
    assert Vault().info("s").scopes == ("a:read", "b:write")


def test_grant_revoke_clients_and_token_file(initialized, tmp_path):
    run = initialized
    token_file = tmp_path / "tok" / "archiver.token"
    code, out, _ = run(
        "grant", "archiver", "google-drive:readonly", "--token-file", str(token_file)
    )
    assert code == 0
    token = token_file.read_text().strip()
    assert token and token not in out
    assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(ClientRegistry().file).st_mode) == 0o600
    _, out, _ = run("clients")
    assert "archiver" in out and "google-drive:readonly" in out and "token" in out
    assert run("grant", "archiver", "secret:extra")[0] == 0
    assert ClientRegistry().get("archiver").grants == (
        "google-drive:readonly",
        "secret:extra",
    )
    assert run("revoke", "archiver", "secret:extra")[0] == 0
    assert ClientRegistry().get("archiver").grants == ("google-drive:readonly",)
    assert run("revoke", "archiver")[0] == 0
    assert ClientRegistry().get("archiver") is None
    assert run("revoke", "archiver")[0] == 1
    assert run("grant", "Bad Name", "x:y")[0] == 1


def test_log_filters(initialized):
    audit = AuditLog()
    audit.record(client="archiver", secret="a", allowed=True, transport="unix")
    audit.record(client="archiver", secret="b", allowed=False, reason="not_granted")
    audit.record(client="hermes", secret="c", allowed=True)
    _, out, _ = initialized("log")
    assert out.count("\n") == 3
    _, out, _ = initialized("log", "--denied")
    assert "DENIED (not_granted)" in out and out.count("\n") == 1
    _, out, _ = initialized("log", "--client", "hermes")
    assert " c " in out and out.count("\n") == 1
    _, out, _ = initialized("log", "--limit", "1")
    assert out.count("\n") == 1


def test_exec_injects_env_without_printing(initialized, monkeypatch):
    initialized("add", "api", stdin=SYNTHETIC)
    seen = {}

    def fake_exec(file, argv, env):
        seen.update(file=file, argv=argv, value=env["API_KEY"])

    monkeypatch.setattr(cli.os, "execvpe", fake_exec)
    code, out, err = initialized("exec", "-e", "API_KEY=api", "--", "env")
    assert code == 0
    assert seen == {"file": "env", "argv": ["env"], "value": SYNTHETIC}
    assert SYNTHETIC not in out + err
    assert [e["client"] for e in AuditLog().entries()] == ["local"]
    assert initialized("exec", "-e", "API_KEY=missing", "--", "env")[0] == 1


def test_console_script_entry_point(tmp_path):
    env = {**os.environ, "LABCORE_HOME": str(tmp_path / "h")}
    result = subprocess.run(
        [sys.executable, "-m", "labcore.cli", "vault", "--help"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert "rotate-reminders" in result.stdout


# --- importers ------------------------------------------------------------------------------


def test_import_env_file_asks_per_item(initialized, tmp_path):
    env_file = tmp_path / "sample.env"
    env_file.write_text(
        "# comment\n"
        "export OPENAI_API_KEY=synthetic-a  # trailing comment\n"
        'SLACK_TOKEN="synthetic b"\n'
        "SKIP_ME='synthetic-c'\n"
        "EMPTY=\n"
    )
    code, out, _ = initialized(
        "import",
        "--from",
        "env-file",
        "--path",
        str(env_file),
        "-s",
        "dev:read",
        answers=["y", "", "y", "slack", "n"],
    )
    assert code == 0
    assert "Imported 2, skipped 1" in out
    v = Vault()
    assert v.get("openai_api_key") == "synthetic-a"
    assert v.get("slack") == "synthetic b"
    assert v.info("slack").scopes == ("dev:read",)
    assert "skip_me" not in {i.name for i in v.list()}
    assert "synthetic" not in out


def test_import_skips_existing_unless_overwrite(initialized, tmp_path):
    initialized("add", "token", stdin="original")
    env_file = tmp_path / "x.env"
    env_file.write_text("TOKEN=replacement\n")
    _, _, err = initialized(
        "import", "--from", "env-file", "--path", str(env_file), answers=["y", ""]
    )
    assert "already exists" in err and Vault().get("token") == "original"
    initialized(
        "import",
        "--from",
        "env-file",
        "--path",
        str(env_file),
        "--overwrite",
        answers=["y", ""],
    )
    assert Vault().get("token") == "replacement"


def test_import_1password_shells_out_to_op_mocked(initialized, monkeypatch):
    calls: list[list[str]] = []
    items = [
        {"id": "item1", "title": "GitHub Token", "vault": {"id": "v1", "name": "Dev"}},
        {"id": "item2", "title": "Bank", "vault": {"id": "v1", "name": "Dev"}},
    ]

    def fake_runner(argv):
        calls.append(list(argv))
        if argv[:3] == ["op", "item", "list"]:
            return json.dumps(items)
        if argv[:2] == ["op", "read"]:
            return "synthetic-op-value\n"
        raise AssertionError(argv)

    monkeypatch.setattr(importers, "run_command", fake_runner)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/op")
    code, out, _ = initialized(
        "import", "--from", "1password", "--op-vault", "Dev", answers=["y", "", "n"]
    )
    assert code == 0
    assert Vault().get("github-token") == "synthetic-op-value"
    assert calls[0] == ["op", "item", "list", "--format", "json", "--vault", "Dev"]
    # The skipped item's value was never read.
    assert calls[1:] == [["op", "read", "--no-newline", "op://v1/item1/password"]]
    assert "synthetic-op-value" not in out


def test_import_1password_requires_op(initialized, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    code, _, err = initialized("import", "--from", "1password")
    assert code == 1 and "'op'" in err


def test_op_failures_become_vault_errors(monkeypatch):
    def failing(*a, **k):
        raise subprocess.CalledProcessError(1, ["op"], stderr="not signed in")

    monkeypatch.setattr(importers.subprocess, "run", failing)
    with pytest.raises(importers.VaultError, match="not signed in"):
        importers.run_command(["op", "item", "list"])


def test_import_keychain_named_items_only(initialized, isolated_labcore_home):
    isolated_labcore_home.items[("openai", "me")] = "synthetic-kc"
    code, _, err = initialized(
        "import",
        "--from",
        "keychain",
        "--item",
        "openai/me",
        "--item",
        "absent/x",
        answers=["y", "", "y", ""],
    )
    assert code == 0
    assert Vault().get("openai") == "synthetic-kc"
    assert "not found" in err
    assert initialized("import", "--from", "keychain")[0] == 1


def test_import_gsm_refs_and_project_mocked(initialized, monkeypatch):
    monkeypatch.setattr(
        GoogleSecretManager,
        "get_secret",
        lambda self, ref: f"synthetic:{ref.split('/')[3]}",
    )
    monkeypatch.setattr(importers, "_gsm_list_secrets", lambda project: ["listed-one"])
    code, _, _ = initialized(
        "import",
        "--from",
        "gsm",
        "--gsm-ref",
        "gsm://proj/explicit/3",
        "--gsm-project",
        "proj",
        answers=["y", "", "y", "renamed"],
    )
    assert code == 0
    v = Vault()
    assert v.get("explicit") == "synthetic:explicit"
    assert v.get("renamed") == "synthetic:listed-one"


def test_parse_env_file_edge_cases():
    pairs = importers.parse_env_file(
        'A=1\nexport B = "two words"\nC=\'x#y\'\nD=val # c\nnot a line\n# E=no\nF="a\\nb"\n'
    )
    assert pairs == [
        ("A", "1"),
        ("B", "two words"),
        ("C", "x#y"),
        ("D", "val"),
        ("F", "a\nb"),
    ]
