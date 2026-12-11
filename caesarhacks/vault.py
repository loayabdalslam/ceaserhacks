from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TYPE_CHECKING

from .util import atomic_write_json, iso_now, new_id

if TYPE_CHECKING:  # pragma: no cover
    from .config import Engagement

_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_HANDLE_RE = re.compile(r"^t-[0-9a-f]{8}$")


@dataclass
class Target:
    handle: str
    real_ip: str
    virtual_ip: str
    source: str = "scan"
    hostnames: list[str] = field(default_factory=list)
    ports: dict[str, dict[str, Any]] = field(default_factory=dict)
    first_seen: str = field(default_factory=iso_now)

    def add_hostname(self, name: str) -> None:
        name = (name or "").strip().lower()
        if name and name not in self.hostnames:
            self.hostnames.append(name)

    def add_port(self, port: int, service: str, banner: str = "", **extra: Any) -> None:
        entry = self.ports.setdefault(str(port), {})
        if service:
            entry["service"] = service
        if banner:
            entry["banner"] = banner[:400]
        for key, value in extra.items():
            if value is not None:
                entry[key] = value

    @property
    def aliases(self) -> list[str]:
        names = list(self.hostnames)
        if self.real_ip == "127.0.0.1":
            names.append("localhost")
        return names

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            "real_ip": self.real_ip,
            "virtual_ip": self.virtual_ip,
            "source": self.source,
            "hostnames": self.hostnames,
            "ports": self.ports,
            "first_seen": self.first_seen,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Target":
        return cls(
            handle=str(data["handle"]),
            real_ip=str(data["real_ip"]),
            virtual_ip=str(data["virtual_ip"]),
            source=str(data.get("source", "scan")),
            hostnames=[str(h) for h in data.get("hostnames", [])],
            ports={str(k): dict(v) for k, v in (data.get("ports") or {}).items()},
            first_seen=str(data.get("first_seen") or iso_now()),
        )


class Vault:
    """Operator-side truth: handle <-> virtual address <-> real endpoint."""

    def __init__(self, cfg: "Engagement"):
        self.cfg = cfg
        self.path = cfg.state_dir / "vault.json"
        self.vnet = cfg.virtual_net
        self.max_targets = cfg.limit("max_targets")
        self.targets: dict[str, Target] = {}
        self.by_real: dict[str, str] = {}
        self.by_virtual: dict[str, str] = {}
        self.dirty = False
        if self.path.is_file():
            self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for item in (raw.get("targets") or {}).values():
            try:
                target = Target.from_dict(item)
            except (KeyError, TypeError, ValueError):
                continue
            self.targets[target.handle] = target
            self.by_real[target.real_ip] = target.handle
            self.by_virtual[target.virtual_ip] = target.handle

    def save(self) -> None:
        if not self.dirty:
            return
        atomic_write_json(self.path, {
            "version": 1,
            "virtual_net": str(self.vnet),
            "updated": iso_now(),
            "targets": {h: t.to_dict() for h, t in self.targets.items()},
        })
        self.dirty = False

    # --------------------------------------------------------------- lookup
    def get(self, handle: str) -> Target | None:
        return self.targets.get(handle)

    def by_real_ip(self, ip: str) -> Target | None:
        handle = self.by_real.get(ip)
        return self.targets.get(handle) if handle else None

    def by_virtual_ip(self, ip: str) -> Target | None:
        handle = self.by_virtual.get(ip)
        return self.targets.get(handle) if handle else None

    def resolve_ref(self, ref: str) -> Target | None:
        """Agent references are handles or virtual IPs only. Real IPs are rejected."""
        ref = str(ref or "").strip()
        if not ref:
            return None
        if _HANDLE_RE.match(ref):
            return self.targets.get(ref)
        try:
            addr = ipaddress.ip_address(ref)
        except ValueError:
            return None
        if isinstance(addr, ipaddress.IPv4Address) and addr in self.vnet:
            return self.by_virtual_ip(str(addr))
        return None

    # ------------------------------------------------------------- allocation
    def _allocate_virtual(self, real_ip: str) -> str:
        used = set(self.by_virtual)
        real = ipaddress.IPv4Address(real_ip)
        if self.vnet.prefixlen == 16:
            packed = real.packed
            candidate = f"172.30.{packed[2]}.{packed[3]}"
            candidate_addr = ipaddress.IPv4Address(candidate)
            if (candidate_addr in self.vnet
                    and candidate_addr not in {self.vnet.network_address, self.vnet.broadcast_address}
                    and candidate not in used):
                return candidate
        for host in self.vnet.hosts():
            candidate = str(host)
            if candidate not in used:
                return candidate
        raise RuntimeError("virtual address space exhausted")

    def _config_hostnames(self, real_ip: str) -> list[str]:
        return [name for name, ips in self.cfg.resolved_hosts.items() if real_ip in ips]

    def ensure_target(
        self,
        real_ip: str,
        *,
        source: str = "scan",
        hostname: str | None = None,
        runner: str | None = None,  # reserved for future per-target adapters
    ) -> Target | None:
        real_ip = str(ipaddress.IPv4Address(real_ip))
        names = self._config_hostnames(real_ip)
        existing = self.by_real_ip(real_ip)
        if existing:
            for name in names:
                existing.add_hostname(name)
            if hostname:
                existing.add_hostname(hostname)
            self.dirty = True
            return existing
        if len(self.targets) >= self.max_targets:
            return None
        ok, _ = self.cfg.check_ip(real_ip)
        if not ok:
            return None
        handle = new_id("t", 4)
        while handle in self.targets:
            handle = new_id("t", 4)
        target = Target(
            handle=handle,
            real_ip=real_ip,
            virtual_ip=self._allocate_virtual(real_ip),
            source=source,
        )
        for name in names:
            target.add_hostname(name)
        if hostname:
            target.add_hostname(hostname)
        self.targets[handle] = target
        self.by_real[real_ip] = handle
        self.by_virtual[target.virtual_ip] = handle
        self.dirty = True
        return target

    # --------------------------------------------------------- text shielding
    def virtualize_text(self, text: str) -> str:
        """Replace real endpoints with their virtual aliases.

        Unknown in-scope IPv4 addresses become new (reference-discovered)
        targets. Out-of-scope addresses are redacted. Known real hostnames are
        replaced with vhost-<handle>.
        """
        if not text:
            return text
        # hostnames first (longest first to avoid partial overlaps)
        pairs: list[tuple[str, Target]] = []
        for target in self.targets.values():
            for name in target.aliases:
                if name:
                    pairs.append((name, target))
        for name, target in sorted(pairs, key=lambda item: len(item[0]), reverse=True):
            pattern = re.compile(
                r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", re.IGNORECASE
            )
            text = pattern.sub(f"vhost-{target.handle}", text)

        def replace_ip(match: re.Match[str]) -> str:
            raw = match.group(0)
            try:
                addr = ipaddress.ip_address(raw)
            except ValueError:
                return raw
            if not isinstance(addr, ipaddress.IPv4Address):
                return raw
            if addr in self.vnet:
                return raw
            known = self.by_real_ip(str(addr))
            if known:
                return known.virtual_ip
            ok, _ = self.cfg.check_ip(str(addr))
            if ok:
                target = self.ensure_target(str(addr), source="reference")
                if target:
                    return target.virtual_ip
            return "[redacted-ip]"

        return _IPV4_RE.sub(replace_ip, text)
