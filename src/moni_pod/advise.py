"""`moni-pod advise`: RunPod or Modal for a usage plan (issue 21 part B, ADR-0012 note 0.3.2).

Read-only. From a plan - which workload, how many results, how often, by when - it says which backend and GPU to
use and why, with every number tagged M (measured, timings.json) or A (assumed, with a source), like `estimate`.

Which backends are usable is checked by existence only:
- RunPod: moni-pod's own key lookup finds RUNPOD_API_KEY (the value is never printed).
- Modal: the `modal` CLI is on PATH or in uv's tool folder, AND ~/.modal.toml exists or MODAL_TOKEN_ID is set. The
  token file is never opened (ADR-0012 note 0.2.0).
Only one usable -> the best option on that one, and the output says no cross-backend comparison was made.

Per backend the cheapest option (estimate's rows: GPUs that fit the workload in VRAM and precision and have a
seconds-per-result figure) is priced as one run of N results:
- RunPod: pod start + model download (none with a network volume) + startup (dependency install + model load, as
  `estimate`) + N x s/result + copying the results off the pod; billed until someone stops the pod, so an idle tail
  (`--idle-min`, default 5 min, A) is added to the cost but not to the wall time.
- Modal: container start + model download (none when the model is already on a Modal Volume) + model load + N x
  s/result; billed for one scaledown_window after the work (`--script`: the script's own value via modal_script,
  else Modal's 60 s default). The first run of a new script also builds its image (CPU, not measured: a note).
RunPod figures stay those of `estimate`; the pod start and idle tail are separate, labelled additions.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import assumptions as A
from . import config
from . import estimate
from . import timings as timings_mod
from .assumptions import Figure, assumed

MAX_N = 10000  # break-even search range: 1..MAX_N results per run
BACKENDS = ("runpod", "modal")
CACHED_CHOICES = ("none", "runpod", "modal", "both")
IDLE_MIN_DEFAULT = 5.0
RUNPOD_POD_START_SEC = assumed(7, "container start 2-7 s after create with a cached image (docs/reports/"
                                  "2026-10-06-m2.md); an image the host has not cached takes longer")
MODAL_CONTAINER_START_SEC = assumed(7, "dogfood #13: local call to function entry ~7 s (scheduling + boot, "
                                       "ADR-0012); counted as billed (conservative)")
MODAL_DEFAULT_TIMEOUT_SEC = 300  # Modal's default function timeout (ADR-0012 M6)


def idle_tail(minutes: float | None) -> Figure:
    if minutes is None:
        return assumed(IDLE_MIN_DEFAULT * 60, "a pod bills until someone stops it: placeholder 5 min between the last "
                                              "result copied off and the stop (--idle-min); #10-B billed $0.1499 for "
                                              "~$0.08 of estimated compute")
    return assumed(minutes * 60, f"--idle-min {minutes:g}")


# ---- usability (existence checks only) ---------------------------------------------------------
def find_modal_cli() -> str | None:
    """`modal` on PATH, else in uv's tool bin or tool folder (`uv tool install modal`). Existence only."""
    exe = shutil.which("modal")
    if exe:
        return exe
    names = ["modal.exe", "modal"] if os.name == "nt" else ["modal"]
    home = Path.home()
    dirs: list[Path] = []
    if os.environ.get("UV_TOOL_BIN_DIR"):
        dirs.append(Path(os.environ["UV_TOOL_BIN_DIR"]))
    dirs.append(home / ".local" / "bin")
    tool_dirs: list[Path] = []
    if os.environ.get("UV_TOOL_DIR"):
        tool_dirs.append(Path(os.environ["UV_TOOL_DIR"]))
    if os.name == "nt" and os.environ.get("APPDATA"):
        tool_dirs.append(Path(os.environ["APPDATA"]) / "uv" / "tools")
    tool_dirs.append(Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "uv" / "tools")
    for td in tool_dirs:
        dirs += [td / "modal" / "Scripts", td / "modal" / "bin"]
    for d in dirs:
        for n in names:
            try:
                if (d / n).is_file():
                    return str(d / n)
            except OSError:
                continue
    return None


