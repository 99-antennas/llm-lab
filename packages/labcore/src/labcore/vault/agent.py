"""``labcore vault serve``: a host daemon that hands scoped secrets to registered clients.

Transports
- **Unix sockets (default)**: one socket per client at ``<socket-dir>/<client>/agent.sock``
  (dir 0700, socket 0600). The client's identity is the socket it connects to, so a container
  gets exactly one client's access by bind-mounting that client's *directory* (mounting the
  directory, not the socket file, survives agent restarts).
- **Localhost TCP (optional)**: for setups where socket bind-mounts don't work. Binds only to
  a loopback address and requires a per-client bearer token (``labcore vault grant
  --token-file``).

Every request is checked against the client's *current* grants (re-read per request, so
``revoke`` takes effect immediately) and logged to the audit log without the value. Unknown
secrets and ungranted secrets get the same ``denied`` answer, so clients can't enumerate.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import signal
import socket
import socketserver
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from labcore.vault.audit import AuditLog
from labcore.vault.clients import ClientRegistry
from labcore.vault.paths import ensure_private_dir, socket_dir
from labcore.vault.store import SecretNotFound, Vault, VaultError, validate_name

log = logging.getLogger("labcore.vault.agent")

# sockaddr_un.sun_path is 104 bytes on macOS (108 on Linux), including the NUL.
MAX_SOCKET_PATH = 103

# Requests are tiny ({"op", "name" <= 128 chars, "token" 43 chars}); responses may be larger
# (MAX_MESSAGE). Anything bigger, slower or more concurrent than this is refused, so a local
# process (or any container that can reach the TCP port) can't tie up the agent.
MAX_REQUEST = 16 * 1024
REQUEST_DEADLINE = 5.0  # seconds for the whole request line, not per recv()
MAX_CONNECTIONS = 32  # concurrent connections across all listeners


class _RequestError(ValueError):
    pass


def read_request_line(
    sock: socket.socket, *, limit: int = MAX_REQUEST, deadline: float = REQUEST_DEADLINE
) -> bytes:
    """Read one newline-terminated request within ``deadline`` seconds and ``limit`` bytes."""
    end = time.monotonic() + deadline
    buf = bytearray()
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise _RequestError("request timed out")
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(4096)
        except TimeoutError:
            raise _RequestError("request timed out") from None
        if not chunk:
            break
        buf.extend(chunk)
        newline = buf.find(b"\n")
        if newline != -1:
            if newline > limit:
                raise _RequestError("request too large")
            return bytes(buf[:newline])
        if len(buf) > limit:
            raise _RequestError("request too large")
    return bytes(buf)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class VaultAgent:
    vault: Vault
    registry: ClientRegistry = field(default_factory=ClientRegistry)
    audit: AuditLog = field(default_factory=AuditLog)
    socket_root: Path | None = None
    tcp: tuple[str, int] | None = None
    unix: bool = True
    max_connections: int = MAX_CONNECTIONS
    request_deadline: float = REQUEST_DEADLINE
    _servers: list = field(default_factory=list, init=False, repr=False)
    _threads: list = field(default_factory=list, init=False, repr=False)
    _slots: threading.BoundedSemaphore | None = field(
        default=None, init=False, repr=False
    )

    @property
    def slots(self) -> threading.BoundedSemaphore:
        if self._slots is None:
            self._slots = threading.BoundedSemaphore(self.max_connections)
        return self._slots

    # -- request handling (transport independent) ---------------------------------------------

    def handle(self, request: dict, *, client_name: str | None, transport: str) -> dict:
        op = request.get("op")
        if transport == "tcp":
            client = self.registry.authenticate(str(request.get("token") or ""))
            if client is None:
                self.audit.record(
                    client="?",
                    secret=str(request.get("name", ""))[:128],
                    allowed=False,
                    transport=transport,
                    reason="bad_token",
                )
                return {"ok": False, "error": "unauthorized"}
        else:
            client = self.registry.get(client_name or "")
            if client is None:
                return {"ok": False, "error": "unknown client"}

        if op == "ping":
            return {"ok": True, "client": client.name}
        if op != "get":
            return {"ok": False, "error": "unsupported op"}

        name = str(request.get("name", ""))
        try:
            validate_name(name)
        except VaultError:
            return {"ok": False, "error": "invalid secret name"}

        try:
            info = self.vault.info(name)
        except SecretNotFound:
            self.audit.record(
                client=client.name,
                secret=name,
                allowed=False,
                transport=transport,
                reason="not_found",
            )
            return {"ok": False, "error": "denied"}
        if not client.allows(info):
            self.audit.record(
                client=client.name,
                secret=name,
                allowed=False,
                transport=transport,
                reason="not_granted",
            )
            return {"ok": False, "error": "denied"}

        value = self.vault.get(name)
        self.audit.record(
            client=client.name, secret=name, allowed=True, transport=transport
        )
        return {"ok": True, "value": value}

    # -- servers ------------------------------------------------------------------------------

    def socket_path_for(self, client: str) -> Path:
        return (self.socket_root or socket_dir()) / client / "agent.sock"

    def start(self) -> list[str]:
        """Bind all listeners and serve them on background threads. Returns descriptions."""
        # Fail before binding anything if the vault can't be opened.
        self.vault.list()
        try:
            return self._start_listeners()
        except BaseException:
            self.stop()  # don't leave half the listeners running
            raise

    def _start_listeners(self) -> list[str]:
        bound: list[str] = []
        if self.unix:
            for client in self.registry.all():
                path = self.socket_path_for(client.name)
                server = self._bind_unix(path, client.name)
                self._spawn(server)
                bound.append(f"unix:{path} (client {client.name})")
        if self.tcp is not None:
            host, port = self.tcp
            if not _is_loopback(host):
                raise VaultError(f"Refusing to listen on non-loopback address {host!r}")
            server = _TCPServer((host, port), _Handler, agent=self)
            self._spawn(server)
            bound.append(f"tcp:{host}:{server.server_address[1]} (bearer tokens)")
        if not bound:
            raise VaultError(
                "Nothing to serve: register a client with `labcore vault grant` or pass --tcp"
            )
        return bound

    @property
    def tcp_port(self) -> int | None:
        for server in self._servers:
            if isinstance(server, _TCPServer):
                return server.server_address[1]
        return None

    def stop(self) -> None:
        for server in self._servers:
            server.shutdown()
            server.server_close()
            if isinstance(server, _UnixServer):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(server.server_address)
        for thread in self._threads:
            thread.join(timeout=5)
        self._servers.clear()
        self._threads.clear()

    def serve_forever(
        self,
    ) -> None:  # pragma: no cover - exercised manually via the CLI
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        try:
            stop.wait()
        finally:
            self.stop()

    def _spawn(self, server: socketserver.BaseServer) -> None:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._servers.append(server)
        self._threads.append(thread)

    def _bind_unix(self, path: Path, client: str) -> _UnixServer:
        if len(str(path).encode()) > MAX_SOCKET_PATH:
            raise VaultError(
                f"Socket path too long for AF_UNIX ({path}); use --socket-dir"
            )
        ensure_private_dir(path.parent.parent)
        ensure_private_dir(path.parent)
        if path.exists() or path.is_symlink():
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise VaultError(f"Refusing to replace non-socket file {path}")
            if _socket_alive(path):
                raise VaultError(f"Another agent is already serving {path}")
            path.unlink()
        old_umask = os.umask(0o177)
        try:
            server = _UnixServer(str(path), _Handler, agent=self, client=client)
        finally:
            os.umask(old_umask)
        os.chmod(path, 0o600)
        return server


def _socket_alive(path: Path) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(str(path))
        except OSError:
            return False
    return True


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        agent: VaultAgent = server.agent  # type: ignore[attr-defined]
        transport = "tcp" if isinstance(server, _TCPServer) else "unix"
        sock: socket.socket = self.request
        try:
            line = read_request_line(sock, deadline=agent.request_deadline)
            request = json.loads(line or b"{}")
            if isinstance(request, dict):
                response = agent.handle(
                    request,
                    client_name=getattr(server, "client", None),
                    transport=transport,
                )
            else:
                response = {"ok": False, "error": "bad request"}
        except _RequestError as exc:
            response = {"ok": False, "error": str(exc)}
        except (ValueError, UnicodeDecodeError, RecursionError):
            response = {"ok": False, "error": "bad request"}
        except VaultError as exc:
            # Messages from the vault never contain values.
            log.warning("vault error while serving a request: %s", exc)
            response = {"ok": False, "error": "vault unavailable"}
        with contextlib.suppress(OSError):
            sock.settimeout(agent.request_deadline)
            sock.sendall(json.dumps(response).encode("utf-8") + b"\n")


class _BoundedThreadingMixIn(socketserver.ThreadingMixIn):
    """One thread per connection, but at most ``agent.max_connections`` at once (shared by all
    listeners). Over the limit, the connection is closed immediately without a thread."""

    daemon_threads = True
    block_on_close = False

    def process_request(self, request, client_address):
        slots = self.agent.slots  # type: ignore[attr-defined]
        if not slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.agent.slots.release()  # type: ignore[attr-defined]


class _UnixServer(_BoundedThreadingMixIn, socketserver.UnixStreamServer):
    def __init__(self, path, handler, *, agent: VaultAgent, client: str):
        self.agent = agent
        self.client = client
        super().__init__(path, handler)


class _TCPServer(_BoundedThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True

    def __init__(self, addr, handler, *, agent: VaultAgent):
        self.agent = agent
        if ":" in addr[0]:
            self.address_family = socket.AF_INET6
        super().__init__(addr, handler)
