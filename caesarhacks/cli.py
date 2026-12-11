from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__
from .config import COMMON_PORTS, DEFAULT_LIMITS, ConfigError, Engagement
from .http_transport import (
    MCP_PATH,
    default_token,
    is_loopback,
    parse_listen,
    serve_http,
)
from .ledger import Ledger
from .runtime import build_context
from .server import MCPServer
from .transport import serve_stdio
from .util import atomic_write_json, iso_in, iso_now
from .vault import Vault


def _out(text: str = "") -> None:
    print(text)


def _err(text: str) -> None:
    print(text, file=sys.stderr)


def _load(path: str) -> Engagement:
    cfg = Engagement.load(path)
    for warning in cfg.warnings:
        _err(f"[caesarhacks] warning: {warning}")
    return cfg


def _parse_cli_ports(raw: str) -> list[int] | str:
    """Accept 'all', a comma list, and ranges like '80,443,8000-8100'."""
    text = (raw or "").strip()
    if text.lower() == "all":
        return "all"
    ports: list[int] = []
    seen: set[int] = set()
    for token in text.replace(" ", "").split(","):
        if not token:
            continue
        if "-" in token:
            left, _, right = token.partition("-")
            try:
                start, end = int(left), int(right)
            except ValueError:
                raise ConfigError(f"invalid port range: {token!r}") from None
            if not (1 <= start <= 65535 and 1 <= end <= 65535) or start > end:
                raise ConfigError(f"invalid port range: {token!r}")
            candidates = range(start, end + 1)
        else:
            try:
                port = int(token)
            except ValueError:
                raise ConfigError(f"invalid port: {token!r}") from None
            if not 1 <= port <= 65535:
                raise ConfigError(f"port out of range: {port}")
            candidates = (port,)
        for port in candidates:
            if port not in seen:
                seen.add(port)
                ports.append(port)
    if not ports:
        raise ConfigError("--ports needs at least one port, a range, or 'all'")
    return sorted(ports)


# ----------------------------------------------------------------------- init
def cmd_init(args: argparse.Namespace) -> int:
    out = Path(args.out).expanduser()
    if out.exists() and not args.force:
        _err(f"refusing to overwrite {out} (use --force)")
        return 2
    try:
        ports = _parse_cli_ports(args.ports)
    except ConfigError as exc:
        _err(f"invalid --ports: {exc}")
        return 2
    scan_cap = int(DEFAULT_LIMITS["max_ports_per_scan"])
    if ports == "all" or len(ports) > scan_cap:
        scan_ports = list(COMMON_PORTS)
    else:
        scan_ports = list(ports)
    config = {
        "name": args.name,
        "client": args.client,
        "authorized_by": args.authorized_by,
        "valid_from": iso_now(),
        "valid_until": iso_in(args.days),
        "allow_cidrs": list(args.allow),
        "allow_hosts": [],
        "deny_cidrs": [],
        "allow_ports": ports,
        "scan_ports": scan_ports,
        "exec_allowlist": ["curl", "nmap", "dig", "openssl"],
        "runner": {"type": "local"},
        "limits": dict(DEFAULT_LIMITS),
        "virtual_net": "172.30.0.0/16",
        "state_dir": "state",
    }
    if args.source_ip:
        config["egress"] = {"source_ip": args.source_ip}
    atomic_write_json(out, config)
    try:
        cfg = Engagement.load(out)
    except ConfigError as exc:
        out.unlink(missing_ok=True)
        _err(f"generated config is invalid: {exc}")
        return 2
    _out(f"created engagement '{cfg.name}' at {out}")
    _out(f"scope: {', '.join(str(n) for n in cfg.allow_nets) or ', '.join(cfg.allow_hosts)}")
    _out(f"egress: {cfg.source_ip or 'direct'}")
    _out(f"state: {cfg.state_dir}")
    _out("")
    _out("next steps:")
    _out(f"  python -m caesarhacks serve --config {out}")
    _out(f"  python -m caesarhacks map --config {out}")
    _out(f"  python -m caesarhacks log --config {out}")
    return 0


# ---------------------------------------------------------------------- serve
def cmd_serve(args: argparse.Namespace) -> int:
    try:
        cfg = _load(args.config)
    except ConfigError as exc:
        _err(f"[caesarhacks] config error: {exc}")
        return 2
    ctx = build_context(cfg)
    if ctx.suspended():
        _err("[caesarhacks] NOTE: kill switch is active; all actions will be denied")
    transport = getattr(args, "transport", "stdio")

    host = None
    port = None
    token = None
    if transport == "http":
        try:
            host, port = parse_listen(args.listen)
        except ValueError as exc:
            _err(f"[caesarhacks] invalid --listen: {exc}")
            return 2
        if not is_loopback(host) and not args.allow_public:
            _err(f"[caesarhacks] refusing to bind {host}: not a loopback address. "
                 "Use --allow-public if you really mean it.")
            return 2
        token = default_token(cfg.state_dir, args.token)

    ctx.ledger.append("session_start", engagement=cfg.name,
                      runner=ctx.runner.describe(), source_ip=cfg.source_ip,
                      transport=transport,
                      listen=(f"{host}:{port}" if host else None))
    _err(f"[caesarhacks] v{__version__} serving engagement '{cfg.name}' "
         f"(runner={ctx.runner.describe()}, egress={cfg.source_ip or 'direct'}, "
         f"transport={transport}, state={cfg.state_dir})")
    server = MCPServer(ctx)
    try:
        if transport == "http":
            _err(f"[caesarhacks] MCP endpoint: http://{host}:{port}{MCP_PATH}")
            _err(f"[caesarhacks] bearer token: {token}")
            if not is_loopback(host):
                _err("[caesarhacks] WARNING: HTTP transport is reachable from the network")
            serve_http(server, host, port, token)
        else:
            serve_stdio(server)
    except OSError as exc:
        _err(f"[caesarhacks] transport error: {exc}")
        return 2
    except KeyboardInterrupt:
        pass
    finally:
        ctx.vault.save()
        _err("[caesarhacks] state saved; bye")
    return 0


