"""`moni-pod estimate`: pick a GPU by cost per result and wait time, not by hourly price (issue 7, ADR-0011).

Read-only. Prices and stock are live (catalog.gpu_offers, same path as `moni-pod list`); every other number is a
Figure tagged measured (M, timings.json) or assumed (A, with its source) from assumptions.py.

Per in-stock GPU (and cloud):
    s/result        warm seconds per result (pod up, model loaded)
    $/result        rate x s/result (warm)
    $/result N      total $ / N (cold start spread over the N results)
    first result    download + startup + 1 result (cold start, fresh pod)
    total for N     download + startup + N x s/result + retrieval, and that time x rate
    retrieval       N x MB/result / MB/s: copying the results off the pod while it is still billed (ADR-0013);
                    RunPod rows only (Modal returns results outside the GPU-billed container)
`--max-wait` is the seconds the user waits per result once the pod is warm; the cold start is shown on its own.
The recommendation is the lowest total cost among GPUs that fit in VRAM, meet --max-wait and the budget (--budget,
else moni-pod's session budget - one budget for RunPod and Modal rows alike); the "cheapest per hour" note compares
on that same basis. A bf16 workload also excludes GPUs without bf16 (`no bf16 (Volta)`, issue 19); a GPU whose bf16
support is unknown stays, with a remark. When only the budget leaves nothing, the cheapest option and the --budget it needs are shown.
`--backend modal|all` adds rows from the static Modal table (ADR-0012 stage 0): billed per second for cold start +
N results + one scaledown_window.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import assumptions as A
from . import catalog
from . import timings as timings_mod
from .assumptions import Figure, measured

SERVERLESS_POINTER = ("per-second serverless billing removes idle cost entirely; see "
                      "https://github.com/reddol18/moni_pod/issues/4")
RETRIEVE_SHARE_NOTE = 0.25  # note when copying results off is at least this share of the total time (ADR-0013)


class EstimateError(RuntimeError):
    pass


def _sum(*figs: Figure | None) -> Figure | None:
    """Sum of figures; measured only if every part is measured. None if any part is unknown."""
    if any(f is None for f in figs):
        return None
    tag = "measured" if all(f.tag == "measured" for f in figs) else "assumed"
    return Figure(sum(f.value for f in figs), tag, " + ".join(f.source for f in figs))


def _within(total_usd: float | None, budget: float | None, session_budget: float | None) -> bool | None:
    """--budget if given, else moni-pod's session budget: the same limit for RunPod and Modal rows (one budget per
    session, user decision 2026-12-09). None = no limit or no total."""
    limit = budget if budget is not None else session_budget
    return None if (limit is None or total_usd is None) else total_usd <= limit


def _budget_reason(total_usd: float, budget: float | None, session_budget: float | None) -> str:
    if budget is not None:
        return f"${total_usd:.2f} > budget ${budget:.2f}"
    return f"over session budget ${session_budget:.2f} (${total_usd:.2f})"


@dataclass
class Row:
    gpu: str
    cloud: str
    vram_gb: int
    rate_per_hr: float  # live, per pod (x count)
    stock: str | None
    fits: bool
    sec_per_result: Figure | None
    usd_per_result: float | None
    first_result_sec: Figure | None  # cold: download + startup + 1 result; None if any part unknown
    first_result_min_sec: float | None  # lower bound when startup is unknown (download + 1 result)
    total_sec: Figure | None
    total_usd: float | None
    meets_wait: bool | None  # None = no --max-wait or no data
    within_budget: bool | None
    reasons: list[str] = field(default_factory=list)  # why it is not eligible
    usd_per_result_n: float | None = None  # total_usd / N: cold start spread over the N results
    backend: str = "runpod"  # "runpod" | "modal"
    remarks: list[str] = field(default_factory=list)  # shown, but do not exclude the row
    bf16: str | None = None  # bf16 workloads only: "yes" | "no" | "unknown" (issue 19); None = not needed

    @property
    def eligible(self) -> bool:
        return not self.reasons

    @property
    def precision_ok(self) -> bool:
        return self.bf16 != "no"

    def to_dict(self) -> dict:
        def f(x: Figure | None):
            return None if x is None else {"value": round(x.value, 3), "tag": x.tag, "source": x.source}
        return {"gpu": self.gpu, "cloud": self.cloud, "vram_gb": self.vram_gb, "rate_per_hr": self.rate_per_hr,
                "stock": self.stock, "fits": self.fits, "sec_per_result": f(self.sec_per_result),
                "usd_per_result": None if self.usd_per_result is None else round(self.usd_per_result, 5),
                "first_result_sec": f(self.first_result_sec), "first_result_min_sec": self.first_result_min_sec,
                "total_sec": f(self.total_sec),
                "total_usd": None if self.total_usd is None else round(self.total_usd, 4),
                "usd_per_result_incl_cold": None if self.usd_per_result_n is None else round(self.usd_per_result_n, 5),
                "meets_wait": self.meets_wait, "within_budget": self.within_budget, "eligible": self.eligible,
                "reasons": self.reasons, "backend": self.backend, "remarks": self.remarks, "bf16_support": self.bf16}


@dataclass
class Estimate:
    workload: A.Workload
    count: int
    mode: str
    max_wait: float | None
    budget: float | None
    stock_checked: bool
    datacenter: str | None
    download_sec: Figure | None
    startup_sec: Figure | None
    rows: list[Row]
    recommended: Row | None
    notes: list[str]
    interactive: dict | None = None
    storage: dict | None = None
    backend: str = "runpod"  # runpod | modal | all
    session_budget: float | None = None  # applied to every row when --budget is not given (ADR-0011 note)
    cheapest_over_budget: Row | None = None  # set when the budget alone leaves nothing to recommend
    budget_needed: float | None = None  # --budget that would make cheapest_over_budget fit (USD, rounded up)
    retrieve_sec: Figure | None = None  # copying N results off the pod (ADR-0013); None = output size unknown
    output_mb: Figure | None = None  # MB per result
    retrieve_mb_per_sec: Figure | None = None

    def to_dict(self) -> dict:
        w = self.workload
        return {
            "workload": {"id": w.id, "title": w.title, "unit": w.unit, "model": w.model,
                         "dtype": w.dtype, "dtype_source": w.dtype_source,
                         "model_include": list(w.model_include) if w.model_include else None,
                         "min_vram_gb": {"value": w.min_vram_gb.value, "tag": w.min_vram_gb.tag,
                                         "source": w.min_vram_gb.source},
                         "model_gb": None if w.model_gb is None else {"value": w.model_gb.value, "tag": w.model_gb.tag,
                                                                       "source": w.model_gb.source}},
            "count": self.count, "mode": self.mode, "max_wait_sec": self.max_wait, "budget_usd": self.budget,
            "stock_checked": self.stock_checked, "datacenter": self.datacenter,
            "download_sec": None if self.download_sec is None else round(self.download_sec.value, 1),
            "startup_sec": None if self.startup_sec is None else round(self.startup_sec.value, 1),
            "rows": [r.to_dict() for r in self.rows],
            "recommended": None if self.recommended is None else {"gpu": self.recommended.gpu,
                                                                  "cloud": self.recommended.cloud},
            "notes": self.notes, "interactive": self.interactive, "storage": self.storage,
            "backend": self.backend, "session_budget_usd": self.session_budget,
            "cheapest_over_budget": None if self.cheapest_over_budget is None else {
                "gpu": self.cheapest_over_budget.gpu, "cloud": self.cheapest_over_budget.cloud,
                "backend": self.cheapest_over_budget.backend,
                "total_usd": round(self.cheapest_over_budget.total_usd, 4)},
            "budget_needed_usd": self.budget_needed,
            "retrieve_sec": None if self.retrieve_sec is None else {
                "value": round(self.retrieve_sec.value, 1), "tag": self.retrieve_sec.tag,
                "source": self.retrieve_sec.source},
            "output_mb_per_result": None if self.output_mb is None else {
                "value": self.output_mb.value, "tag": self.output_mb.tag, "source": self.output_mb.source},
            "retrieve_mb_per_sec": None if self.retrieve_mb_per_sec is None else {
                "value": round(self.retrieve_mb_per_sec.value, 3), "tag": self.retrieve_mb_per_sec.tag,
                "source": self.retrieve_mb_per_sec.source},
        }


def _precision(workload: A.Workload, gpu: str) -> tuple[str | None, str | None, str | None]:
    """(bf16 status, exclusion reason, remark) for a bf16 workload on this GPU (issue 19); all None otherwise.
    A GPU without bf16 is excluded; one whose support is unknown is kept with a remark."""
    if not workload.needs_bf16:
        return None, None, None
    s = A.bf16_support(gpu)
    if s.status == "no":
        return "no", f"no bf16 ({s.arch})", None
    if s.status == "unknown":
        return "unknown", None, "bf16 support unknown"
    return "yes", None, None


def datacenter_stock(client, datacenter: str) -> dict[str, str]:
    """{GPU id: NONE/LOW/MEDIUM/HIGH} in one data center (for a network volume, which pins pods to it)."""
    for dc in client.list_datacenters():
        if dc.get("id") == datacenter:
            return {g.get("id"): g.get("availability") for g in dc.get("gpuAvailability") or [] if g.get("id")}
    raise EstimateError(f"unknown data center {datacenter!r}")


def interactive_tradeoff(rate_per_hr: float, cold_sec: Figure | None, cold_min_sec: float) -> dict:
    """Keep the pod warm vs stop it and pay the cold start again. Both are billed at the same rate, so keeping it
    warm is cheaper for idle gaps shorter than the cold start itself: break-even idle gap = cold-start seconds."""
    sec = cold_sec.value if cold_sec else cold_min_sec
    return {
        "idle_usd_per_hr": round(rate_per_hr, 4),
        "cold_start_sec": round(sec, 1),
        "cold_start_is_lower_bound": cold_sec is None,
        "cold_start_tag": cold_sec.tag if cold_sec else "assumed",
        "cold_start_usd": round(rate_per_hr * sec / 3600, 4),
        "break_even_idle_sec": round(sec, 1),
        "suggested_idle_stop_min": max(1, int(-(-sec // 60))),  # ceil to whole minutes
    }


def storage_tradeoff(rate_per_hr: float, model_gb: Figure, download_sec: Figure, sessions_per_month: float | None
                     ) -> dict:
    """Issue 7 comment: re-download every session vs keep the model on a network volume.
    Per-session cost counts the download only (model load happens with a volume too)."""
    per_session = rate_per_hr * download_sec.value / 3600
    vol_rate = A.network_volume_rate(model_gb.value)
    vol_month = model_gb.value * vol_rate.value
    out = {
        "model_gb": round(model_gb.value, 2),
        "download_sec": round(download_sec.value, 1), "download_tag": download_sec.tag,
        "redownload_usd_per_session": round(per_session, 4),
        "volume_usd_per_month": round(vol_month, 2), "volume_rate_source": vol_rate.source,
        "break_even_sessions_per_month": round(vol_month / per_session, 1) if per_session else None,
        "sessions_per_month": sessions_per_month,
    }
    if sessions_per_month is not None:
        redl = sessions_per_month * per_session
        out["redownload_usd_per_month"] = round(redl, 2)
        out["cheaper"] = "re-download" if redl <= vol_month else "network volume"
    return out


def build(workload: A.Workload, offers: list[catalog.GpuOffer], stock_checked: bool, *, count: int,
          items: list[timings_mod.Timing], max_wait: float | None = None, budget: float | None = None,
          cloud: str | None = None, mode: str = "batch", sessions_per_month: float | None = None,
          dc_stock: dict[str, str] | None = None, datacenter: str | None = None,
          backend: str = "runpod", session_budget: float | None = None,
          modal_scaledown: Figure | None = None, modal_timeout_sec: float | None = None) -> Estimate:
    """backend: runpod (live offers), modal (static Modal table only; offers ignored) or all (both).
    session_budget: moni-pod's per-session budget; rows over it (RunPod and Modal alike) are excluded when --budget
    is not given (ADR-0012 decision 4, user decision 2026-12-09: one session budget for both backends).
    modal_scaledown: the scaledown_window of the Modal script this estimate is for (`--script`, issue 22); default
    Modal's 60 s (A). modal_timeout_sec: its timeout, shown as the hard cap per call."""
    if count < 1:
        raise EstimateError("count must be >= 1")
    if backend not in ("runpod", "modal", "all"):
        raise EstimateError(f"unknown backend {backend!r}")
    if backend == "modal":
        offers = []
    notes: list[str] = []
    sd_fig = modal_scaledown or A.MODAL_SCALEDOWN_SEC
    clouds = [cloud] if cloud else ["SECURE", "COMMUNITY"]
    if dc_stock is not None:
        clouds = ["SECURE"]
        notes.append(f"stock is for data center {datacenter} only (a network volume pins pods there); "
                     "SECURE prices, COMMUNITY has no data-center choice here.")

    # Cold start per backend (issue 13): RunPod rows ignore timings measured on Modal ("Modal ..." GPU names); Modal
    # rows prefer them. Without any Modal timing both are the same.
    all_items = items
    items = timings_mod.for_backend(all_items, "runpod")
    md_items = timings_mod.for_backend(all_items, "modal")
    dl, st = _cold_start(workload, items)
    dl_m, st_m = _cold_start(workload, md_items, same_model_on_modal=True)
    shown_st = st_m if backend == "modal" else st
    if shown_st is None or (backend == "all" and st_m is None):
        notes.append("startup (deps + model load) not known yet: cold-start times are lower bounds (>=); "
                     "record one with `moni-pod timing add --phase startup` (issue 10).")
    if backend == "all" and any(timings_mod.is_modal(t.gpu) and t.phase in timings_mod.COLD_START_PHASES
                                for t in all_items):
        notes.append(f"MODAL rows use the cold start measured on Modal: download {_t(dl_m, '{:.0f}')} s + startup "
                     + (_t(st_m, '{:.0f}') + " s" if st_m else "unknown")
                     + " (timings with a 'Modal ...' GPU); the Cold start line above is RunPod's.")

    # Retrieval (ADR-0013): the pod is billed while the results are copied off it.
    out_mb = A.output_mb(workload, items)
    rspeed = A.retrieve_speed(items)
    ret = None
    if out_mb is not None:
        ret = Figure(count * out_mb.value / rspeed.value,
                     "measured" if out_mb.tag == rspeed.tag == "measured" else "assumed",
                     f"{count} x {out_mb.value:g} MB / {rspeed.value:g} MB/s ({out_mb.source}; {rspeed.source})")
    else:
        notes.append(f"output size per {workload.unit} not known: copying the results off the pod is not counted; "
                     "record one with `moni-pod timing add --phase retrieve --mb <MB> --results <n>`.")
    rv = ret.value if ret else 0.0
    ret_measured = ret is None or ret.tag == "measured"

    rows: list[Row] = []
    for o in offers:
        for c in clouds:
            price = o.price.get(c)
            if not price:
                continue
            if dc_stock is not None:
                level, checked = dc_stock.get(o.id), True
            elif stock_checked:
                level, checked = o.stock.get(c), True
            else:
                level, checked = None, False
            if checked and catalog.LEVELS.get(level or "", 0) == 0:
                continue  # not in stock (here)
            rate = price  # one GPU per pod
            fits = o.memory_gb >= workload.min_vram_gb.value
            spr = A.sec_per_result(workload, o.id, items)
            usd_pr = rate * spr.value / 3600 if spr else None
            first = _sum(dl, st, spr)
            first_min = (dl.value + spr.value) if spr else None
            total = None
            if spr and st:
                total = Figure(dl.value + st.value + count * spr.value + rv,
                               "measured" if dl.tag == st.tag == spr.tag == "measured" and ret_measured
                               else "assumed", "sum")
            elif spr:
                total = Figure(dl.value + count * spr.value + rv, "assumed", "sum without startup (unknown)")
            total_usd = rate * total.value / 3600 if total else None
            meets = None if (max_wait is None or spr is None) else spr.value <= max_wait
            within = _within(total_usd, budget, session_budget)
            bf16, why_prec, remark = _precision(workload, o.id)
            reasons = []
            if not fits:
                reasons.append(f"VRAM {o.memory_gb} GB < {workload.min_vram_gb.value:g} GB")
            if why_prec:
                reasons.append(why_prec)
            if spr is None:
                reasons.append("no data")
            if meets is False:
                reasons.append(f"{spr.value:.0f} s/result > max wait {max_wait:g} s")
            if within is False:
                reasons.append(_budget_reason(total_usd, budget, session_budget))
            rows.append(Row(o.id, c, o.memory_gb, rate, level, fits, spr, usd_pr, first, first_min, total,
                            total_usd, meets, within, reasons,
                            usd_per_result_n=None if total_usd is None else total_usd / count,
                            remarks=[remark] if remark else [], bf16=bf16))

    if backend in ("modal", "all"):
        rows += _modal_rows(workload, md_items, count=count, dl=dl_m, st=st_m, max_wait=max_wait, budget=budget,
                            session_budget=session_budget, rp_items=items, tail=sd_fig.value)
        notes.append(f"MODAL rows: static prices ({A.MODAL_PRICING_URL}, checked {A.MODAL_CHECKED}, A), GPU only "
                     "(Modal also bills CPU and memory per second), billed per second for cold start + N results + "
                     + (f"scaledown_window {sd_fig.value:g} s (A)" if modal_scaledown is None else
                        f"scaledown_window {sd_fig.value:g} s ({modal_scaledown.source})")
                     + "; copying results off is not counted "
                     "(returned outside the GPU-billed container); a model cache on a Modal Volume is free up to "
                     f"{A.MODAL_VOLUME_FREE_GIB // 1024} TiB/month (then ${A.MODAL_VOLUME_USD_PER_GIB_MONTH.value:g}"
                     "/GiB-month); no stock data; "
                     "run one with /moni-pod:modal-run (approval token, session budget, ledger; ADR-0012 revision).")
        notes.append(A.MODAL_CREDIT_NOTE)

    rows.sort(key=lambda r: (not (r.fits and r.precision_ok), r.total_usd is None, r.total_usd or 0.0, r.rate_per_hr))
    eligible = [r for r in rows if r.eligible]
    rec = min(eligible, key=lambda r: (r.total_usd, r.rate_per_hr)) if eligible else None
    if modal_timeout_sec is not None and backend in ("modal", "all"):
        m_rows = [r for r in rows if r.backend == "modal" and r.fits]
        ex = rec if rec is not None and rec.backend == "modal" else (m_rows[0] if m_rows else None)
        notes.append(f"the script's timeout={modal_timeout_sec:g} s is the hard cap per Modal function call: GPU $/s x "
                     f"{modal_timeout_sec:g} s"
                     + (f" (on {ex.gpu}: ${ex.rate_per_hr * modal_timeout_sec / 3600:.3f})" if ex else "")
                     + "; a script that makes several calls can bill that per call.")

    # Same basis as the recommendation: total cost for N, cold start included (= total / N per result).
    # GPUs that cannot run the workload's precision (issue 19) are left out like VRAM shortfalls.
    known = [r for r in rows if r.fits and r.precision_ok and r.total_usd is not None]
    if any(not r.precision_ok for r in rows):
        notes.append(f"{workload.id} runs in {workload.dtype}: GPUs without bf16 (Volta, Turing, Pascal) are "
                     "excluded; GPUs marked 'bf16 support unknown' are not.")
    lb = ">=" if shown_st is None else ""
    if known:
        cheap_hr = min(known, key=lambda r: (r.rate_per_hr, r.total_usd))
        cheap_tot = min(known, key=lambda r: (r.total_usd, r.rate_per_hr))
        what = f"for {count} {workload.unit}(s) incl. cold start"
        if cheap_tot.total_usd < cheap_hr.total_usd - 1e-9:
            notes.append(f"the cheapest per hour, {cheap_hr.gpu} {cheap_hr.cloud} (${cheap_hr.rate_per_hr:.2f}/h), is "
                         f"NOT the cheapest {what}: {cheap_tot.gpu} {cheap_tot.cloud} costs {lb}${cheap_tot.total_usd:.2f}"
                         f" ({lb}${cheap_tot.usd_per_result_n:.4f}/{workload.unit}) vs {lb}${cheap_hr.total_usd:.2f} "
                         f"({lb}${cheap_hr.usd_per_result_n:.4f}/{workload.unit}).")
        else:
            notes.append(f"the cheapest per hour, {cheap_hr.gpu} {cheap_hr.cloud}, is also the cheapest {what}.")
    over_budget, needed = None, None
    if rec is None:
        # Rows held back by the budget alone (fit, have a figure, meet --max-wait).
        only_budget = [r for r in rows if r.reasons and r.within_budget is False and r.fits and r.precision_ok
                       and r.sec_per_result is not None and r.meets_wait is not False]
        if not rows:
            notes.append("no GPU in stock" + (f" in {datacenter}" if datacenter else "") + ".")
        elif not known:
            notes.append(f"no seconds-per-{workload.unit} figure for any in-stock GPU that fits"
                         + (" and has bf16" if workload.needs_bf16 else "") + ": "
                         "measure one (issue 9/10) and record it with `moni-pod timing add` or `timing import`.")
        elif only_budget:
            over_budget = min(only_budget, key=lambda r: (r.total_usd, r.rate_per_hr))
            needed = math.ceil(over_budget.total_usd * 100 - 1e-9) / 100
            limit = (f"--budget ${budget:.2f}" if budget is not None
                     else f"the session budget ${session_budget:.2f}")
            notes.append(f"nothing fits {limit} (RunPod and Modal share it): the cheapest option is "
                         f"{over_budget.gpu} {over_budget.cloud} at {lb}${over_budget.total_usd:.2f} for {count} "
                         f"{workload.unit}(s); it needs --budget {lb}{needed:.2f}"
                         + (" (a lower bound: startup unknown)" if lb else "") + ".")
        else:
            notes.append("no GPU meets every limit; relax --max-wait or --budget.")

    pick = rec or (min(known, key=lambda r: r.total_usd or 0.0) if known else None)
    if ret is not None and pick is not None and pick.backend == "runpod" and pick.total_sec is not None \
            and pick.total_sec.value > 0:
        share = rv / pick.total_sec.value
        if share >= RETRIEVE_SHARE_NOTE:
            speed_what = ("measured" if rspeed.tag == "measured" else "assumed, dogfood #10 scp")
            notes.append(f"copying {count} {workload.unit}(s) off the pod ({_dur(rv)}, {out_mb.value:g} MB each at "
                         f"{rspeed.value:.2g} MB/s {speed_what}) is {share:.0%} of the total time on {pick.gpu} "
                         f"{pick.cloud}: pack the outputs into one archive before copying and copy compressed "
                         "preview/listening versions (docs/dogfood-guide.md).")
    inter = None
    if mode == "interactive" and pick is not None:
        p_dl, p_st = (dl_m, st_m) if pick.backend == "modal" else (dl, st)
        inter = {"gpu": pick.gpu, "cloud": pick.cloud, "backend": pick.backend,
                 **interactive_tradeoff(pick.rate_per_hr, _sum(p_dl, p_st), p_dl.value)}
        if pick.backend == "modal":
            inter["scaledown_sec"] = sd_fig.value
            inter["scaledown_usd"] = round(pick.rate_per_hr * sd_fig.value / 3600, 4)
    storage = None
    rp_known = [r for r in known if r.backend == "runpod"]
    rp_pick = rec if rec is not None and rec.backend == "runpod" else (
        min(rp_known, key=lambda r: r.total_usd) if rp_known else None)
    if workload.model_gb is not None and rp_pick is not None:  # network volume = RunPod only
        storage = {"gpu": rp_pick.gpu, "cloud": rp_pick.cloud,
                   **storage_tradeoff(rp_pick.rate_per_hr, workload.model_gb, dl, sessions_per_month)}
    if backend == "modal":
        dl, st = dl_m, st_m
    return Estimate(workload, count, mode, max_wait, budget, stock_checked, datacenter, dl, st, rows, rec, notes,
                    inter, storage, backend=backend, session_budget=session_budget,
                    cheapest_over_budget=over_budget, budget_needed=needed, retrieve_sec=ret, output_mb=out_mb,
                    retrieve_mb_per_sec=rspeed)


