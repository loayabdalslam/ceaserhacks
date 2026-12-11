from __future__ import annotations

import ipaddress
import json
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .util import parse_iso_datetime, utcnow

COMMON_PORTS = [
    21, 22, 23, 25, 53, 80, 110, 111, 135, 139, 143, 443, 445, 993, 995,
    1433, 1521, 2049, 3000, 3306, 3389, 5000, 5432, 5900, 6379, 8000,
    8080, 8443, 8888, 9000, 9090, 9200, 10000, 27017,
]

DEFAULT_LIMITS: dict[str, int] = {
    "max_actions_per_minute": 30,
    "max_total_actions": 500,
    "max_output_bytes": 65536,
    "max_command_seconds": 60,
    "scan_max_hosts": 256,
    "max_targets": 256,
    "max_probes_per_scan": 20000,
    "max_ports_per_scan": 2048,
}

_HARD_DENY = [
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
    ipaddress.IPv4Network("255.255.255.255/32"),
]


class ConfigError(Exception):
    pass


def _req(cond: bool, message: str) -> None:
    if not cond:
        raise ConfigError(message)


def _parse_ports(value: Any, *, allow_all: bool) -> list[int] | str:
    if value == "all":
        if not allow_all:
            raise ConfigError("'all' is not allowed here")
        return "all"
    _req(isinstance(value, list) and value, "allow_ports must be a non-empty list or \"all\"")
    ports: list[int] = []
    for item in value:
        _req(isinstance(item, int) and not isinstance(item, bool), "ports must be integers")
        _req(1 <= item <= 65535, f"port out of range: {item}")
        if item not in ports:
            ports.append(item)
    return ports