def modal_configured() -> bool:
    """~/.modal.toml exists or MODAL_TOKEN_ID is set. Neither the file nor the variable's value is read."""
    from . import modal_run
    return modal_run.modal_configured()


@dataclass
class Usability:
    runpod: bool
    modal: bool
    runpod_missing: list[str] = field(default_factory=list)
    modal_missing: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"runpod": {"usable": self.runpod, "missing": self.runpod_missing},
                "modal": {"usable": self.modal, "missing": self.modal_missing}}


def detect(key_present: Callable[[], bool] | None = None, cli: Callable[[], str | None] | None = None,
           configured: Callable[[], bool] | None = None) -> Usability:
    key_present = key_present or (lambda: config.load_api_key() is not None)
    cli = cli or find_modal_cli
    configured = configured or modal_configured
    rp_missing: list[str] = []
    if not key_present():
        rp_missing.append(f"{config.KEY_NAME} not found (environment variable, or a .env that moni-pod reads: "
                          f"{config.home_dir() / '.env'} is the place for an installed plugin)")
    md_missing: list[str] = []
    if not cli():
        md_missing.append("the `modal` CLI is not on PATH or in uv's tool folder (`uv tool install modal`)")
    if not configured():
        md_missing.append("Modal is not configured: no ~/.modal.toml and no MODAL_TOKEN_ID (the user runs "
                          "`modal setup` in their own terminal; moni-pod only checks that the file exists)")
    return Usability(not rp_missing, not md_missing, rp_missing, md_missing)


# ---- options ----------------------------------------------------------------------------------
def _sum_tag(figs: list[Figure]) -> str:
    return "measured" if all(f.tag == "measured" for f in figs) else "assumed"


@dataclass
class Option:
    backend: str
    gpu: str
    cloud: str
    rate_per_hr: float
    parts: list[tuple[str, Figure]]  # wall-time parts before the results (start, download, startup)
    spr: Figure  # seconds per result, warm
    per_result_extra: Figure | None  # RunPod: copying one result off the pod
    tail: tuple[str, Figure]  # billed after the work, not wall time (idle tail / scaledown)
    lower_bound: bool  # startup unknown
    cached: bool
    dropped: list[str] = field(default_factory=list)

    @property
    def fixed_sec(self) -> float:
        return sum(f.value for _, f in self.parts)

    @property
    def per_result_sec(self) -> float:
        return self.spr.value + (self.per_result_extra.value if self.per_result_extra else 0.0)

    def wall_sec(self, n: int) -> float:
        return self.fixed_sec + n * self.per_result_sec

    def billed_sec(self, n: int) -> float:
        return self.wall_sec(n) + self.tail[1].value

    def cost(self, n: int) -> float:
        return self.rate_per_hr * self.billed_sec(n) / 3600

    @property
    def fixed_usd(self) -> float:
        return self.rate_per_hr * (self.fixed_sec + self.tail[1].value) / 3600

    @property
    def usd_per_result(self) -> float:
        return self.rate_per_hr * self.per_result_sec / 3600

    def wall_tag(self) -> str:
        figs = [f for _, f in self.parts] + [self.spr] + ([self.per_result_extra] if self.per_result_extra else [])
        return _sum_tag(figs)

    def cost_tag(self) -> str:
        return "measured" if self.wall_tag() == "measured" and self.tail[1].tag == "measured" else "assumed"

    def to_dict(self, n: int) -> dict:
        def f(x: Figure) -> dict:
            return {"value": round(x.value, 3), "tag": "M" if x.tag == "measured" else "A", "source": x.source}
        return {"backend": self.backend, "gpu": self.gpu, "cloud": self.cloud, "rate_per_hr": round(self.rate_per_hr, 4),
                "model_cached": self.cached,
                "parts": [{"name": k, **f(v)} for k, v in self.parts],
                "sec_per_result": f(self.spr),
                "retrieve_sec_per_result": None if self.per_result_extra is None else f(self.per_result_extra),
                "tail": {"name": self.tail[0], **f(self.tail[1])},
                "wall_sec": {"value": round(self.wall_sec(n), 1), "tag": "M" if self.wall_tag() == "measured" else "A"},
                "billed_sec": round(self.billed_sec(n), 1),
                "total_usd": {"value": round(self.cost(n), 4), "tag": "M" if self.cost_tag() == "measured" else "A"},
                "lower_bound": self.lower_bound, "dropped": self.dropped}