SAME_SIZE_TOLERANCE = 0.02  # a download of the same model within 2 % of model_gb counts as a measurement of it


def _cold_start(workload: A.Workload, items: list[timings_mod.Timing], same_model_on_modal: bool = False
                ) -> tuple[Figure, Figure | None]:
    """(download seconds, startup seconds or None) for one workload from these timings or the assumptions.
    same_model_on_modal (Modal rows, issue 21 B): downloads of this workload's own model measured on Modal win over the
    throughput pooled over every model (#13: klein 15.98 GB in 26.8 s on Modal, while the pooled median gave ~62 s);
    when their size matches model_gb the time itself is a measurement (M)."""
    speed = A.download_speed(items)
    if same_model_on_modal and workload.model and workload.model_gb is not None:
        own = [t for t in items if t.phase == "download" and t.model == workload.model and t.gb
               and timings_mod.is_modal(t.gpu)]
        m = timings_mod.download_gb_per_sec(own)
        if m:
            src = f"median of {m[1]} Modal download(s) of {workload.model} in timings.json"
            if all(abs(t.gb - workload.model_gb.value) <= SAME_SIZE_TOLERANCE * workload.model_gb.value for t in own):
                return measured(workload.model_gb.value / m[0], src), A.startup(workload, items)
            speed = measured(m[0], src)
    if workload.model_gb is not None:
        dl = Figure(workload.model_gb.value / speed.value,
                    "measured" if workload.model_gb.tag == speed.tag == "measured" else "assumed",
                    f"{workload.model_gb.value:g} GB / {speed.value:g} GB/s ({speed.source})")
    else:
        dl = Figure(0.0, "measured", "no model download")
    return dl, A.startup(workload, items)