@dataclass
class Engagement:
    name: str
    client: str
    authorized_by: str
    valid_from: datetime
    valid_until: datetime
    allow_nets: list[ipaddress.IPv4Network]
    deny_nets: list[ipaddress.IPv4Network]
    allow_hosts: list[str]
    resolved_hosts: dict[str, list[str]]
    allow_ports: list[int] | str
    scan_ports: list[int]
    exec_allowlist: list[str]
    runner: dict[str, Any]
    limits: dict[str, int]
    virtual_net: ipaddress.IPv4Network
    state_dir: Path
    config_path: Path
    source_ip: str | None = None
    warnings: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ load
    @classmethod
    def load(cls, path: str | Path) -> "Engagement":
        config_path = Path(path).expanduser().resolve()
        _req(config_path.is_file(), f"engagement config not found: {config_path}")
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON in {config_path}: {exc}") from exc
        _req(isinstance(raw, dict), "engagement config must be a JSON object")

        warnings: list[str] = []
        name = str(raw.get("name") or "").strip()
        _req(bool(name), "engagement 'name' is required")
        client = str(raw.get("client") or "unspecified")
        authorized_by = str(raw.get("authorized_by") or "").strip()
        _req(bool(authorized_by), "'authorized_by' is required (who authorized this engagement?)")

        try:
            valid_from = parse_iso_datetime(raw.get("valid_from") or "1970-01-01")
            valid_until = parse_iso_datetime(raw.get("valid_until") or "", end_of_day=True)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        _req(valid_until > valid_from, "valid_until must be after valid_from")
        if valid_until < utcnow():
            warnings.append("authorization window is already closed; all actions will be denied")

        allow: list[ipaddress.IPv4Network] = []
        for cidr in raw.get("allow_cidrs") or []:
            try:
                net = ipaddress.ip_network(str(cidr), strict=False)
            except ValueError as exc:
                raise ConfigError(f"invalid allow_cidrs entry {cidr!r}: {exc}") from exc
            _req(isinstance(net, ipaddress.IPv4Network), "only IPv4 scopes are supported in v1")
            _req(net.prefixlen > 0, "refusing 0.0.0.0/0 as a scope; list concrete ranges")
            allow.append(net)
        _req(bool(allow) or bool(raw.get("allow_hosts")), "scope is empty: add allow_cidrs or allow_hosts")

        deny: list[ipaddress.IPv4Network] = []
        for cidr in raw.get("deny_cidrs") or []:
            try:
                net = ipaddress.ip_network(str(cidr), strict=False)
            except ValueError as exc:
                raise ConfigError(f"invalid deny_cidrs entry {cidr!r}: {exc}") from exc
            if isinstance(net, ipaddress.IPv4Network):
                deny.append(net)

        allow_hosts = [str(h).strip() for h in (raw.get("allow_hosts") or []) if str(h).strip()]
        resolved: dict[str, list[str]] = {}
        for host in allow_hosts:
            try:
                infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
                ips = sorted({info[4][0] for info in infos})
                resolved[host] = ips
                if not ips:
                    warnings.append(f"allow_hosts entry resolved to nothing: {host}")
            except OSError as exc:
                warnings.append(f"could not resolve allow_hosts entry {host}: {exc}")

        allow_ports = _parse_ports(raw.get("allow_ports", []), allow_all=True)
        if isinstance(allow_ports, list) and not allow_ports:
            raise ConfigError("allow_ports is required: list ports explicitly or use \"all\"")
        scan_ports_raw = raw.get("scan_ports")
        if scan_ports_raw:
            scan_ports = _parse_ports(scan_ports_raw, allow_all=False)
            assert isinstance(scan_ports, list)
        else:
            scan_ports = [p for p in COMMON_PORTS if allow_ports == "all" or p in allow_ports]
            if not scan_ports:
                scan_ports = list(allow_ports) if isinstance(allow_ports, list) else list(COMMON_PORTS)
        if isinstance(allow_ports, list):
            bad = [p for p in scan_ports if p not in allow_ports]
            _req(not bad, f"scan_ports contains ports outside allow_ports: {bad}")

        exec_allowlist = [str(p).strip() for p in (raw.get("exec_allowlist") or []) if str(p).strip()]
        _req(bool(exec_allowlist), "exec_allowlist must name at least one program, or disable exec")

        runner = raw.get("runner") or {"type": "local"}
        _req(isinstance(runner, dict) and runner.get("type") in {"local", "ssh", "docker"},
             "runner.type must be local, ssh or docker")
        if runner.get("type") == "ssh":
            _req(bool(runner.get("host")) and bool(runner.get("user")),
                 "ssh runner needs 'host' and 'user'")
            warnings.append(
                "ssh runner: only 'exec' runs on the remote host; recon_scan, "
                "http_request and net_send connect from the proxy machine")

        egress = raw.get("egress") or {}
        _req(isinstance(egress, dict), "egress must be an object")
        source_ip: str | None = None
        if egress.get("source_ip"):
            source_ip = str(egress["source_ip"]).strip()
            try:
                source_addr = ipaddress.ip_address(source_ip)
            except ValueError as exc:
                raise ConfigError(f"invalid egress.source_ip: {source_ip}") from exc
            _req(isinstance(source_addr, ipaddress.IPv4Address),
                 "egress.source_ip must be IPv4")
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                probe.bind((source_ip, 0))
            except OSError as exc:
                raise ConfigError(
                    f"egress.source_ip {source_ip} is not assigned to this machine "
                    "(spoofing is not supported)") from exc
            finally:
                probe.close()
            if runner.get("type") == "docker":
                warnings.append("egress.source_ip is ignored by the docker runner")
        for key in egress:
            if key != "source_ip":
                warnings.append(f"unknown egress setting ignored: {key}")

        limits = dict(DEFAULT_LIMITS)
        for key, value in (raw.get("limits") or {}).items():
            if key in limits and isinstance(value, int) and not isinstance(value, bool) and value > 0:
                limits[key] = value
            elif key not in limits:
                warnings.append(f"unknown limit ignored: {key}")
        limits["max_total_actions"] = max(limits["max_total_actions"], 1)
        limits["max_output_bytes"] = max(limits["max_output_bytes"], 1024)

        try:
            virtual_net = ipaddress.ip_network(str(raw.get("virtual_net") or "172.30.0.0/16"), strict=False)
        except ValueError as exc:
            raise ConfigError(f"invalid virtual_net: {exc}") from exc
        _req(isinstance(virtual_net, ipaddress.IPv4Network), "virtual_net must be IPv4")
        _req(16 <= virtual_net.prefixlen <= 24, "virtual_net prefix must be between /16 and /24")
        for net in allow:
            _req(not net.overlaps(virtual_net), "allow_cidrs must not overlap virtual_net")

        state_raw = raw.get("state_dir") or "state"
        state_dir = Path(state_raw)
        if not state_dir.is_absolute():
            state_dir = config_path.parent / state_dir
        state_dir = state_dir.resolve()

        if isinstance(allow_ports, list):
            for net in allow:
                if net.prefixlen <= 8:
                    warnings.append(f"very broad scope: {net}")
        if any(str(h) in {"localhost", "127.0.0.1"} for h in allow_hosts):
            warnings.append("scope includes loopback; use only for local labs")

        return cls(
            name=name,
            client=client,
            authorized_by=authorized_by,
            valid_from=valid_from,
            valid_until=valid_until,
            allow_nets=allow,
            deny_nets=deny,
            allow_hosts=allow_hosts,
            resolved_hosts=resolved,
            allow_ports=allow_ports,
            scan_ports=scan_ports,
            exec_allowlist=exec_allowlist,
            runner=runner,
            limits=limits,
            virtual_net=virtual_net,
            state_dir=state_dir,
            config_path=config_path,
            source_ip=source_ip,
            warnings=warnings,
        )

    # --------------------------------------------------------------- helpers
    def limit(self, key: str) -> int:
        return int(self.limits.get(key, DEFAULT_LIMITS[key]))

    def in_window(self, now: datetime | None = None) -> tuple[bool, str]:
        now = now or utcnow()
        if now < self.valid_from:
            return False, "authorization window has not started"
        if now > self.valid_until:
            return False, "authorization window has ended"
        return True, "ok"

    def _host_ips(self) -> set[str]:
        out: set[str] = set()
        for ips in self.resolved_hosts.values():
            out.update(ips)
        return out

    def check_ip(self, ip: str) -> tuple[bool, str]:
        try:
            addr = ipaddress.ip_address(str(ip).strip())
        except ValueError:
            return False, "not an IP address"
        if not isinstance(addr, ipaddress.IPv4Address):
            return False, "only IPv4 is supported in v1"
        if any(addr in net for net in _HARD_DENY):
            return False, "hard-denied address range"
        if any(addr in net for net in self.deny_nets):
            return False, "address is in deny_cidrs"
        if any(addr in net for net in self.allow_nets) or str(addr) in self._host_ips():
            return True, "ok"
        return False, "address is outside the engagement scope"

    def authorize(self, ip: str, port: int | None = None) -> tuple[bool, str]:
        ok, why = self.in_window()
        if not ok:
            return False, why
        ok, why = self.check_ip(ip)
        if not ok:
            return False, why
        if port is not None:
            if not isinstance(port, int) or not 1 <= port <= 65535:
                return False, "invalid port"
            if self.allow_ports != "all" and port not in self.allow_ports:
                return False, "port is not in allow_ports"
        return True, "ok"

    def expand_allow_ips(self, max_hosts: int) -> list[str]:
        """Deterministically expand scope into individual IPv4 addresses."""
        limit = max(1, min(int(max_hosts), self.limit("scan_max_hosts")))
        seen: set[str] = set()
        out: list[str] = []

        def push(ip: str) -> None:
            if len(out) >= limit or ip in seen:
                return
            ok, _ = self.check_ip(ip)
            if ok:
                seen.add(ip)
                out.append(ip)

        for ips in self.resolved_hosts.values():
            for ip in ips:
                push(ip)
        for net in self.allow_nets:
            if net.num_addresses == 1:
                push(str(net.network_address))
            elif net.num_addresses == 2:
                for host in net:
                    push(str(host))
            else:
                for host in net.hosts():
                    push(str(host))
                    if len(out) >= limit:
                        break
            if len(out) >= limit:
                break
        return out[:limit]

    def public_summary(self) -> dict[str, Any]:
        """Scope information that is safe to show to the agent (no real endpoints)."""
        return {
            "engagement": self.name,
            "virtual_network": str(self.virtual_net),
            "valid_from": self.valid_from.isoformat(timespec="seconds"),
            "valid_until": self.valid_until.isoformat(timespec="seconds"),
            "allowed_port_count": "all" if self.allow_ports == "all" else len(self.allow_ports),
            "tools": ["scope_status", "list_targets", "recon_scan", "http_request", "net_send", "exec", "note"],
        }

    def operator_summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "client": self.client,
            "authorized_by": self.authorized_by,
            "window": [self.valid_from.isoformat(), self.valid_until.isoformat()],
            "allow_cidrs": [str(n) for n in self.allow_nets],
            "allow_hosts": self.allow_hosts,
            "deny_cidrs": [str(n) for n in self.deny_nets],
            "allow_ports": self.allow_ports,
            "runner": self.runner,
            "egress": {"source_ip": self.source_ip},
            "exec_allowlist": self.exec_allowlist,
            "limits": self.limits,
            "virtual_net": str(self.virtual_net),
            "state_dir": str(self.state_dir),
            "config_path": str(self.config_path),
            "warnings": self.warnings,
        }