def build_options(backend: str, workload: A.Workload, offers, stock_checked: bool, items: list[timings_mod.Timing],
                  *, count: int, cached: bool, modal_scaledown: Figure | None = None,
                  idle_min: float | None = None) -> tuple[list[Option], estimate.Estimate]:
    """Every option on one backend that can run the workload (fits, precision, has a seconds-per-result figure)."""
    e = estimate.build(workload, offers if backend == "runpod" else [], stock_checked, count=count, items=items,
                       backend=backend, session_budget=None, modal_scaledown=modal_scaledown)
    dl, st = e.download_sec, e.startup_sec
    ret_per = None
    if backend == "runpod" and e.retrieve_sec is not None:
        r = e.retrieve_sec
        ret_per = Figure(r.value / count, r.tag, r.source)
    if backend == "runpod":
        tail = ("idle until stopped", idle_tail(idle_min))
    else:
        sd = modal_scaledown or A.MODAL_SCALEDOWN_SEC
        tail = ("scaledown_window", sd)
    out: list[Option] = []
    for r in e.rows:
        if r.backend != backend or not r.fits or not r.precision_ok or r.sec_per_result is None:
            continue
        parts: list[tuple[str, Figure]] = [("pod start", RUNPOD_POD_START_SEC) if backend == "runpod"
                                           else ("container start", MODAL_CONTAINER_START_SEC)]
        if workload.model_gb is not None and not cached and dl is not None and dl.value > 0:
            parts.append(("model download", dl))
        if st is not None:
            parts.append(("dependency install + model load" if backend == "runpod" else "model load", st))
        out.append(Option(backend, r.gpu, r.cloud, r.rate_per_hr, parts, r.sec_per_result, ret_per, tail,
                          lower_bound=st is None, cached=cached and workload.model_gb is not None))
    return out, e


def best(options: list[Option], n: int) -> Option | None:
    ok = [o for o in options if not o.dropped]
    return min(ok, key=lambda o: (o.cost(n), o.rate_per_hr)) if ok else None


def side_cost(options: list[Option], n: int) -> float | None:
    b = best(options, n)
    return None if b is None else b.cost(n)


def break_even(rp: list[Option], md: list[Option], count: int, max_n: int = MAX_N) -> dict:
    """N in 1..max_n where the cheaper backend changes (same assumptions as the run; --deadline-min not applied)."""
    rp_ok = [o for o in rp if not o.dropped or all(d.startswith("wall time") for d in o.dropped)]
    md_ok = [o for o in md if not o.dropped or all(d.startswith("wall time") for d in o.dropped)]
    if not rp_ok or not md_ok:
        return {"range": [1, max_n], "flips": [], "nearest": None, "winner_at_1": None}

    def cheapest(opts, n):
        return min(o.cost(n) for o in opts)
    flips: list[dict] = []
    prev = None
    first = None
    for n in range(1, max_n + 1):
        c_rp, c_md = cheapest(rp_ok, n), cheapest(md_ok, n)
        w = "runpod" if c_rp < c_md - 1e-12 else "modal"
        if prev is None:
            first = w
        elif w != prev:
            flips.append({"n": n, "winner_from_here": w})
        prev = w
    nearest = min(flips, key=lambda f: abs(f["n"] - count))["n"] if flips else None
    return {"range": [1, max_n], "flips": flips[:5], "nearest": nearest, "winner_at_1": first}


