"""``labcore`` command line. Currently one command group: ``labcore vault ...``.

Secret values are only ever read from a hidden prompt or stdin (never argv) and are never
printed.
"""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

from labcore.vault.audit import AuditLog
from labcore.vault.clients import ClientRegistry
from labcore.vault.store import SecretNotFound, Vault, VaultError

DEFAULT_TCP_PORT = 7771


def _ask(prompt: str) -> str:
    """Prompt for a line of (non-secret) input. Replaced in tests."""
    return input(prompt)


def _read_secret_value(prompt: str) -> str:
    if sys.stdin.isatty():
        value = getpass.getpass(prompt)
    else:
        value = sys.stdin.read()
        if value.endswith("\n"):
            value = value[:-1]
            value = value.removesuffix("\r")
    if not value.strip():
        raise VaultError("No value given")
    return value


def _vault(args: argparse.Namespace) -> Vault:
    return Vault(path=args.vault_path, profile=args.profile)


def _out(line: str = "") -> None:
    print(line)


def _err(line: str) -> None:
    print(line, file=sys.stderr)


# --- commands ----------------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    vault = _vault(args)
    created = vault.init()
    how = "generated a new key in" if created else "reused the existing key from"
    _out(
        f"Initialized vault {vault.path} (profile {vault.profile}); {how} the OS keychain."
    )
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    vault = _vault(args)
    value = _read_secret_value(f"Value for {args.name}: ")
    vault.add(args.name, value, args.scope or [], overwrite=args.force)
    _out(
        f"Stored {args.name}"
        + (f" (scopes: {', '.join(sorted(args.scope))})" if args.scope else "")
    )
    return 0


def cmd_rotate(args: argparse.Namespace) -> int:
    vault = _vault(args)
    vault.info(args.name)  # fail fast before prompting
    vault.rotate(args.name, _read_secret_value(f"New value for {args.name}: "))
    _out(f"Rotated {args.name}")
    return 0


