"""Guards the Hermes image's GSM bootstrap (docker/Dockerfile.api, ``hermes`` stage).

The Hermes stage copies a handful of source files into /opt/hermes-gsm and runs
docker/hermes-secrets-init.py with a venv that only has google-cloud-secret-manager. These
tests rebuild that layout from the Dockerfile's own COPY lines and import it with ``python -S``
(stdlib only, no site-packages), so a new eager third-party import in labcore, or a missing
COPY line, fails here instead of at container start.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO / "docker" / "Dockerfile.api"
HERMES_ROOT = "/opt/hermes-gsm"


def _hermes_copies() -> list[tuple[str, str]]:
    stage: list[str] = []
    in_hermes = False
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        if line.upper().startswith("FROM "):
            in_hermes = line.split()[-1] == "hermes"
            continue
        if in_hermes:
            stage.append(line)
    copies = []
    for line in stage:
        match = re.match(r"^COPY\s+(?!--)(\S+)\s+(\S+)\s*$", line)
        if match and match.group(2).startswith(HERMES_ROOT + "/"):
            copies.append((match.group(1), match.group(2)))
    return copies


def _build_layout(tmp_path: Path) -> Path:
    root = tmp_path / "opt-hermes-gsm"
    for src, dest in _hermes_copies():
        target = root / dest[len(HERMES_ROOT) + 1 :]
        source = REPO / src
        if source.is_dir():
            shutil.copytree(
                source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return root


def _run_stdlib_only(root: Path, code: str) -> subprocess.CompletedProcess[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "GOOGLE_CLOUD_SM_KEYFILE"}
    }
    prelude = f"import sys; sys.path.insert(0, {str(root)!r})\n"
    return subprocess.run(
        [sys.executable, "-S", "-c", prelude + code],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=root,
        timeout=60,
    )


def test_hermes_stage_copies_labcore_and_gateway():
    dests = {dest for _, dest in _hermes_copies()}
    assert f"{HERMES_ROOT}/clients/secret_manager.py" in dests
    assert f"{HERMES_ROOT}/apps/hermes_gateway.py" in dests
    assert f"{HERMES_ROOT}/labcore" in dests


def test_hermes_layout_imports_with_stdlib_only(tmp_path: Path):
    root = _build_layout(tmp_path)
    result = _run_stdlib_only(
        root,
        """
from apps.hermes_gateway import resolve_gateway_secrets
from clients.secret_manager import GoogleSecretManager, SecretManagerError
import labcore
assert labcore.__file__.startswith(sys.path[0]), labcore.__file__
heavy = sorted(m for m in ("yaml", "pydantic", "httpx", "keyring", "google") if m in sys.modules)
assert not heavy, heavy
assert GoogleSecretManager._parse_ref("gsm://p/s/latest") == "projects/p/secrets/s/versions/latest"
try:
    GoogleSecretManager().get_secret("gsm://p/s/latest")
except SecretManagerError as exc:
    assert str(exc) == "Missing GOOGLE_CLOUD_SM_KEYFILE for secret retrieval", exc
else:
    raise AssertionError("expected SecretManagerError")
print("ok")
""",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
