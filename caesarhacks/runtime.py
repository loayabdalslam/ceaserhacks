from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .ledger import Ledger
from .runners import BaseRunner, build_runner
from .util import utcnow
from .vault import Vault

if TYPE_CHECKING:  # pragma: no cover
    from .config import Engagement


class ActionMeter:
    """Per-process rate limiter + persisted total action budget."""

    def __init__(self, cfg: "Engagement", ledger: Ledger):
        self.cfg = cfg
        self.ledger = ledger
        self.per_minute = cfg.limit("max_actions_per_minute")
        self.max_total = cfg.limit("max_total_actions")
        self.total = ledger.count("tool_call")
        self.recent: deque[float] = deque()

    def begin(self) -> str | None:
        """Return a denial reason, or None when the action is allowed."""
        now = time.monotonic()
        while self.recent and now - self.recent[0] > 60:
            self.recent.popleft()
        if self.total >= self.max_total:
            return "engagement action budget exhausted"
        if len(self.recent) >= self.per_minute:
            return "action rate limit reached; wait a minute and retry"
        self.recent.append(now)
        self.total += 1
        return None


@dataclass
class Ctx:
    cfg: "Engagement"
    vault: Vault
    ledger: Ledger
    runner: BaseRunner
    meter: ActionMeter
    started_at: datetime = field(default_factory=utcnow)

    @property
    def kill_file(self) -> Path:
        return self.cfg.state_dir / "KILL"

    def suspended(self) -> bool:
        return self.kill_file.exists()


def build_context(cfg: "Engagement") -> Ctx:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    vault = Vault(cfg)
    ledger = Ledger(cfg.state_dir)
    runner = build_runner(cfg.runner)
    if cfg.source_ip:
        runner.bind_address = cfg.source_ip
    return Ctx(cfg=cfg, vault=vault, ledger=ledger, runner=runner,
               meter=ActionMeter(cfg, ledger))