def cmd_set_scopes(args: argparse.Namespace) -> int:
    _vault(args).set_scopes(args.name, args.scope)
    _out(f"Scopes for {args.name}: {', '.join(sorted(set(args.scope))) or '(none)'}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    secrets = _vault(args).list()
    if not secrets:
        _out("(vault is empty)")
        return 0
    width = max(len(s.name) for s in secrets)
    for info in secrets:
        scopes = ",".join(info.scopes) or "-"
        _out(
            f"{info.name:<{width}}  scopes={scopes}  created={info.created}  rotated={info.rotated}"
        )
    return 0


def cmd_clients(args: argparse.Namespace) -> int:
    clients = ClientRegistry().all()
    if not clients:
        _out("(no clients registered)")
    for client in clients:
        token = "token" if client.has_token else "no-token"
        _out(f"{client.name}  grants={','.join(client.grants) or '-'}  {token}")
    return 0


def cmd_grant(args: argparse.Namespace) -> int:
    registry = ClientRegistry()
    client = registry.grant(args.client, args.grants)
    _out(f"{client.name} may now read: {', '.join(client.grants)}")
    if args.token_file:
        registry.issue_token(client.name, Path(args.token_file).expanduser())
        _out(
            f"Wrote a new bearer token for {client.name} to {args.token_file} (mode 0600)"
        )
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    client = ClientRegistry().revoke(args.client, args.grants)
    if client is None:
        _out(f"Removed client {args.client} (all grants and its token)")
    else:
        _out(f"{client.name} grants now: {', '.join(client.grants) or '(none)'}")
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    entries = list(AuditLog().entries())
    if args.client:
        entries = [e for e in entries if e.get("client") == args.client]
    if args.secret:
        entries = [e for e in entries if e.get("secret") == args.secret]
    if args.denied:
        entries = [e for e in entries if not e.get("allowed")]
    for entry in entries[-args.limit :] if args.limit else entries:
        verdict = "allowed" if entry.get("allowed") else "DENIED"
        reason = f" ({entry['reason']})" if entry.get("reason") else ""
        _out(
            f"{entry['ts']}  {entry.get('client', '?'):<12} {entry.get('action', 'read'):<5}"
            f" {entry.get('secret', '')}  {verdict}{reason}  via {entry.get('transport', '?')}"
        )
    return 0


def cmd_rotate_reminders(args: argparse.Namespace) -> int:
    due = _vault(args).due_for_rotation(args.days)
    if not due:
        _out(f"No secrets older than {args.days} days.")
        return 0
    _out(f"{len(due)} secret(s) not rotated in {args.days}+ days:")
    for info in due:
        _out(
            f"  {info.name}  last rotated {info.rotated}  (labcore vault rotate {info.name})"
        )
    return 0


def _import_candidates(args: argparse.Namespace) -> Iterable:
    from labcore.vault import importers

    source = args.source
    if source == "keychain":
        if not args.item:
            raise VaultError(
                "Name the items to import: --item <service>/<account> (repeatable)"
            )
        return importers.from_keychain(args.item)
    if source == "1password":
        if not shutil.which("op"):
            raise VaultError("The 1Password CLI 'op' is not on PATH")
        return importers.from_1password(
            vault=args.op_vault, tags=args.op_tags, field=args.op_field
        )
    if source == "env-file":
        if not args.path:
            raise VaultError("Give the file with --path")
        return importers.from_env_file(Path(args.path).expanduser())
    if source == "gsm":
        if not (args.gsm_ref or args.gsm_project):
            raise VaultError(
                "Give --gsm-ref gsm://... (repeatable) and/or --gsm-project"
            )
        return importers.from_gsm(refs=args.gsm_ref or [], project=args.gsm_project)
    raise VaultError(f"Unknown import source {source!r}")  # pragma: no cover


def cmd_import(args: argparse.Namespace) -> int:
    vault = _vault(args)
    existing = {info.name for info in vault.list()}
    imported = skipped = 0
    for candidate in _import_candidates(args):
        answer = _ask(f"Import {candidate.source}? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            skipped += 1
            continue
        name = _ask(f"  Name in vault [{candidate.suggested_name}]: ").strip()
        name = name or candidate.suggested_name
        if name in existing and not args.overwrite:
            _err(f"  {name} already exists; skipped (use --overwrite to replace)")
            skipped += 1
            continue
        try:
            value = candidate.fetch()
            vault.add(name, value, args.scope or [], overwrite=args.overwrite)
        except VaultError as exc:
            _err(f"  {candidate.source}: {exc}")
            skipped += 1
            continue
        existing.add(name)
        imported += 1
        _out(f"  stored {name}")
    _out(f"Imported {imported}, skipped {skipped}.")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:  # pragma: no cover - long-running
    from labcore.secrets.agent import parse_addr
    from labcore.vault.agent import VaultAgent

    tcp = None
    if args.tcp:
        tcp = parse_addr(args.tcp) if ":" in args.tcp else ("127.0.0.1", int(args.tcp))
    agent = VaultAgent(
        vault=_vault(args),
        socket_root=Path(args.socket_dir).expanduser() if args.socket_dir else None,
        tcp=tcp,
        unix=not args.no_unix,
    )
    for line in agent.start():
        _err(f"labcore vault agent listening on {line}")
    agent.serve_forever()
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    """Run a command with secrets in its environment (replaces shell rc files reading keychain)."""
    from labcore.secrets.file import FileSecretBackend

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise VaultError("Give a command after --")
    backend = FileSecretBackend(vault=_vault(args))
    env = dict(os.environ)
    for mapping in args.env:
        var, sep, name = mapping.partition("=")
        if not sep or not var or not name:
            raise VaultError(f"Use -e VAR=secret-name, got {mapping!r}")
        try:
            env[var] = backend.get_secret(f"file://{name}")
        except Exception as exc:
            raise VaultError(str(exc)) from exc
    os.execvpe(command[0], command, env)
    return 0  # pragma: no cover


# --- parser ------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="labcore")
    groups = parser.add_subparsers(dest="group", required=True)

    vault = groups.add_parser("vault", help="local encrypted credential vault")
    vault.add_argument(
        "--profile", help="vault profile (default: $LABCORE_VAULT_PROFILE or default)"
    )
    vault.add_argument(
        "--vault-path", help="vault file (default: $LABCORE_VAULT_PATH or app data)"
    )
    sub = vault.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the vault and its keychain key").set_defaults(
        func=cmd_init
    )

    p = sub.add_parser("add", help="add a secret (value from a hidden prompt or stdin)")
    p.add_argument("name")
    p.add_argument(
        "-s", "--scope", action="append", help="scope, e.g. google-drive:readonly"
    )
    p.add_argument("--force", action="store_true", help="replace an existing secret")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser(
        "rotate", help="replace a secret's value (hidden prompt or stdin)"
    )
    p.add_argument("name")
    p.set_defaults(func=cmd_rotate)

    p = sub.add_parser("set-scopes", help="replace a secret's scopes")
    p.add_argument("name")
    p.add_argument("scope", nargs="*")
    p.set_defaults(func=cmd_set_scopes)

    sub.add_parser("list", help="list secret names and scopes").set_defaults(
        func=cmd_list
    )
    sub.add_parser("clients", help="list agent clients and grants").set_defaults(
        func=cmd_clients
    )

    p = sub.add_parser("grant", help="let an agent client read scopes or secret:<name>")
    p.add_argument("client")
    p.add_argument("grants", nargs="+")
    p.add_argument(
        "--token-file", help="issue a TCP bearer token and write it here (0600)"
    )
    p.set_defaults(func=cmd_grant)

    p = sub.add_parser(
        "revoke", help="remove grants, or the whole client if none are given"
    )
    p.add_argument("client")
    p.add_argument("grants", nargs="*")
    p.set_defaults(func=cmd_revoke)

    p = sub.add_parser("log", help="show the access log (never values)")
    p.add_argument("--client")
    p.add_argument("--secret")
    p.add_argument("--denied", action="store_true")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_log)

    p = sub.add_parser("rotate-reminders", help="list secrets not rotated recently")
    p.add_argument("--days", type=int, default=90)
    p.set_defaults(func=cmd_rotate_reminders)

    p = sub.add_parser("import", help="import secrets, asking per item")
    p.add_argument(
        "--from",
        dest="source",
        required=True,
        choices=["keychain", "1password", "env-file", "gsm"],
    )
    p.add_argument(
        "--item", action="append", help="keychain service/account (repeatable)"
    )
    p.add_argument("--op-vault", help="1Password vault to list")
    p.add_argument("--op-tags", help="1Password tags filter")
    p.add_argument(
        "--op-field", default="password", help="1Password field (default password)"
    )
    p.add_argument("--path", help=".env file to import")
    p.add_argument("--gsm-ref", action="append", help="gsm:// reference (repeatable)")
    p.add_argument(
        "--gsm-project", help="import every secret (latest) in this GSM project"
    )
    p.add_argument(
        "-s", "--scope", action="append", help="scope to give imported secrets"
    )
    p.add_argument("--overwrite", action="store_true", help="replace existing names")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("serve", help="run the vault agent")
    p.add_argument("--socket-dir", help="directory for per-client sockets")
    p.add_argument("--no-unix", action="store_true", help="don't serve Unix sockets")
    p.add_argument(
        "--tcp",
        nargs="?",
        const=str(DEFAULT_TCP_PORT),
        help=f"also serve localhost TCP ([127.0.0.1:]PORT, default {DEFAULT_TCP_PORT})",
    )
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser(
        "exec", help="run a command with secrets as environment variables"
    )
    p.add_argument("-e", "--env", action="append", default=[], help="VAR=secret-name")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_exec)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SecretNotFound as exc:
        _err(f"error: {exc}")
        return 2
    except (VaultError, ValueError) as exc:
        _err(f"error: {exc}")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
