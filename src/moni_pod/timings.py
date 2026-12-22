"""Measured timings: ~/.moni_pod/timings.json (issue 7 "learn from real runs", issue 10 cold vs warm).

One entry per measurement: which workload or model, which GPU, which phase, how long, how many results,
cold (fresh pod, first result) or warm (pod up, model loaded). Prompts and outputs are never stored:
the entry has numbers and ids only. `estimate` prefers these over the built-in assumed figures.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import config
from .fsutil import file_lock, write_json_atomic
from .ledger import to_iso, utcnow

SCHEMA_VERSION = 1
PHASES = ("download", "startup", "generate", "retrieve")


@dataclass
class Timing:
    phase: str  # download | startup | generate | retrieve
    seconds: float
    gpu: str  # GPU type id the run was on
    workload: str | None = None  # workload id (estimate profiles); None for a bare model download
    model: str | None = None  # Hugging Face repo id, for downloads
    results: int = 1  # generate: results produced in `seconds`; retrieve: results copied off in `seconds`
    warm: bool = False  # generate: pod already up and model loaded
    gb: float | None = None  # download: size on disk
    pod_id: str | None = None
    at: str = field(default_factory=lambda: to_iso(utcnow()))
    note: str = ""  # free text from the user, e.g. "1024px 28 steps"; never a prompt
    mb: float | None = None  # retrieve: size copied off the pod (MB), ADR-0013

    def __post_init__(self):
        if self.phase not in PHASES:
            raise ValueError(f"phase must be one of {PHASES}")
        if self.seconds <= 0:
            raise ValueError("seconds must be positive")
        if self.results < 1:
            raise ValueError("results must be >= 1")
        if self.phase == "download" and not self.gb:
            raise ValueError("a download timing needs its size (gb)")
        if self.phase == "retrieve" and not self.mb:
            raise ValueError("a retrieve timing needs its size (mb)")
        if self.mb is not None and self.mb <= 0:
            raise ValueError("mb must be positive")
        if self.phase in ("startup", "generate") and not self.workload:
            raise ValueError("startup and generate timings need a workload id")


class Timings:
    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home else config.home_dir()
        self.path = self.home / "timings.json"
        self.lock_path = self.home / "timings.lock"

    def load(self) -> list[Timing]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        known = Timing.__dataclass_fields__
        return [Timing(**{k: v for k, v in t.items() if k in known}) for t in data.get("timings", [])]

    def add(self, t: Timing) -> None:
        self.add_many([t])

    def add_many(self, ts: list[Timing]) -> None:
        with file_lock(self.lock_path, 10.0):
            items = self.load()
            items.extend(ts)
            write_json_atomic(self.path, {"version": SCHEMA_VERSION, "timings": [asdict(x) for x in items]})


# ---- import (`moni-pod timing import file.jsonl`) ---------------------------------------
# Only these keys may appear in a line: numbers and ids. Anything else (a prompt, an output path, a caption) makes
# the line - and so the whole file - refused, so content cannot be smuggled into timings.json.
IMPORT_FIELDS = {"phase": str, "seconds": (int, float), "results": int, "warm": bool, "workload": str, "gpu": str,
                 "gb": (int, float), "mb": (int, float), "model": str, "note": str}
NOTE_MAX = 120


def parse_import(text: str, *, gpu: str | None = None, workload: str | None = None,
                 pod_id: str | None = None) -> tuple[list[Timing], list[str]]:
    """JSON Lines -> Timings. Missing gpu/workload come from the arguments. Returns (timings, errors); the caller
    records nothing when there is any error (all or nothing: a fixed file can be imported again without duplicates).
    Blank lines and lines starting with # are skipped."""
    out: list[Timing] = []
    errors: list[str] = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError as e:
            errors.append(f"line {n}: not JSON ({e.msg})")
            continue
        if not isinstance(d, dict):
            errors.append(f"line {n}: not a JSON object")
            continue
        extra = sorted(set(d) - set(IMPORT_FIELDS))
        if extra:
            errors.append(f"line {n}: fields not allowed: {', '.join(extra)} (allowed: {', '.join(IMPORT_FIELDS)})")
            continue
        bad = [k for k, v in d.items() if v is not None and (not isinstance(v, IMPORT_FIELDS[k])
                                                             or (isinstance(v, bool) and IMPORT_FIELDS[k] is not bool))]
        if bad:
            errors.append(f"line {n}: wrong type for {', '.join(bad)}")
            continue
        if len(d.get("note") or "") > NOTE_MAX:
            errors.append(f"line {n}: note longer than {NOTE_MAX} characters (numbers and settings only, never a prompt)")
            continue
        if "phase" not in d or "seconds" not in d:
            errors.append(f"line {n}: needs phase and seconds")
            continue
        g = d.get("gpu") or gpu
        if not g:
            errors.append(f"line {n}: no gpu (give it in the line, --gpu or --pod)")
            continue
        try:
            out.append(Timing(phase=d["phase"], seconds=float(d["seconds"]), gpu=g,
                              workload=d.get("workload") or workload,
                              model=d.get("model"), results=1 if d.get("results") is None else d["results"],
                              warm=bool(d.get("warm", False)),
                              gb=d.get("gb"), mb=d.get("mb"), pod_id=pod_id, note=d.get("note") or ""))
        except (ValueError, TypeError) as e:
            errors.append(f"line {n}: {e}")
    return out, errors


