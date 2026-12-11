from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utcnow().isoformat(timespec="seconds")


def iso_in(days: int) -> str:
    return (utcnow() + timedelta(days=days)).isoformat(timespec="seconds")


def parse_iso_datetime(value: str, *, end_of_day: bool = False) -> datetime:
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"invalid ISO date/time: {value!r}") from exc
    if dt.tzinfo is None:
        if len(raw) == 10:
            default = time(23, 59, 59) if end_of_day else time(0, 0, 0)
            dt = datetime.combine(dt.date(), default)
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_ipv4(text: str) -> str | None:
    try:
        import ipaddress

        return str(ipaddress.IPv4Address(str(text).strip()))
    except ValueError:
        return None


def find_ipv4(text: str) -> list[str]:
    return _IPV4_RE.findall(text or "")


def atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def new_id(prefix: str, nbytes: int = 4) -> str:
    return f"{prefix}-{secrets.token_hex(nbytes)}"


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "engagement"