# ---- the advice --------------------------------------------------------------------------------
@dataclass
class Advice:
    workload: A.Workload
    count: int
    runs_per_month: float | None
    deadline_min: float | None
    model_cached: str
    usable: Usability
    compared: bool
    sides: dict[str, Option | None]
    dropped: dict[str, list[str]]  # backend -> why options were dropped (deadline, timeout)
    recommended: Option | None
    break_even: dict | None
    reasons: list[str]
    notes: list[str]
    monthly: dict | None
    hint: str | None
    session_budget: float | None
    errors: list[str] = field(default_factory=list)
    measured_alt: dict[str, Option | None] = field(default_factory=dict)  # cheapest with a measured s/result

    def to_dict(self) -> dict:
        w = self.workload
        return {
            "workload": {"id": w.id, "title": w.title, "unit": w.unit, "model": w.model,
                         "model_gb": None if w.model_gb is None else {"value": w.model_gb.value,
                                                                       "tag": "M" if w.model_gb.tag == "measured" else "A"}},
            "count": self.count, "runs_per_month": self.runs_per_month, "deadline_min": self.deadline_min,
            "model_cached": self.model_cached, "usable": self.usable.to_dict(), "compared": self.compared,
            "sides": {b: (None if o is None else o.to_dict(self.count)) for b, o in self.sides.items()},
            "dropped": self.dropped,
            "measured_alternative": {b: (None if o is None else o.to_dict(self.count))
                                     for b, o in self.measured_alt.items()},
            "recommended": None if self.recommended is None else {
                "backend": self.recommended.backend, "gpu": self.recommended.gpu, "cloud": self.recommended.cloud,
                "total_usd": round(self.recommended.cost(self.count), 4),
                "wall_sec": round(self.recommended.wall_sec(self.count), 1),
                "tag": "M" if self.recommended.cost_tag() == "measured" else "A",
                "start_with": "/moni-pod:gpu-start" if self.recommended.backend == "runpod" else "/moni-pod:modal-run"},
            "break_even": self.break_even, "reasons": self.reasons, "notes": self.notes, "monthly": self.monthly,
            "hint": self.hint, "session_budget_usd": self.session_budget, "errors": self.errors,
            "read_only": True,
        }


def _cached_for(backend: str, model_cached: str) -> bool:
    return model_cached in (backend, "both")


def _usd(x: float) -> str:
    return f"${x:.4f}" if x < 0.1 else f"${x:.2f}"


def _monthly(workload: A.Workload, rp_pair: tuple[Option | None, Option | None] | None,
             md_pair: tuple[Option | None, Option | None] | None, count: int, runs: float, model_cached: str,
             credit: float | None) -> dict:
    """Monthly cost per backend, storage included. *_pair = (best option with the download, without it)."""
    out: dict = {"runs_per_month": runs, "count_per_run": count}
    gb = workload.model_gb.value if workload.model_gb is not None else None
    if rp_pair is not None and rp_pair[0] is not None:
        dl_opt, cached_opt = rp_pair
        redl = runs * dl_opt.cost(count)
        rp = {"gpu": dl_opt.gpu, "cloud": dl_opt.cloud, "redownload_usd": round(redl, 4)}
        if gb is not None and cached_opt is not None:
            vol_rate = A.network_volume_rate(gb)
            vol = gb * vol_rate.value
            with_vol = runs * cached_opt.cost(count) + vol
            rp.update({"network_volume_usd_per_month": round(vol, 2), "with_network_volume_usd": round(with_vol, 4),
                       "volume_rate_source": vol_rate.source})
            rp["cheaper"] = "network volume" if with_vol < redl else "re-download"
            rp["total_usd"] = round(min(redl, with_vol), 4)
        else:
            rp["cheaper"] = "re-download"
            rp["total_usd"] = round(redl, 4)
        out["runpod"] = rp
    if md_pair is not None and md_pair[0] is not None:
        dl_opt, cached_opt = md_pair
        cached_opt = cached_opt or dl_opt
        if gb is None:
            total, how = runs * dl_opt.cost(count), "no model download"
        elif _cached_for("modal", model_cached):
            total, how = runs * cached_opt.cost(count), "model already on a Modal Volume: no download"
        else:
            total = dl_opt.cost(count) + max(runs - 1, 0) * cached_opt.cost(count)
            how = "first run downloads the model to a Modal Volume, later runs load it from there"
        gib = gb / 1.073741824 if gb is not None else 0.0
        storage = max(gib - A.MODAL_VOLUME_FREE_GIB, 0) * A.MODAL_VOLUME_USD_PER_GIB_MONTH.value
        md = {"gpu": dl_opt.gpu, "how": how, "volume_usd_per_month": round(storage, 2),
              "total_usd": round(total + storage, 4), "credit_usd_per_month": credit}
        if credit is not None:
            md["beyond_credit_usd"] = round(max(total + storage - credit, 0.0), 4)
        out["modal"] = md
    if "runpod" in out and "modal" in out:
        out["cheaper"] = "runpod" if out["runpod"]["total_usd"] < out["modal"]["total_usd"] else "modal"
    return out


