"""Vault agent backend (``agent://<secret-name>``) for containers and other processes.

Talks to ``labcore vault serve`` over a Unix socket (default) or, when ``LABCORE_AGENT_ADDR``
is set, over localhost TCP with a bearer token (the Docker Desktop fallback, reached at
``host.docker.internal:<port>``). Stdlib only, so it can be copied into slim images.

Environment:
    LABCORE_AGENT_SOCKET      Unix socket path (default /run/labcore/agent.sock)
    LABCORE_AGENT_ADDR        host:port for TCP instead of the socket
    LABCORE_AGENT_TOKEN_FILE  file holding this client's bearer token (TCP)
    LABCORE_AGENT_TOKEN       the token itself (prefer the file)

Protocol: one JSON object per line in each direction, one request per connection.
"""

from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass
from pathlib import Path

from labcore.secrets.base import SecretManagerError, split_ref

DEFAULT_SOCKET = "/run/labcore/agent.sock"
MAX_MESSAGE = 1 << 20


def send_request(
    payload: dict,
    *,
    socket_path: str | None = None,
    addr: tuple[str, int] | None = None,
    timeout: float = 5.0,
) -> dict:
    if addr is not None:
        sock = socket.create_connection(addr, timeout=timeout)
    else:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(socket_path or DEFAULT_SOCKET)
    with sock:
        sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        buf = bytearray()
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_MESSAGE:
                raise SecretManagerError("Vault agent response too large")
    line = bytes(buf).split(b"\n", 1)[0]
    if not line:
        raise SecretManagerError("Vault agent closed the connection without a response")
    return json.loads(line)


def parse_addr(value: str) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    if not sep or not host or not port.isdigit():
        raise SecretManagerError(
            f"Use host:port for the vault agent address, got {value!r}"
        )
    return host.strip("[]"), int(port)


@dataclass
class AgentSecretBackend:
    socket_path: str | None = None
    addr: str | None = None
    token: str | None = None
    timeout: float = 5.0

    def get_secret(self, secret_ref: str) -> str:
        name = split_ref(secret_ref, "agent").strip("/")
        if not name or "/" in name:
            raise SecretManagerError("Use agent://<secret-name>")
        payload: dict = {"op": "get", "name": name}
        addr_value = self.addr or os.getenv("LABCORE_AGENT_ADDR")
        token = self._token()
        if token:
            payload["token"] = token
        try:
            if addr_value:
                response = send_request(
                    payload, addr=parse_addr(addr_value), timeout=self.timeout
                )
            else:
                response = send_request(
                    payload,
                    socket_path=self.socket_path
                    or os.getenv("LABCORE_AGENT_SOCKET")
                    or DEFAULT_SOCKET,
                    timeout=self.timeout,
                )
        except SecretManagerError:
            raise
        except (OSError, ValueError) as exc:
            raise SecretManagerError(f"Could not reach the vault agent: {exc}") from exc
        if not response.get("ok"):
            raise SecretManagerError(
                f"Vault agent refused {secret_ref}: {response.get('error', 'denied')}"
            )
        value = str(response.get("value", "")).strip()
        if not value:
            raise SecretManagerError(
                f"Secret reference resolved to empty value: {secret_ref}"
            )
        return value

    def _token(self) -> str | None:
        if self.token:
            return self.token
        token_file = os.getenv("LABCORE_AGENT_TOKEN_FILE")
        if token_file:
            try:
                return Path(token_file).read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise SecretManagerError(
                    f"Cannot read LABCORE_AGENT_TOKEN_FILE: {exc}"
                ) from exc
        return os.getenv("LABCORE_AGENT_TOKEN") or None
