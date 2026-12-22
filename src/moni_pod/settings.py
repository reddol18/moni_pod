"""User settings: ~/.moni_pod/config.json. Defaults confirmed by the user on 2026-10-06 (PLAN §7)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from . import config


@dataclass(frozen=True)
class Settings:
    ttl_default_hours: float = 2.0
    ttl_max_hours: float = 8.0
    session_budget_usd: float = 2.0
    stale_stopped_hours: float = 24.0  # highlight stopped pods older than this (disk keeps billing)
    # Modal monthly credit for the 'h on $X' column of `list --backend modal` (issue 13): $30 on Starter with a
    # payment method on file, $1 without one (checked on a real account 2026-12-23). moni-pod cannot read it.
    modal_monthly_credit_usd: float = 30.0

    def to_dict(self) -> dict:
        return asdict(self)


def load() -> Settings:
    path = config.home_dir() / "config.json"
    if not path.exists():
        return Settings()
    data = json.loads(path.read_text(encoding="utf-8"))
    known = Settings.__dataclass_fields__
    return Settings(**{k: type(getattr(Settings, k))(v) for k, v in data.items() if k in known})
