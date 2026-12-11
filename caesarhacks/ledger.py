from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any, Iterator

from .util import atomic_write_text, canonical_json, iso_now, sha256_hex, utcnow

EVIDENCE_MAX_BYTES = 1_048_576


class Ledger:
    """Append-only, hash-chained audit trail plus an evidence store."""

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "ledger.jsonl"
        self.evidence_dir = self.state_dir / "evidence"
        self.evidence_dir.mkdir(exist_ok=True)
        self.seq = 0
        self.last_hash = "0" * 64
        if self.path.is_file():
            try:
                with self.path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        self.seq = max(self.seq, int(event.get("seq", 0)))
                        self.last_hash = event.get("hash", self.last_hash)
            except OSError:
                pass

    # ------------------------------------------------------------------ audit
    def append(self, event_type: str, **fields: Any) -> dict[str, Any]:
        event: dict[str, Any] = {
            "seq": self.seq + 1,
            "ts": iso_now(),
            "type": event_type,
            "prev": self.last_hash,
        }
        event.update(fields)
        event["hash"] = sha256_hex(
            (self.last_hash + canonical_json(event)).encode("utf-8")
        )
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")
        self.seq += 1
        self.last_hash = event["hash"]
        return event

    def iter_events(self, *, limit: int | None = None) -> Iterator[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if self.path.is_file():
            with self.path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        events.append({"type": "corrupt-line"})
        if limit is not None:
            events = events[-limit:]
        yield from events

    def count(self, event_type: str) -> int:
        return sum(1 for ev in self.iter_events() if ev.get("type") == event_type)

    def verify(self) -> list[str]:
        problems: list[str] = []
        prev = "0" * 64
        expected_seq = 1
        for event in self.iter_events():
            if event.get("type") == "corrupt-line":
                problems.append("unparseable ledger line")
                continue
            if int(event.get("seq", 0)) != expected_seq:
                problems.append(f"sequence gap at seq {event.get('seq')}")
            if event.get("prev") != prev:
                problems.append(f"chain break at seq {event.get('seq')}")
            claimed = event.pop("hash", None)
            actual = sha256_hex((prev + canonical_json(event)).encode("utf-8"))
            if claimed != actual:
                problems.append(f"hash mismatch at seq {event.get('seq')}")
            prev = claimed or prev
            expected_seq += 1
        return problems

    # --------------------------------------------------------------- evidence
    def put_evidence(self, data: bytes, meta: dict[str, Any]) -> dict[str, Any]:
        data = data[:EVIDENCE_MAX_BYTES]
        stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
        name = f"ev-{stamp}-{secrets.token_hex(3)}"
        path = self.evidence_dir / f"{name}.bin"
        path.write_bytes(data)
        digest = sha256_hex(data)
        meta_path = self.evidence_dir / f"{name}.json"
        atomic_write_text(meta_path, json.dumps(
            {"id": name, "sha256": digest, "bytes": len(data), **meta},
            indent=2, ensure_ascii=False) + "\n")
        return {"id": name, "path": str(path), "sha256": digest, "bytes": len(data)}

    # ---------------------------------------------------------------- journal
    def add_journal(self, text: str, tags: list[str] | None = None) -> str:
        note_id = f"note-{secrets.token_hex(4)}"
        journal = self.state_dir / "journal.md"
        header = f"\n## {iso_now()} · {note_id}\n"
        if tags:
            header += f"tags: {', '.join(tags)}\n"
        with journal.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(header + "\n" + text.strip() + "\n")
        return note_id
