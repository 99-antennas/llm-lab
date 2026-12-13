"""Vault agent: grants/denials, audit content, Unix-socket and localhost-TCP transports."""

from __future__ import annotations

import contextlib
import os
import socket
import stat

import pytest
from labcore.secrets import AgentSecretBackend, SecretManagerError, SecretResolver
from labcore.secrets.agent import send_request
from labcore.vault import AuditLog, ClientRegistry, Vault, VaultError
from labcore.vault.agent import VaultAgent

DRIVE = "synthetic-drive-token-1111"
SLACK = "synthetic-slack-token-2222"


@pytest.fixture
def setup(tmp_path, short_tmp):
    vault = Vault(path=tmp_path / "vault.age", profile="default")
    vault.init()
    vault.add("google-drive", DRIVE, ["google-drive:readonly"])
    vault.add("slack-bot", SLACK, ["slack:bot"])
    vault.add("unscoped", "synthetic-unscoped-3333")
    registry = ClientRegistry(tmp_path / "clients.json")
    registry.grant("archiver", ["google-drive:readonly", "secret:unscoped"])
    registry.grant("hermes", ["slack:bot"])
    audit = AuditLog(tmp_path / "audit.jsonl")
    agent = VaultAgent(
        vault=vault, registry=registry, audit=audit, socket_root=short_tmp / "agent"
    )
    yield agent
    agent.stop()


def _all_values():
    return [DRIVE, SLACK, "synthetic-unscoped-3333"]


def assert_audit_has_no_values(audit: AuditLog) -> None:
    text = audit.file.read_text()
    for value in _all_values():
        assert value not in text


# --- grant logic (transport independent) ---------------------------------------------------


def test_grants_by_scope_and_by_secret_name(setup):
    h = setup.handle
    ok = h(
        {"op": "get", "name": "google-drive"}, client_name="archiver", transport="unix"
    )
    assert ok == {"ok": True, "value": DRIVE}
    ok2 = h({"op": "get", "name": "unscoped"}, client_name="archiver", transport="unix")
    assert ok2["ok"] is True


def test_reads_outside_grants_are_denied_like_missing_secrets(setup):
    h = setup.handle
    denied = h(
        {"op": "get", "name": "slack-bot"}, client_name="archiver", transport="unix"
    )
    missing = h({"op": "get", "name": "nope"}, client_name="archiver", transport="unix")
    assert denied == missing == {"ok": False, "error": "denied"}
    unknown = h(
        {"op": "get", "name": "slack-bot"}, client_name="ghost", transport="unix"
    )
    assert unknown["ok"] is False


def test_audit_log_records_who_what_verdict_and_never_values(setup):
    h = setup.handle
    h({"op": "get", "name": "google-drive"}, client_name="archiver", transport="unix")
    h({"op": "get", "name": "slack-bot"}, client_name="archiver", transport="unix")
    h({"op": "get", "name": "nope"}, client_name="archiver", transport="unix")
    entries = list(setup.audit.entries())
    assert [
        (e["client"], e["secret"], e["allowed"], e.get("reason")) for e in entries
    ] == [
        ("archiver", "google-drive", True, None),
        ("archiver", "slack-bot", False, "not_granted"),
        ("archiver", "nope", False, "not_found"),
    ]
    assert all({"ts", "client", "secret", "allowed"} <= set(e) for e in entries)
    assert all("value" not in e for e in entries)
    assert_audit_has_no_values(setup.audit)
    assert stat.S_IMODE(os.stat(setup.audit.file).st_mode) == 0o600


def test_revoke_takes_effect_immediately(setup):
    h = setup.handle
    req = {"op": "get", "name": "google-drive"}
    assert h(req, client_name="archiver", transport="unix")["ok"]
    setup.registry.revoke("archiver", ["google-drive:readonly"])
    assert h(req, client_name="archiver", transport="unix")["error"] == "denied"
    setup.registry.revoke("archiver")
    assert h(req, client_name="archiver", transport="unix")["error"] == "unknown client"


def test_bad_requests(setup):
    h = setup.handle
    assert h({"op": "delete"}, client_name="archiver", transport="unix")["ok"] is False
    assert (
        h({"op": "get", "name": "../x"}, client_name="archiver", transport="unix")[
            "error"
        ]
        == "invalid secret name"
    )
    assert h({"op": "ping"}, client_name="archiver", transport="unix") == {
        "ok": True,
        "client": "archiver",
    }