# ---------------------------------------------------------------------- show
def cmd_show(args: argparse.Namespace) -> int:
    cfg = _load(args.config)
    _out(json.dumps(cfg.operator_summary(), indent=2, ensure_ascii=False))
    return 0


# ----------------------------------------------------------------------- map
def cmd_map(args: argparse.Namespace) -> int:
    cfg = _load(args.config)
    vault = Vault(cfg)
    _out("OPERATOR VIEW - this is the truth the agent never sees")
    _out(f"engagement: {cfg.name}")
    _out(f"{'handle':<12} {'virtual':<16} {'real':<16} {'ports':<24} source")
    _out("-" * 90)
    for target in sorted(vault.targets.values(), key=lambda t: t.virtual_ip):
        ports = ",".join(sorted(target.ports, key=int)) or "-"
        _out(f"{target.handle:<12} {target.virtual_ip:<16} {target.real_ip:<16} "
             f"{ports:<24} {target.source}")
    _out("")
    _out(f"targets: {len(vault.targets)}   vault: {vault.path}")
    return 0


# ----------------------------------------------------------------------- log
def cmd_log(args: argparse.Namespace) -> int:
    cfg = _load(args.config)
    ledger = Ledger(cfg.state_dir)
    events = list(ledger.iter_events(limit=args.limit))
    if not events:
        _out("ledger is empty")
        return 0
    for event in events:
        _out(json.dumps(event, ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    cfg = _load(args.config)
    problems = Ledger(cfg.state_dir).verify()
    if not problems:
        _out("ledger chain OK")
        return 0
    for problem in problems:
        _out(f"FAIL: {problem}")
    return 1


# ---------------------------------------------------------------------- kill
def cmd_kill(args: argparse.Namespace) -> int:
    cfg = _load(args.config)
    kill_file = cfg.state_dir / "KILL"
    if args.resume:
        kill_file.unlink(missing_ok=True)
        _out(f"kill switch removed for '{cfg.name}'")
        return 0
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    kill_file.write_text(
        f"engagement={cfg.name}\nat={iso_now()}\nreason={args.reason}\n",
        encoding="utf-8")
    _out(f"KILL SWITCH ACTIVE for '{cfg.name}'. All tool actions will be denied.")
    _out("A running server picks this up on the next call. Resume with --resume.")
    return 0


def cmd_journal(args: argparse.Namespace) -> int:
    cfg = _load(args.config)
    path = cfg.state_dir / "journal.md"
    if not path.is_file():
        _out("journal is empty")
        return 0
    _out(path.read_text(encoding="utf-8"))
    return 0


# ----------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="caesarhacks",
        description="Blind-operation MCP isolation layer for authorized red-team work.")
    parser.add_argument("--version", action="version", version=f"caesarhacks {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create an engagement config")
    p.add_argument("--name", required=True)
    p.add_argument("--client", default="internal")
    p.add_argument("--authorized-by", default=os.environ.get("USERNAME", "operator"))
    p.add_argument("--allow", action="append", default=None,
                   help="allowed CIDR (repeatable); default 127.0.0.1/32")
    p.add_argument("--ports", default="8080",
                   help="comma list/ranges of allowed ports, or 'all' (e.g. 80,443,8000-8100)")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--source-ip", default=None,
                   help="optional local source IP (must be assigned to this host)")
    p.add_argument("--out", default="engagement.json")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    for name, func, help_text in [
        ("serve", cmd_serve, "run the MCP server on stdio (agent-facing)"),
        ("show", cmd_show, "show the engagement/scope summary (operator)"),
        ("map", cmd_map, "show handle <-> virtual <-> real mapping (operator)"),
        ("log", cmd_log, "print the audit ledger (operator)"),
        ("verify", cmd_verify, "verify the ledger hash chain"),
        ("journal", cmd_journal, "print the engagement journal"),
    ]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", default="engagement.json")
        if name == "log":
            p.add_argument("--limit", type=int, default=20)
        if name == "serve":
            p.add_argument("--transport", choices=["stdio", "http"], default="stdio",
                           help="stdio (default) or a local HTTP endpoint")
            p.add_argument("--listen", default="127.0.0.1:8787",
                           help="host:port for --transport http")
            p.add_argument("--token", default=None,
                           help="bearer token for HTTP (default: state/http_token)")
            p.add_argument("--allow-public", action="store_true",
                           help="allow binding HTTP to a non-loopback address")
        p.set_defaults(func=func)

    p = sub.add_parser("kill", help="engage or release the kill switch")
    p.add_argument("--config", default="engagement.json")
    p.add_argument("--reason", default="operator request")
    p.add_argument("--resume", action="store_true")
    p.set_defaults(func=cmd_kill)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
