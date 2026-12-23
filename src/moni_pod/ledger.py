"""Ledger: ~/.moni_pod/ledger.json — one record per pod moni_pod created.

A record keeps what the user agreed to (GPU, rate, TTL, budget) and the pod's run intervals,
so cost can be estimated without asking RunPod. Writes are atomic (temp file + os.replace)
and serialized with a lock file (fsutil).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .fsutil import LockTimeout, file_lock, write_json_atomic

SCHEMA_VERSION = 1

RUNNING = "RUNNING"
EXITED = "EXITED"
TERMINATED = "TERMINATED"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class Run:
    start: str
    stop: str | None = None


@dataclass
class PodRecord:
    pod_id: str
    name: str
    session_id: str
    created_at: str
    compute: str  # "GPU" | "CPU"
    hw_id: str  # GPU type id or CPU flavor id
    hw_count: int
    cost_per_hr: float  # running rate in USD/h at creation (RunPod `cost`)
    running_disk_per_hr: float = 0.0  # disk charge while running, added on top (cost.py)
    container_disk_gb: int = 0
    volume_gb: int = 0  # mounts.persistent.size; billed while stopped
    ttl_sec: int = 0
    deadline: str | None = None  # absolute auto-stop time of the current run
    budget_usd: float | None = None
    status: str = RUNNING
    runs: list[Run] = field(default_factory=list)
    terminated_at: str | None = None
    retrieved: bool | None = None  # user confirmed results were copied off the pod
    billed_usd: float | None = None  # RunPod billing figure at close
    closed: bool = False
    # Issue 8: model prefetch. At start: model, sizes, estimate. After `moni-pod prefetch-status`: state,
    # download_started/finished (UTC), seconds, bytes - billed GPU time shown as its own line in status.
    prefetch: dict | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "PodRecord":
        d = dict(d)
        d["runs"] = [Run(**r) for r in d.get("runs", [])]
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})

    def to_dict(self) -> dict:
        return asdict(self)


MODAL_RUNNING = "RUNNING"
MODAL_DONE = "DONE"  # `modal run` exited 0
MODAL_FAILED = "FAILED"  # non-zero exit (the app may have run and billed for a while)
MODAL_INTERRUPTED = "INTERRUPTED"  # Ctrl+C while it ran


@dataclass
class ModalRun:
    """One `moni-pod modal-run` (issue 21 A / issue 20): kept beside the pods in ledger.json under "modal_runs".
    Never holds the Modal workspace name, the token or a secret-looking argument value."""
    run_id: str  # local id, e.g. "mr-1a2b3c4d"
    session_id: str
    script: str  # as given, e.g. "dogfood/x/modal_app.py::main"
    args: list[str]  # after `--`, secret-looking values redacted
    gpu: str  # Modal name from the price table, e.g. "L40S"
    gpu_count: int
    rate_per_hr: float  # static Modal $/h x count at the time of the run
    started_at: str
    est_usd: float  # the approved estimate
    est_sec: float | None = None
    est_tag: str = "A"  # M = every part measured, A = some part assumed
    workload: str | None = None
    count: int | None = None
    budget_usd: float | None = None
    token_id: str | None = None
    app_id: str | None = None  # "ap-..." from the "View run at" line
    ended_at: str | None = None
    exit_code: int | None = None
    status: str = MODAL_RUNNING
    billed_usd: float | None = None  # `modal billing report --json`, sum of `cost` for this app id
    billed_checked_at: str | None = None
    billed_final: bool = False  # False while the figure may still grow (ADR-0012 revision)

    @classmethod
    def from_dict(cls, d: dict) -> "ModalRun":
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in known})

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def spend_usd(self) -> float:
        """What counts against the session budget: billed when known, else the approved estimate."""
        return self.billed_usd if self.billed_usd is not None else self.est_usd


LedgerLockTimeout = LockTimeout  # backwards-compatible name


class Ledger:
    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home else config.home_dir()
        self.path = self.home / "ledger.json"
        self.lock_path = self.home / "ledger.lock"

    # ---- read -------------------------------------------------------------
    def _raw(self) -> dict:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def load(self) -> dict[str, PodRecord]:
        return {pid: PodRecord.from_dict(rec) for pid, rec in self._raw().get("pods", {}).items()}

    def get(self, pod_id: str) -> PodRecord | None:
        return self.load().get(pod_id)

    def load_modal(self) -> list[ModalRun]:
        """Modal runs, oldest first (issue 21 A)."""
        return [ModalRun.from_dict(r) for r in self._raw().get("modal_runs", []) if isinstance(r, dict)]

    # ---- write ------------------------------------------------------------
    def _locked(self, timeout: float = 10.0):
        return file_lock(self.lock_path, timeout)

    def _save(self, pods: dict[str, PodRecord], modal_runs: list[ModalRun] | None = None) -> None:
        """Pod writes keep the Modal runs as they are (and the other way round)."""
        if modal_runs is None:
            modal_runs = self.load_modal()
        payload = {"version": SCHEMA_VERSION, "pods": {pid: r.to_dict() for pid, r in pods.items()}}
        if modal_runs:
            payload["modal_runs"] = [r.to_dict() for r in modal_runs]
        write_json_atomic(self.path, payload)

    def add_modal(self, run: ModalRun) -> None:
        with self._locked():
            runs = self.load_modal()
            runs.append(run)
            self._save(self.load(), runs)

    def update_modal(self, run_id: str, **fields) -> ModalRun:
        with self._locked():
            runs = self.load_modal()
            for r in runs:
                if r.run_id == run_id:
                    for k, v in fields.items():
                        if k not in ModalRun.__dataclass_fields__:
                            raise AttributeError(k)
                        setattr(r, k, v)
                    self._save(self.load(), runs)
                    return r
            raise KeyError(run_id)

    def upsert(self, record: PodRecord) -> None:
        with self._locked():
            pods = self.load()
            pods[record.pod_id] = record
            self._save(pods)

    def update(self, pod_id: str, **fields) -> PodRecord:
        with self._locked():
            pods = self.load()
            rec = pods[pod_id]
            for k, v in fields.items():
                if k not in PodRecord.__dataclass_fields__:
                    raise AttributeError(k)
                setattr(rec, k, v)
            self._save(pods)
            return rec

    def mark_stopped(self, pod_id: str, at: datetime | None = None) -> PodRecord:
        """Close the open run. Idempotent for an already-stopped pod."""
        at_s = to_iso(at or utcnow())
        with self._locked():
            pods = self.load()
            rec = pods[pod_id]
            if rec.runs and rec.runs[-1].stop is None:
                rec.runs[-1].stop = at_s
            rec.status = EXITED
            rec.deadline = None
            self._save(pods)
            return rec

    def mark_started(self, pod_id: str, ttl_sec: int, at: datetime | None = None) -> PodRecord:
        at_dt = at or utcnow()
        with self._locked():
            pods = self.load()
            rec = pods[pod_id]
            if not rec.runs or rec.runs[-1].stop is not None:
                rec.runs.append(Run(start=to_iso(at_dt)))
            rec.status = RUNNING
            rec.ttl_sec = ttl_sec
            rec.deadline = to_iso(datetime.fromtimestamp(at_dt.timestamp() + ttl_sec, timezone.utc))
            self._save(pods)
            return rec

    def mark_terminated(self, pod_id: str, at: datetime | None = None) -> PodRecord:
        at_s = to_iso(at or utcnow())
        with self._locked():
            pods = self.load()
            rec = pods[pod_id]
            if rec.runs and rec.runs[-1].stop is None:
                rec.runs[-1].stop = at_s
            rec.status = TERMINATED
            rec.deadline = None
            rec.terminated_at = at_s
            self._save(pods)
            return rec