def build(workload: A.Workload, *, count: int, usable: Usability, offers=None, stock_checked: bool = True,
          items: list[timings_mod.Timing] | None = None, runs_per_month: float | None = None,
          deadline_min: float | None = None, model_cached: str = "none", modal_scaledown: Figure | None = None,
          modal_timeout_sec: float | None = None, script: str | None = None, idle_min: float | None = None,
          session_budget: float | None = None, modal_credit: float | None = None,
          runpod_error: str | None = None) -> Advice:
    if count < 1:
        raise estimate.EstimateError("count must be >= 1")
    if model_cached not in CACHED_CHOICES:
        raise estimate.EstimateError(f"--model-cached must be one of {', '.join(CACHED_CHOICES)}")
    items = items or []
    notes: list[str] = []
    errors: list[str] = []
    use = {"runpod": usable.runpod and runpod_error is None, "modal": usable.modal}
    if runpod_error:
        errors.append(f"RunPod not compared: {runpod_error}")
    opts: dict[str, list[Option]] = {}
    pairs: dict[str, tuple[Option | None, Option | None]] = {}
    dropped: dict[str, list[str]] = {}
    for b in BACKENDS:
        if not use[b]:
            continue
        cached = _cached_for(b, model_cached)
        o, _ = build_options(b, workload, offers or [], stock_checked, items, count=count, cached=cached,
                             modal_scaledown=modal_scaledown, idle_min=idle_min)
        why: list[str] = []
        for x in o:
            if deadline_min is not None and x.wall_sec(count) > deadline_min * 60 + 1e-9:
                x.dropped.append(f"wall time {estimate._dur(x.wall_sec(count))} > --deadline-min {deadline_min:g}")
            if b == "modal":
                to = modal_timeout_sec
                run_sec = x.wall_sec(count) - MODAL_CONTAINER_START_SEC.value
                if to is not None and run_sec > to + 1e-9:
                    x.dropped.append(f"one call needs {estimate._dur(run_sec)} > the script's timeout={to:g} s")
        if o and all(x.dropped for x in o):
            fastest = min(o, key=lambda x: x.wall_sec(count))
            why.append(f"every {b} option was dropped; the fastest, {fastest.gpu}, needs "
                       f"{estimate._dur(fastest.wall_sec(count))}: " + "; ".join(fastest.dropped))
        elif not o:
            why.append(f"no {b} GPU that fits {workload.id} has a seconds-per-{workload.unit} figure "
                       "(record one with `moni-pod timing add`)")
        n_deadline = sum(1 for x in o if any(d.startswith("wall time") for d in x.dropped))
        if n_deadline and not all(x.dropped for x in o):
            why.append(f"{n_deadline} {b} option(s) dropped by --deadline-min {deadline_min:g}")
        opts[b] = o
        dropped[b] = why
        # monthly: the same option with and without the download
        o_dl, _ = build_options(b, workload, offers or [], stock_checked, items, count=count, cached=False,
                                modal_scaledown=modal_scaledown, idle_min=idle_min)
        o_c, _ = build_options(b, workload, offers or [], stock_checked, items, count=count, cached=True,
                               modal_scaledown=modal_scaledown, idle_min=idle_min)
        b_dl = best(o_dl, count)
        b_c = next((x for x in o_c if b_dl and x.gpu == b_dl.gpu and x.cloud == b_dl.cloud), None)
        pairs[b] = (b_dl, b_c)

    sides = {b: (best(opts[b], count) if b in opts else None) for b in BACKENDS}
    # When a side's cheapest option rests on an assumed speed, also show its cheapest option with a measured one.
    measured_alt: dict[str, Option | None] = {}
    for b, s in sides.items():
        if s is not None and s.spr.tag != "measured":
            measured_alt[b] = best([x for x in opts[b] if x.spr.tag == "measured"], count)
    compared = use["runpod"] and use["modal"]
    live = [s for s in sides.values() if s is not None]
    rec = min(live, key=lambda o: (o.cost(count), o.rate_per_hr)) if live else None
    be = break_even(opts["runpod"], opts["modal"], count) if compared else None

    reasons: list[str] = []
    rp, md = sides["runpod"], sides["modal"]
    if rp and md:
        reasons.append(f"fixed cost per run: RunPod {_usd(rp.fixed_usd)} ({estimate._dur(rp.fixed_sec)} start/download/"
                       f"install + {estimate._dur(rp.tail[1].value)} idle until stopped) vs Modal {_usd(md.fixed_usd)} "
                       f"({estimate._dur(md.fixed_sec)} start/load + {md.tail[1].value:g} s scaledown)")
        reasons.append(f"per {workload.unit}: RunPod {rp.gpu} {rp.cloud} ${rp.usd_per_result:.5f} "
                       f"({rp.per_result_sec:.2f} s incl. copying off) vs {md.gpu} ${md.usd_per_result:.5f} "
                       f"({md.per_result_sec:.2f} s)")
        if be is not None:
            if be["flips"]:
                f0 = min(be["flips"], key=lambda f: abs(f["n"] - count))
                other = "RunPod" if f0["winner_from_here"] == "runpod" else "Modal"
                reasons.append(f"break-even at N={f0['n']}: {other} is cheaper from there on"
                               + (f" (flips: {', '.join(str(f['n']) for f in be['flips'])})" if len(be["flips"]) > 1 else ""))
            else:
                w = "RunPod" if be["winner_at_1"] == "runpod" else "Modal"
                reasons.append(f"break-even: none in 1-{MAX_N} - {w} is cheaper for every N in that range")
    elif rec is not None:
        only = "RunPod" if rec.backend == "runpod" else "Modal"
        other = "Modal" if rec.backend == "runpod" else "RunPod"
        if not use["runpod" if other == "RunPod" else "modal"]:
            reasons.append(f"only {only} is usable here: no cross-backend comparison was made ({other}: "
                           + "; ".join((usable.runpod_missing if other == "RunPod" else usable.modal_missing)
                                       or errors or ["not usable"]) + ")")
        else:
            reasons.append(f"no {other} option is left (see the dropped list): no cross-backend comparison")
        reasons.append(f"cheapest {only} option for {count} {workload.unit}(s): {rec.gpu} {rec.cloud}")
    if rec is not None and rec.spr.tag != "measured":
        src = rec.spr.source if len(rec.spr.source) <= 90 else rec.spr.source[:87] + "..."
        reasons.append(f"{rec.gpu}'s {rec.spr.value:.2f} s/{workload.unit} is assumed, not measured: {src}")
    if rec is not None and session_budget is not None and rec.cost(count) > session_budget + 1e-9:
        reasons.append(f"{_usd(rec.cost(count))} is over the session budget ${session_budget:.2f}: starting needs "
                       "--budget (the user decides)")
    reasons = reasons[:4]

    hint = None
    if workload.model_gb is not None and use["modal"] and not _cached_for("modal", model_cached):
        hint = ("if the model is already on a Modal Volume (an earlier run of the same script), `--model-cached modal` "
                "drops the Modal download and can change the result")
    if use["runpod"] and use["modal"] and rp and md and rp.cached != md.cached:
        notes.append("the model is cached on one side only (--model-cached): the comparison includes that difference")
    if use["modal"]:
        notes.append("Modal: the first run of a new script also builds its image (CPU, wall time; not measured, not "
                     "in these numbers); returning the results to this PC happens outside the GPU-billed container and "
                     "is not in the wall time; GPU only - Modal also bills CPU and memory per second; static prices (A).")
        if not script and md is not None and md.wall_sec(count) - MODAL_CONTAINER_START_SEC.value > MODAL_DEFAULT_TIMEOUT_SEC:
            notes.append(f"one Modal call of {estimate._dur(md.wall_sec(count))} is longer than Modal's default timeout "
                         f"({MODAL_DEFAULT_TIMEOUT_SEC} s): the script needs timeout= (pass --script to check it)")
    if use["runpod"]:
        notes.append("RunPod: live prices and stock; times as `moni-pod estimate`, plus pod start and the idle tail "
                     "(billed until the pod is stopped; a forgotten pod bills until its TTL). Disk not included."
                     + (" A network volume pins pods to one data center and its model load can be slower than local "
                        "disk." if _cached_for("runpod", model_cached) else ""))
    if any(o.lower_bound for o in live):
        notes.append("startup not measured on some side: those totals are lower bounds (>=).")

    monthly = None
    if runs_per_month is not None:
        monthly = _monthly(workload, pairs.get("runpod"), pairs.get("modal"), count, runs_per_month, model_cached,
                           modal_credit)
        if "modal" in monthly:
            notes.append("Modal credit: moni-pod cannot read how much of it is left this month (other Modal use counts "
                         "too); the figure is the setting modal_monthly_credit_usd.")
    return Advice(workload, count, runs_per_month, deadline_min, model_cached, usable, compared, sides, dropped, rec,
                  be, reasons, notes, monthly, hint, session_budget, errors, measured_alt)