# --- Unix sockets ---------------------------------------------------------------------------


def test_unix_socket_per_client_identity(setup):
    bound = setup.start()
    assert any("client archiver" in b for b in bound)
    archiver_sock = setup.socket_path_for("archiver")
    hermes_sock = setup.socket_path_for("hermes")
    assert stat.S_ISSOCK(os.lstat(archiver_sock).st_mode)
    assert stat.S_IMODE(os.lstat(archiver_sock).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(archiver_sock.parent).st_mode) == 0o700

    archiver = AgentSecretBackend(socket_path=str(archiver_sock))
    assert archiver.get_secret("agent://google-drive") == DRIVE
    with pytest.raises(SecretManagerError, match="denied"):
        archiver.get_secret("agent://slack-bot")

    hermes = AgentSecretBackend(socket_path=str(hermes_sock))
    assert hermes.get_secret("agent://slack-bot") == SLACK
    # Claiming another client's token/name in the payload changes nothing on a socket.
    resp = send_request(
        {"op": "get", "name": "google-drive", "client": "archiver"},
        socket_path=str(hermes_sock),
    )
    assert resp == {"ok": False, "error": "denied"}
    assert_audit_has_no_values(setup.audit)


def test_resolver_agent_scheme_uses_env_socket(setup, monkeypatch):
    setup.start()
    monkeypatch.setenv("LABCORE_AGENT_SOCKET", str(setup.socket_path_for("archiver")))
    assert SecretResolver().get_secret("agent://google-drive") == DRIVE


def test_garbage_on_socket_gets_bad_request(setup):
    setup.start()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect(str(setup.socket_path_for("archiver")))
        s.sendall(b"not json\n")
        assert b'"bad request"' in s.recv(4096)


def test_stale_socket_is_replaced_but_live_agent_is_not(setup, tmp_path):
    path = setup.socket_path_for("archiver")
    path.parent.mkdir(parents=True)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()  # leaves a dead socket file behind
    setup.start()
    assert AgentSecretBackend(socket_path=str(path)).get_secret("agent://google-drive")

    second = VaultAgent(
        vault=setup.vault,
        registry=setup.registry,
        audit=setup.audit,
        socket_root=setup.socket_root,
    )
    with pytest.raises(VaultError, match="already serving"):
        second.start()


def test_refuses_to_replace_regular_file(setup):
    path = setup.socket_path_for("archiver")
    path.parent.mkdir(parents=True)
    path.write_text("not a socket")
    with pytest.raises(VaultError, match="non-socket"):
        setup.start()


def test_socket_path_too_long(setup, tmp_path):
    setup.socket_root = tmp_path / ("x" * 120)
    with pytest.raises(VaultError, match="too long"):
        setup.start()


def test_unreachable_agent_is_a_secret_error(short_tmp):
    backend = AgentSecretBackend(socket_path=str(short_tmp / "none.sock"))
    with pytest.raises(SecretManagerError, match="Could not reach"):
        backend.get_secret("agent://x")


# --- localhost TCP + bearer tokens ----------------------------------------------------------


def test_tcp_requires_matching_token(setup, tmp_path, monkeypatch):
    token_file = tmp_path / "tokens" / "archiver.token"
    setup.registry.issue_token("archiver", token_file)
    assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    assert setup.registry.get("archiver").has_token
    assert token_file.read_text().strip() not in setup.registry.file.read_text()

    setup.unix = False
    setup.tcp = ("127.0.0.1", 0)
    setup.start()
    addr = f"127.0.0.1:{setup.tcp_port}"

    monkeypatch.setenv("LABCORE_AGENT_ADDR", addr)
    monkeypatch.setenv("LABCORE_AGENT_TOKEN_FILE", str(token_file))
    assert SecretResolver().get_secret("agent://google-drive") == DRIVE
    with pytest.raises(SecretManagerError, match="denied"):
        SecretResolver().get_secret("agent://slack-bot")

    with pytest.raises(SecretManagerError, match="unauthorized"):
        AgentSecretBackend(addr=addr, token="wrong").get_secret("agent://google-drive")
    monkeypatch.delenv("LABCORE_AGENT_TOKEN_FILE")
    with pytest.raises(SecretManagerError, match="unauthorized"):
        AgentSecretBackend(addr=addr).get_secret("agent://google-drive")

    reasons = [e.get("reason") for e in setup.audit.entries()]
    assert reasons.count("bad_token") == 2
    assert token_file.read_text().strip() not in setup.audit.file.read_text()
    assert_audit_has_no_values(setup.audit)