def modal_sec_per_result(workload: A.Workload, g: A.ModalGpu, items: list[timings_mod.Timing],
                         rp_items: list[timings_mod.Timing] | None = None) -> Figure | None:
    """Seconds per result on a Modal GPU: measured on that Modal GPU (timings with gpu "Modal <name>", issue 13) >
    the RunPod-side figure for the GPU it stands for (`speed_ref`: measured, published or TFLOPS-scaled) > None."""
    m = timings_mod.sec_per_result(items, workload.id, timings_mod.MODAL_GPU_PREFIX + g.name)
    if m:
        return measured(m[0], f"median of {m[1]} run(s) on Modal {g.name} in timings.json")
    if not g.speed_ref:
        return None
    return A.sec_per_result(workload, g.speed_ref, items if rp_items is None else rp_items)


def _modal_rows(workload: A.Workload, items: list[timings_mod.Timing], *, count: int, dl: Figure,
                st: Figure | None, max_wait: float | None, budget: float | None,
                session_budget: float | None, rp_items: list[timings_mod.Timing] | None = None,
                tail: float | None = None) -> list[Row]:
    """One row per Modal GPU (static table). Billed per second for the time used: cold start (download + startup;
    container boot ~1 s is left out) + N results + one scaledown_window tail; no idle cost after that."""
    tail = A.MODAL_SCALEDOWN_SEC.value if tail is None else tail
    out: list[Row] = []
    for g in A.MODAL_GPUS:
        rate = g.usd_per_hr
        vram = int(g.vram_gb.value) if g.vram_gb else 0
        fits = g.vram_gb is not None and g.vram_gb.value >= workload.min_vram_gb.value
        spr = modal_sec_per_result(workload, g, items, rp_items)
        usd_pr = rate * spr.value / 3600 if spr else None
        first = _sum(dl, st, spr)
        first_min = (dl.value + spr.value) if spr else None
        total = None
        if spr and st:
            total = Figure(dl.value + st.value + count * spr.value,
                           "measured" if dl.tag == st.tag == spr.tag == "measured" else "assumed", "sum")
        elif spr:
            total = Figure(dl.value + count * spr.value, "assumed", "sum without startup (unknown)")
        total_usd = rate * (total.value + tail) / 3600 if total else None
        meets = None if (max_wait is None or spr is None) else spr.value <= max_wait
        within = _within(total_usd, budget, session_budget)
        bf16, why_prec, remark = _precision(workload, g.name)
        reasons = []
        if g.vram_gb is None:
            reasons.append("VRAM not stated in our sources")
        elif not fits:
            reasons.append(f"VRAM {vram} GB < {workload.min_vram_gb.value:g} GB")
        if why_prec:
            reasons.append(why_prec)
        if spr is None:
            reasons.append("no data")
        if meets is False:
            reasons.append(f"{spr.value:.0f} s/result > max wait {max_wait:g} s")
        if within is False:
            reasons.append(_budget_reason(total_usd, budget, session_budget))
        out.append(Row(f"Modal {g.name}", "MODAL", vram, rate, None, fits, spr, usd_pr, first, first_min, total,
                       total_usd, meets, within, reasons,
                       usd_per_result_n=None if total_usd is None else total_usd / count, backend="modal",
                       remarks=["run with /moni-pod:modal-run"] + ([remark] if remark else []),
                       bf16=bf16))
    return out