# ---- text ------------------------------------------------------------------------------------
def _m(f: Figure) -> str:
    return "M" if f.tag == "measured" else "A"


def _side_lines(o: Option, n: int, unit: str) -> list[str]:
    lb = ">=" if o.lower_bound else ""
    head = (f"{'RunPod ' + o.gpu + ' ' + o.cloud if o.backend == 'runpod' else o.gpu}  ${o.rate_per_hr:.2f}/h")
    parts = [f"{k} {estimate._dur(v.value)} {_m(v)}" for k, v in o.parts]
    parts.append(f"{n} x {o.spr.value:.2f} s {_m(o.spr)}")
    if o.per_result_extra is not None:
        parts.append(f"copying off {estimate._dur(n * o.per_result_extra.value)} {_m(o.per_result_extra)}")
    if o.cached:
        parts.append("model cached (" + ("network volume" if o.backend == "runpod" else "Modal Volume") + ", no download)")
    wt = "M" if o.wall_tag() == "measured" else "A"
    ct = "M" if o.cost_tag() == "measured" else "A"
    return [head,
            "       " + " + ".join(parts),
            f"       = wall {lb}{estimate._dur(o.wall_sec(n))} {wt}; billed + {o.tail[0]} "
            f"{estimate._dur(o.tail[1].value)} {_m(o.tail[1])} -> {lb}{_usd(o.cost(n))} {ct} "
            f"({lb}${o.cost(n) / n:.5f}/{unit})"]