# ---- aggregation used by estimate -------------------------------------------------------
# A timing measured on Modal names its GPU like estimate's Modal rows: "Modal L40S", "Modal A100 80GB" (issue 13).
MODAL_GPU_PREFIX = "Modal "
COLD_START_PHASES = ("download", "startup")


def is_modal(gpu: str) -> bool:
    return gpu.startswith(MODAL_GPU_PREFIX)


def for_backend(items: list[Timing], backend: str) -> list[Timing]:
    """The timings that describe one backend's cold start (download, startup; issue 13).
    runpod: timings measured on Modal are left out (a Modal container has no pip install, a pod does).
    modal: download timings measured on Modal when there are any (throughput is pooled over every model, like
    download_gb_per_sec), and per workload the Modal-measured startups when there are any; otherwise the others (a
    measurement elsewhere still beats an assumption). generate and retrieve timings are kept as they are: generate
    is matched by exact GPU id, so "Modal L40S" never stands in for a RunPod "NVIDIA L40S"."""
    if backend == "runpod":
        return [t for t in items if not is_modal(t.gpu)]

    def key(t: Timing):
        return (t.phase, t.workload if t.phase == "startup" else None)
    modal_keys = {key(t) for t in items if t.phase in COLD_START_PHASES and is_modal(t.gpu)}
    return [t for t in items if t.phase not in COLD_START_PHASES or key(t) not in modal_keys or is_modal(t.gpu)]


def sec_per_result(items: list[Timing], workload: str, gpu: str) -> tuple[float, int] | None:
    """(median seconds per result, number of measurements) of warm generate runs; cold ones if no warm."""
    gen = [t for t in items if t.phase == "generate" and t.workload == workload and t.gpu == gpu]
    pick = [t for t in gen if t.warm] or gen
    if not pick:
        return None
    return statistics.median(t.seconds / t.results for t in pick), len(pick)


def startup_sec(items: list[Timing], workload: str) -> tuple[float, int] | None:
    """Median startup (deps + model load) for a workload, any GPU (disk and CPU bound more than GPU bound)."""
    s = [t.seconds for t in items if t.phase == "startup" and t.workload == workload]
    return (statistics.median(s), len(s)) if s else None


def download_gb_per_sec(items: list[Timing]) -> tuple[float, int] | None:
    """Median download throughput over every measured download (GB/s)."""
    s = [t.gb / t.seconds for t in items if t.phase == "download" and t.gb]
    return (statistics.median(s), len(s)) if s else None


def retrieve_mb_per_sec(items: list[Timing]) -> tuple[float, int] | None:
    """Median throughput of copying results off the pod over every measured retrieve (MB/s, ADR-0013). Any GPU and
    workload: it is bound by the network path to the user's machine, not by the GPU."""
    s = [t.mb / t.seconds for t in items if t.phase == "retrieve" and t.mb]
    return (statistics.median(s), len(s)) if s else None


def retrieve_mb_per_result(items: list[Timing], workload: str) -> tuple[float, int] | None:
    """Median output size per result (MB) from the retrieve timings of one workload."""
    s = [t.mb / t.results for t in items if t.phase == "retrieve" and t.mb and t.workload == workload]
    return (statistics.median(s), len(s)) if s else None