# ---- text ------------------------------------------------------------------------------------------
def _t(f: Figure | None, fmt: str = "{:.1f}") -> str:
    return "no data" if f is None else fmt.format(f.value) + f.label()


def _dur(sec: float | None) -> str:
    if sec is None:
        return "-"
    if sec < 120:
        return f"{sec:.0f}s"
    if sec < 7200:
        return f"{sec / 60:.1f}m"
    return f"{sec / 3600:.1f}h"


def render(e: Estimate) -> str:
    w = e.workload
    head = [f"Workload: {w.id} - {w.title} (1 result = 1 {w.unit})",
            f"Need:     >= {w.min_vram_gb.value:g} GB VRAM {w.min_vram_gb.label()}, {w.dtype}"
            + (" (GPU with bf16)" if w.needs_bf16 else "")
            + (f", model {w.model} {w.model_gb.value:g} GB {w.model_gb.label()}" if w.model and w.model_gb else ""),
            f"Count:    {e.count}   mode: {e.mode}"
            + (f"   max wait/result: {e.max_wait:g} s (warm)" if e.max_wait is not None else "")
            + (f"   budget: ${e.budget:.2f}" if e.budget is not None else
               (f"   session budget: ${e.session_budget:.2f} (RunPod and Modal; --budget overrides)"
                if e.session_budget is not None else "")),
            f"Cold start: download {_t(e.download_sec, '{:.0f}')} s + startup "
            + (_t(e.startup_sec, '{:.0f}') + " s" if e.startup_sec else "unknown"),
            (f"Retrieve:   {e.count} x {e.output_mb.value:g} MB {e.output_mb.label()} at "
             f"{e.retrieve_mb_per_sec.value:.2g} MB/s {e.retrieve_mb_per_sec.label()} = "
             f"{_t(e.retrieve_sec, '{:.0f}')} s, billed while copying off (in total and $/res N"
             + (", RunPod rows" if e.backend == "all" else "") + ")"
             if e.retrieve_sec is not None and e.backend != "modal" else
             "Retrieve:   not counted (output size unknown)" if e.backend != "modal" else
             "Retrieve:   not counted for Modal rows"),
            ""]
    cols = f"{'GPU':30s} {'cloud':9s} {'VRAM':>4s} {'$/h':>6s} {'stock':6s} {'s/res':>10s} {'$/res w':>8s} " \
           f"{'$/res N':>9s} {'1st res':>8s} {'total':>7s} {'total $':>8s}  note"
    banner = "" if (e.stock_checked or e.datacenter or e.backend == "modal") else "(STOCK NOT CHECKED - prices only)\n"
    lines = head + [banner + cols]
    lb_all = ">=" if e.startup_sec is None else ""
    for r in e.rows:
        mark = ">" if r is e.recommended else " "
        first = _dur(r.first_result_sec.value) + r.first_result_sec.label() if r.first_result_sec else (
            (">=" + _dur(r.first_result_min_sec)) if r.first_result_min_sec is not None else "-")
        total = (_dur(r.total_sec.value) + r.total_sec.label()) if r.total_sec else "-"
        tusd = f"{r.total_usd:.2f}" if r.total_usd is not None else "-"
        per_n = f"{r.usd_per_result_n:.4f}" if r.usd_per_result_n is not None else "-"
        if r.total_sec and e.startup_sec is None:
            total, tusd, per_n = ">=" + total, ">=" + tusd, ">=" + per_n
        usd_pr = f"{r.usd_per_result:.4f}" if r.usd_per_result is not None else "-"
        stock = "n/a" if r.backend == "modal" else (r.stock or "?")
        vram = f"{r.vram_gb:>3d}G" if r.vram_gb else "   ?"
        extra = [m for m in r.remarks if not m.startswith("run with /moni-pod:modal-run")]
        note = "; ".join(r.reasons + extra)
        lines.append(f"{mark}{r.gpu[:29]:29s} {r.cloud:9s} {vram} {r.rate_per_hr:>6.2f} "
                     f"{stock:6s} {_t(r.sec_per_result):>10s} {usd_pr:>8s} {per_n:>9s} {first:>8s} {total:>7s} "
                     f"{tusd:>8s}  {note}")
    if not e.rows:
        lines.append("(no GPU in stock)")
    lines.append(f"$/res w = warm cost of one result (pod up, model loaded). $/res N = total $ / {e.count}: cold start "
                 + ("and retrieval " if e.retrieve_sec is not None and e.backend != "modal" else "")
                 + "spread over the N results - the recommendation ranks by total $ (same order).")
    lines.append("")
    if e.recommended:
        r = e.recommended
        incl = ("cold start + retrieval" if e.retrieve_sec is not None and r.backend == "runpod" else "cold start")
        lines.append(f"Recommended: {r.gpu} {r.cloud} - {lb_all}${r.usd_per_result_n:.4f}/{w.unit} incl. {incl} "
                     f"(${r.usd_per_result:.4f} warm), {r.sec_per_result.value:.1f} s/{w.unit} warm, {e.count} for "
                     f"{lb_all}${r.total_usd:.2f}"
                     + (f" (retrieve {_dur(e.retrieve_sec.value)} of {lb_all}{_dur(r.total_sec.value)})"
                        if e.retrieve_sec is not None and r.backend == "runpod" and r.total_sec else "")
                     + (" - run it with /moni-pod:modal-run" if r.backend == "modal" else ""))
    elif e.cheapest_over_budget is not None:
        r = e.cheapest_over_budget
        lines.append(f"No recommendation within the budget. Cheapest option: {r.gpu} {r.cloud} - {e.count} for "
                     f"{lb_all}${r.total_usd:.2f}; needs --budget {lb_all}{e.budget_needed:.2f}")
    for n in e.notes:
        lines.append(f"Note: {n}")
    if e.interactive and e.interactive.get("backend") == "modal":
        i = e.interactive
        lb = ">=" if i["cold_start_is_lower_bound"] else ""
        lines += ["", f"Interactive ({i['gpu']}, per-second billing):",
                  f"  idle: billed only for the scaledown_window tail, {_dur(i['scaledown_sec'])} = "
                  f"${i['scaledown_usd']:.3f} (A), then nothing",
                  f"  an idle gap longer than that means a cold start again: {lb}{_dur(i['cold_start_sec'])} of "
                  f"waiting, {lb}${i['cold_start_usd']:.3f} ({i['cold_start_tag']}) - unless the model is cached "
                  "in a Modal Volume (Volume pricing not verified)"]
    elif e.interactive:
        i = e.interactive
        lb = ">=" if i["cold_start_is_lower_bound"] else ""
        lines += ["", f"Interactive ({i['gpu']} {i['cloud']}):",
                  f"  keep warm while idle: ${i['idle_usd_per_hr']:.2f}/h",
                  f"  stop and cold-start again: {lb}{_dur(i['cold_start_sec'])} of waiting, "
                  f"{lb}${i['cold_start_usd']:.3f} ({i['cold_start_tag']})",
                  f"  break-even idle gap = cold start ({lb}{_dur(i['break_even_idle_sec'])}): keep the pod warm for "
                  f"shorter gaps; stop it after ~{i['suggested_idle_stop_min']} min idle (set a short --hours TTL "
                  "or stop it with /moni-pod:gpu-stop).",
                  f"  {SERVERLESS_POINTER}" + ("" if e.backend == "all" else " (compare with --backend all)")]
    if e.storage:
        s = e.storage
        lines += ["", f"Model storage ({s['gpu']} {s['cloud']}, {s['model_gb']:g} GB):",
                  f"  re-download each session: {_dur(s['download_sec'])} ({'M' if s['download_tag'] == 'measured' else 'A'})"
                  f" = ${s['redownload_usd_per_session']:.3f}/session at this GPU's rate",
                  f"  network volume: ${s['volume_usd_per_month']:.2f}/month (A, {s['volume_rate_source']})",
                  f"  break-even: {s['break_even_sessions_per_month']} sessions/month"]
        if s.get("sessions_per_month") is not None:
            lines.append(f"  at {s['sessions_per_month']:g} sessions/month: re-download "
                         f"${s['redownload_usd_per_month']:.2f} vs volume ${s['volume_usd_per_month']:.2f} -> "
                         f"{s['cheaper']} is cheaper")
        lines.append("  a network volume pins pods to one data center: check stock there with --datacenter <id>.")
    live = "Modal prices are static (A); " if e.backend in ("modal", "all") else ""
    if e.backend != "modal":
        live += "RunPod prices and stock are live; "
    lines += ["", f"M = measured (timings.json), A = assumed (source in --json). {live}"
                  "compute only (disk adds a little). Read-only: start a pod with /moni-pod:gpu-start."]
    return "\n".join(lines)


def render_workloads(ws: dict[str, A.Workload]) -> str:
    lines = ["Workloads (use --workload <id>):"]
    for w in ws.values():
        known = ", ".join(sorted(w.sec_per_result)) or "none yet"
        lines.append(f"  {w.id:28s} {w.title} | >= {w.min_vram_gb.value:g} GB VRAM, {w.dtype} | published/set times: "
                     f"{known}")
    lines.append("Add or override workloads in ~/.moni_pod/workloads.json; record real runs with `moni-pod timing add`.")
    return "\n".join(lines)