def render(a: Advice) -> str:
    w = a.workload
    u = a.usable
    lines = [f"Advise: {w.id} x{a.count} - {w.title}"
             + (f", {a.runs_per_month:g} runs/month" if a.runs_per_month is not None else "")
             + (f", deadline {a.deadline_min:g} min" if a.deadline_min is not None else ""),
             "Usable: RunPod " + ("yes (API key found; not shown)" if u.runpod else "no") + ", Modal "
             + ("yes (CLI found, configured; token file not read)" if u.modal else "no"),
             f"Model cache: {a.model_cached} (--model-cached none|runpod|modal|both)", ""]
    for b in BACKENDS:
        o = a.sides.get(b)
        if o is not None:
            lines += _side_lines(o, a.count, w.unit)
            alt = a.measured_alt.get(b)
            if alt is not None and alt is not o:
                lines.append(f"       cheapest with a measured s/{w.unit}: "
                             + (f"{alt.gpu} {alt.cloud}" if b == "runpod" else alt.gpu)
                             + f" {alt.spr.value:.2f} s M -> {'>=' if alt.lower_bound else ''}{_usd(alt.cost(a.count))} "
                             f"{'M' if alt.cost_tag() == 'measured' else 'A'}, wall {estimate._dur(alt.wall_sec(a.count))}")
            elif b in a.measured_alt:
                lines.append(f"       no {b} GPU has a measured s/{w.unit} for this workload")
        for d in a.dropped.get(b, []):
            lines.append(f"       {d}")
    if not any(a.sides.values()):
        if not (u.runpod or u.modal):
            lines.append("Neither RunPod nor Modal is usable on this machine, so nothing was compared:")
            lines += [f"  - RunPod: {m}" for m in u.runpod_missing]
            lines += [f"  - Modal: {m}" for m in u.modal_missing]
        else:
            lines.append("No option is left to recommend (see above).")
    lines += [f"Error: {e}" for e in a.errors]
    lines.append("")
    if a.recommended is not None:
        r = a.recommended
        lb = ">=" if r.lower_bound else ""
        lines.append(f"Recommended: {'RunPod ' + r.gpu + ' ' + r.cloud if r.backend == 'runpod' else r.gpu}"
                     + f" - {lb}{_usd(r.cost(a.count))} {'M' if r.cost_tag() == 'measured' else 'A'}, wall "
                     f"{lb}{estimate._dur(r.wall_sec(a.count))}"
                     + ("" if a.compared else " (no cross-backend comparison)"))
    if a.break_even is not None:
        be = a.break_even
        if be["flips"]:
            lines.append("Break-even: " + ", ".join(
                f"N={f['n']} -> {'RunPod' if f['winner_from_here'] == 'runpod' else 'Modal'} cheaper"
                for f in be["flips"]) + f" (searched N=1-{be['range'][1]}; --deadline-min not applied)")
        elif be["winner_at_1"]:
            lines.append(f"Break-even: none in range N=1-{be['range'][1]} "
                         f"({'RunPod' if be['winner_at_1'] == 'runpod' else 'Modal'} cheaper throughout)")
    if a.reasons:
        lines.append("Why:")
        lines += [f"  - {x}" for x in a.reasons]
    if a.monthly:
        m = a.monthly
        lines += ["", f"Monthly ({m['runs_per_month']:g} runs x {m['count_per_run']} {w.unit}(s)):"]
        if "runpod" in m:
            rp = m["runpod"]
            line = f"  RunPod {rp['gpu']} {rp['cloud']}: re-download each run {_usd(rp['redownload_usd'])}"
            if "with_network_volume_usd" in rp:
                line += (f"; network volume {_usd(rp['with_network_volume_usd'])} (incl. "
                         f"${rp['network_volume_usd_per_month']:.2f}/month storage, A)")
            lines.append(line + f" -> {rp['cheaper']}: {_usd(rp['total_usd'])}")
        if "modal" in m:
            md = m["modal"]
            lines.append(f"  {md['gpu']}: {_usd(md['total_usd'])} ({md['how']}; Volume storage "
                         f"${md['volume_usd_per_month']:.2f}, free up to {A.MODAL_VOLUME_FREE_GIB // 1024} TiB)")
            if md.get("credit_usd_per_month") is not None:
                lines.append(f"  Modal credit setting ${md['credit_usd_per_month']:g}/month: beyond it "
                             f"{_usd(md['beyond_credit_usd'])} if nothing else used it (moni-pod cannot read what is "
                             "left)")
        if "cheaper" in m:
            lines.append(f"  cheaper per month: {'RunPod' if m['cheaper'] == 'runpod' else 'Modal'}")
    if a.hint:
        lines += ["", f"Hint: {a.hint}"]
    for n in a.notes:
        lines.append(f"Note: {n}")
    lines += ["", "M = measured (timings.json), A = assumed (sources in --json). Read-only: nothing was started. "
                  "Propose this to the user; starting needs their approval via /moni-pod:gpu-start (RunPod) or "
                  "/moni-pod:modal-run (Modal)."]
    return "\n".join(lines)
