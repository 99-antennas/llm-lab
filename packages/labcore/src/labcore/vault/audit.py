"""Append-only JSONL access log: who read which secret name, when, and whether it was allowed.

Values are never passed to this module, so they cannot end up in the log.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from labcore.vault.fileutil import locked_append
from labcore.vault.paths import audit_path


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class AuditLog:
    path: Path | None = None

    @property
    def file(self) -> Path:
        return self.path or audit_path()

    def record(
        self,
        *,
        client: str,
        secret: str,
        allowed: bool,
        action: str = "read",
        transport: str = "local",
        reason: str | None = None,
    ) -> None:
        entry = {
            "ts": utcnow(),
            "client": client,
            "secret": secret,
            "action": action,
            "allowed": allowed,
            "transport": transport,
        }
        if reason:
            entry["reason"] = reason
        locked_append(self.file, (json.dumps(entry, sort_keys=True) + "\n").encode())

    def entries(self) -> Iterator[dict]:
        if not self.file.exists():
            return
        with self.file.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    yield json.loads(line)