def test_reissued_token_invalidates_old_one(setup, tmp_path):
    first, second = tmp_path / "a.token", tmp_path / "b.token"
    setup.registry.issue_token("archiver", first)
    old = first.read_text().strip()
    setup.registry.issue_token("archiver", second)
    assert setup.registry.authenticate(old) is None
    assert setup.registry.authenticate(second.read_text().strip()).name == "archiver"


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "example.com"])
def test_tcp_refuses_non_loopback(setup, host):
    setup.unix = False
    setup.tcp = (host, 0)
    with pytest.raises(VaultError, match="non-loopback"):
        setup.start()


def test_nothing_to_serve(tmp_path, short_tmp):
    vault = Vault(path=tmp_path / "v.age")
    vault.init()
    agent = VaultAgent(
        vault=vault,
        registry=ClientRegistry(tmp_path / "c.json"),
        audit=AuditLog(tmp_path / "a.jsonl"),
        socket_root=short_tmp,
    )
    with pytest.raises(VaultError, match="Nothing to serve"):
        agent.start()


# --- robustness: request size, slow clients, connection cap, nesting -------------------------


def _connect(agent, client="archiver"):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(str(agent.socket_path_for(client)))
    return s


def _response(s) -> bytes:
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = s.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


def test_oversized_request_is_refused_without_reading_it_all(setup):
    from labcore.vault.agent import MAX_REQUEST

    setup.start()
    with _connect(setup) as s:
        with contextlib.suppress(
            OSError
        ):  # the agent may close before we finish sending
            s.sendall(b"x" * (MAX_REQUEST + 4096))
        assert b'"request too large"' in _response(s)


def test_slow_client_is_cut_off_after_the_deadline(setup):
    import time

    setup.request_deadline = 0.3
    setup.start()
    with _connect(setup) as s:
        start = time.monotonic()
        s.sendall(b'{"op": ')  # never finishes the line
        assert b'"request timed out"' in _response(s)
        assert time.monotonic() - start < 3


def test_deeply_nested_json_is_a_bad_request(setup):
    setup.start()
    with _connect(setup) as s:
        s.sendall(b"[" * 5000 + b"\n")
        assert b'"bad request"' in _response(s)
    # and the agent still serves
    assert send_request(
        {"op": "get", "name": "google-drive"},
        socket_path=str(setup.socket_path_for("archiver")),
    ) == {"ok": True, "value": DRIVE}


def test_connection_cap_refuses_extra_connections_and_recovers(setup):
    import time

    setup.max_connections = 2
    setup.request_deadline = 2.0
    setup.start()
    idle = [_connect(setup), _connect(setup)]
    try:
        limit = time.monotonic() + 2
        while (
            setup.slots._value > 0 and time.monotonic() < limit
        ):  # both handlers running
            time.sleep(0.01)
        with _connect(setup) as extra:
            with contextlib.suppress(OSError):
                extra.sendall(b'{"op": "ping"}\n')
            assert _response(extra) == b""  # closed without a thread or an answer
    finally:
        for s in idle:
            s.close()
    reply: dict = {}
    limit = time.monotonic() + 5
    while time.monotonic() < limit and not reply.get("ok"):
        try:
            reply = send_request(
                {"op": "ping"}, socket_path=str(setup.socket_path_for("archiver"))
            )
        except (OSError, SecretManagerError):
            time.sleep(0.02)
    assert reply == {"ok": True, "client": "archiver"}


def test_private_dirs_create_missing_parents_0700(tmp_path):
    from labcore.vault.paths import ensure_private_dir

    leaf = tmp_path / "a" / "b" / "c"
    ensure_private_dir(leaf)
    for d in (tmp_path / "a", tmp_path / "a" / "b", leaf):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
