"""`moni-pod modal-run`: a Modal run the user approved, recorded and counted (issue 21 A, issue 20, ADR-0012 revision).

Same approval model as RunPod `gpu-start` (ADR-0002), adapted to serverless:
- `plan()` is read-only: finds the script, the GPU (`--gpu`, else a text scan for `gpu="..."`; the script is never
  imported), prices the run from `estimate` (measured Modal timings first, M/A tags) or `--minutes`, and checks the
  session budget shared with RunPod pods.
- `bind_approval()` (the `--dry-run` approval summary) ties the user's single-use token from `/moni-pod:modal-run` to
  this exact run: script path, script content, args, GPU, the estimate inputs and the sha256 of each `--input` file
  (issue 22). The estimate's scaledown tail and the timeout cap come from the script's own settings (modal_script).
- `execute()` spends money: it consumes that token, writes a ledger entry, runs the user's own `modal run` as a
  subprocess with its output streamed, takes the app id from the "View run at" line (the workspace name in that URL is
  masked in the echoed output and never stored) and records the end and exit status.
- `reconcile()` reads `modal billing report --json` (read-only) and fills in the billed $ per app id; the figure stays
  provisional until a later reconcile sees the same value (>= 1 h after the run) or FINAL_AFTER_HOURS have passed.

moni-pod never reads, prints or copies the Modal token file; it checks only that the file exists. No start/stop/TTL:
Modal containers stop by themselves (ADR-0012 "Decision on stages 2-3").
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import assumptions as A
from . import guard
from . import modal_script
from .ledger import (MODAL_DONE, MODAL_FAILED, MODAL_INTERRUPTED, MODAL_RUNNING, Ledger, ModalRun, parse_iso,
                     to_iso, utcnow)
from .settings import Settings

FINAL_AFTER_HOURS = 24.0  # billed $ is final this long after the run even if no second reconcile saw it unchanged
STABLE_MIN_HOURS = 1.0  # "unchanged since the last reconcile" counts only this long after the run ended
SCALEDOWN_WARN_SEC = 60
BILLING_TIMEOUT_SEC = 120
INTERRUPT_WAIT_SEC = 60  # after Ctrl+C, give `modal run` this long to stop its app before terminating it

APP_URL = re.compile(r"https?://modal\.com/apps/[^/\s]+/[^/\s]+/(ap-[A-Za-z0-9]+)")
# Workspace segment of Modal dashboard URLs: masked in everything moni-pod echoes.
WORKSPACE_URL = re.compile(r"(https?://modal\.com/(?:apps|storage|secrets|settings|usage|environments|logs|"
                           r"sandboxes|deployments)/)[^/\s]+")
GPU_SCAN = re.compile(r"""\bgpu\s*=\s*["']([^"']+)["']""")
WARM_SCAN = re.compile(r"\b(?:min_containers|keep_warm)\s*=\s*([1-9]\d*)")
SECRET_NAME = re.compile(r"token|secret|passw|api[_-]?key|apikey|credential|auth", re.I)


class ModalRunRefused(RuntimeError):
    """A rule refused the run; the message is shown to the user."""


# ---- environment checks (existence only) -------------------------------------------------------
def modal_cli() -> str | None:
    return shutil.which("modal")


def modal_configured() -> bool:
    """Whether Modal has credentials. Existence only: the token file is never opened (ADR-0012 note, 0.2.0).
    MODAL_TOKEN_ID in the environment also counts (its value is not read)."""
    return (Path.home() / ".modal.toml").exists() or bool(os.environ.get("MODAL_TOKEN_ID"))


# ---- helpers -------------------------------------------------------------------------------------
def find_gpu(name: str) -> tuple[A.ModalGpu, int] | None:
    """Modal GPU from a price-table name or a `gpu=` string: "L40S", "A100-80GB", "Modal A100 80GB", "H100:2"."""
    s = name.strip()
    if s.lower().startswith("modal "):
        s = s[6:].strip()
    count = 1
    m = re.match(r"^(.*?):(\d+)$", s)
    if m:
        s, count = m.group(1), int(m.group(2))
    norm = re.sub(r"[\s_-]+", "", s).lower()
    for g in A.MODAL_GPUS:
        if norm in (re.sub(r"[\s_-]+", "", g.name).lower(), re.sub(r"[\s_-]+", "", g.gpu_arg).lower()):
            return g, count
    return None


def scan_script(text: str) -> dict:
    """Text scan only (the script is never imported or run by moni-pod). scaledown_window/timeout: modal_script."""
    return {"gpus": list(dict.fromkeys(GPU_SCAN.findall(text))), "min_containers": bool(WARM_SCAN.search(text))}


def redact_args(args: list[str]) -> list[str]:
    """Arguments as stored in the ledger: values of secret-looking options (`--hf-token x`, `--api-key=x`,
    `TOKEN=x`) become `<redacted>`."""
    out, hide_next = [], False
    for a in args:
        if hide_next:
            out.append("<redacted>")
            hide_next = False
            continue
        if "=" in a:
            k, _ = a.split("=", 1)
            if SECRET_NAME.search(k):
                out.append(k + "=<redacted>")
                continue
        if a.startswith("-") and SECRET_NAME.search(a):
            hide_next = True
        out.append(a)
    return out


def mask_workspace(line: str) -> str:
    return WORKSPACE_URL.sub(r"\1<workspace>", line)


def parse_app_id(line: str) -> str | None:
    m = APP_URL.search(line)
    return m.group(1) if m else None


def _script_file(script: str) -> str:
    return script.split("::", 1)[0]


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def hash_inputs(paths: list[str]) -> tuple[list[dict], list[list[str]], list[str]]:
    """--input files (issue 22): ([{path, size_bytes}] for the summary, sorted [abs path, sha256] for the fingerprint,
    problems). The bytes go into sha256 only; nothing of the content is kept, shown or logged."""
    shown: list[dict] = []
    fp: list[list[str]] = []
    problems: list[str] = []
    for raw in paths:
        p = Path(raw)
        try:
            if not p.is_file():
                problems.append(f"--input {raw}: not a file")
                continue
            h = hashlib.sha256()
            with p.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            shown.append({"path": raw, "size_bytes": p.stat().st_size})
            fp.append([os.path.normcase(os.path.abspath(raw)), h.hexdigest()])
        except OSError as e:
            problems.append(f"--input {raw}: cannot read ({e.strerror or type(e).__name__})")
    return shown, sorted(fp), problems


def unlisted_local_files(args: list[str], inputs: list[str], script_file: str) -> list[str]:
    """Script args (or the value of `key=value`) that name an existing local file not passed with --input. Secret-
    looking values are redacted first, so they are never echoed."""
    known = {os.path.normcase(os.path.abspath(x)) for x in [*inputs, script_file]}
    out: list[str] = []
    for a in redact_args(args):
        for c in ([a] + ([a.split("=", 1)[1]] if "=" in a else [])):
            if not c or c.startswith("<redacted>"):
                continue
            try:
                if os.path.isfile(c) and os.path.normcase(os.path.abspath(c)) not in known and c not in out:
                    out.append(c)
            except (OSError, ValueError):
                pass
    return out


# ---- plan ----------------------------------------------------------------------------------------
@dataclass
class ModalPlan:
    script: str
    script_file: str
    args: list[str]
    gpu: str | None  # Modal price-table name
    gpu_count: int
    gpu_source: str  # "--gpu" | "script" | "-"
    rate_per_hr: float
    workload: str | None
    count: int
    minutes: float | None
    est_sec: float | None
    est_usd: float | None
    est_tag: str  # "M" | "A"
    est_detail: str
    est_lower_bound: bool
    timeout_found: bool
    budget_usd: float
    session_committed_usd: float
    modal_cli: str | None
    configured: bool
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    fingerprint: str = ""
    # issue 22: the script's own scaledown_window/timeout (text scan) and --input files (name and size only)
    scaledown_sec: float = 60.0
    scaledown_source: str = "default"  # script | default | fallback
    scaledown_note: str = ""
    timeout_sec: float | None = None
    timeout_source: str = "default"
    timeout_note: str = ""
    cap_usd: float | None = None  # GPU $/s x timeout (x GPU count): the most one function call can bill on the GPU
    inputs: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def budget_left_usd(self) -> float:
        return self.budget_usd - self.session_committed_usd

    def argv(self) -> list[str]:
        return [self.modal_cli or "modal", "run", self.script, *self.args]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["args"] = redact_args(self.args)
        d["ok"] = self.ok
        return d


def fingerprint(script_file: str, script: str, args: list[str], gpu: str | None, gpu_count: int,
                workload: str | None, count: int, minutes: float | None, budget: float | None,
                inputs: list[list[str]] | None = None) -> str:
    """inputs: sorted [abs path, sha256] of the --input files (issue 22)."""
    try:
        content = hashlib.sha256(Path(script_file).read_bytes()).hexdigest()
    except OSError:
        content = "missing"
    path = os.path.normcase(os.path.abspath(script_file))
    blob = json.dumps([path, script.split("::", 1)[1] if "::" in script else "", content, list(args), gpu, gpu_count,
                       workload, int(count), None if minutes is None else float(minutes),
                       None if budget is None else float(budget), [list(x) for x in (inputs or [])]])
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _estimate_row(workload_id: str, count: int, g: A.ModalGpu, items) -> tuple[object | None, str | None]:
    """(estimate Row for this Modal GPU, error) using estimate's Modal rows (measured Modal timings first)."""
    from . import estimate
    ws = A.load_workloads()
    if workload_id not in ws:
        return None, f"unknown workload {workload_id!r} (see `moni-pod estimate`)"
    e = estimate.build(ws[workload_id], [], True, count=count, items=items, backend="modal", session_budget=None)
    for r in e.rows:
        if r.gpu == f"Modal {g.name}":
            return r, None
    return None, f"no Modal row for {g.name}"


def plan(script: str, args: list[str] | None = None, *, gpu: str | None = None, workload: str | None = None,
         count: int = 1, minutes: float | None = None, budget: float | None = None, session_id: str | None,
         settings: Settings, ledger: Ledger | None = None, now: datetime | None = None, items=None,
         cli: Callable[[], str | None] | None = None, configured: Callable[[], bool] | None = None,
         inputs: list[str] | None = None) -> ModalPlan:
    """Read-only approval summary for one Modal run. inputs: local files the script reads (--input); their sha256
    goes into the fingerprint, the summary shows name and size only."""
    from . import timings as timings_mod
    from .start import session_committed
    cli = cli or modal_cli
    configured = configured or modal_configured
    args = list(args or [])
    now = now or utcnow()
    ledger = ledger or Ledger()
    problems: list[str] = []
    warnings: list[str] = []
    sfile = _script_file(script)

    exe = cli()
    if not exe:
        problems.append("the `modal` CLI is not on PATH (install it with `uv tool install modal` or `pip install "
                        "modal`, then the user runs `modal setup` in their own terminal)")
    is_conf = configured()
    if not is_conf:
        problems.append("Modal is not configured on this machine (no ~/.modal.toml): the user runs `modal setup` in "
                        "their own terminal. moni-pod only checks that the file exists and never reads it.")
    text = ""
    if not sfile.lower().endswith(".py"):
        problems.append(f"{sfile}: not a .py file")
    try:
        text = Path(sfile).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        problems.append(f"cannot read the script {sfile}: {e.strerror or e}")
    scan = scan_script(text)
    conf = modal_script.read_settings(sfile, text)  # text scan; the script is never imported
    sd, to = conf.scaledown, conf.timeout
    shown_inputs, input_fp, input_problems = hash_inputs(list(inputs or []))
    problems += input_problems

    g, n, source = None, 1, "-"
    if gpu:
        found = find_gpu(gpu)
        if found is None:
            problems.append(f"unknown Modal GPU {gpu!r}; known: " + ", ".join(x.gpu_arg for x in A.MODAL_GPUS))
        else:
            (g, n), source = found, "--gpu"
            scanned = [find_gpu(s) for s in scan["gpus"]]
            if scan["gpus"] and all(s is None or s[0] is not g for s in scanned):
                warnings.append(f"--gpu {gpu} but the script says gpu={', '.join(scan['gpus'])}: Modal runs what the "
                                "script says; the estimate uses --gpu.")
    elif len(scan["gpus"]) == 1:
        found = find_gpu(scan["gpus"][0])
        if found is None:
            problems.append(f"the script asks for gpu={scan['gpus'][0]!r}, which is not in moni-pod's Modal price "
                            "table: pass --gpu <name>")
        else:
            (g, n), source = found, "script"
    elif len(scan["gpus"]) > 1:
        problems.append(f"the script names several GPUs ({', '.join(scan['gpus'])}): pass --gpu <the one this run "
                        "uses>")
    elif text:
        problems.append("no gpu=\"...\" found in the script: pass --gpu <name> (a CPU-only run is not priced by "
                        "moni-pod)")
    rate = g.usd_per_hr * n if g else 0.0

    est_sec = est_usd = None
    tag, detail, lower = "A", "", False
    if count < 1:
        problems.append("--count must be >= 1")
    if minutes is not None and minutes <= 0:
        problems.append("--minutes must be positive")
    tail = sd.value
    tail_tag = "script" if sd.from_script else "A, Modal default"
    if g and count >= 1:
        cands = []
        if workload:
            row, err = _estimate_row(workload, count, g, items if items is not None else timings_mod.Timings().load())
            if err:
                problems.append(err)
            elif row.total_sec is None:
                if minutes is None:
                    problems.append(f"no seconds-per-result figure for {workload} on Modal {g.name}: record a timing "
                                    "(`moni-pod timing add`) or pass --minutes <expected minutes>")
            else:
                lb = row.total_sec.source.startswith("sum without startup")
                sec = row.total_sec.value + tail
                cands.append((sec, "M" if row.total_sec.tag == "measured" else "A",
                              f"{workload} x{count}: cold start + {count} x "
                              f"{row.sec_per_result.value:.1f} s "
                              f"({'M' if row.sec_per_result.tag == 'measured' else 'A'}) + scaledown "
                              f"{tail:g} s ({tail_tag})" + (" - startup unknown, a lower bound" if lb else ""), lb))
        if minutes is not None and minutes > 0:
            cands.append((minutes * 60 + tail, "A", f"--minutes {minutes:g} + scaledown {tail:g} s ({tail_tag})",
                          False))
        if not workload and minutes is None:
            problems.append("give --workload <id> --count N (priced from timings) or --minutes <expected minutes>, so "
                            "the expected cost can be shown before the run")
        if cands:
            est_sec, tag, detail, lower = max(cands, key=lambda c: c[0])
            if len(cands) > 1:
                detail += " (the larger of --workload and --minutes)"
            est_usd = rate * est_sec / 3600

    bud = budget if budget is not None else settings.session_budget_usd
    committed = session_committed(ledger.load(), session_id or "", now, ledger.load_modal()) if session_id else 0.0
    if not session_id:
        problems.append("session id unknown: run inside Claude Code or pass --session")
    if est_usd is not None and committed + est_usd > bud + 1e-9:
        problems.append(f"estimated ${est_usd:.2f} + already committed this session ${committed:.2f} exceeds the "
                        f"session budget ${bud:.2f} (RunPod and Modal share it; --budget overrides)")

    cap = rate * to.value / 3600 if (g and to.value is not None) else None
    if text and to.source == "default":
        warnings.append("no timeout= in the script: Modal's default function timeout (300 s per call) applies; "
                        "moni-pod cannot enforce a time limit on the script.")
    elif text and to.source == "fallback":
        warnings.append(f"{to.describe()}: the hard cap per call is not known.")
    if text and sd.source == "fallback":
        warnings.append(f"{sd.describe()} - the estimate uses that.")
    if est_sec is not None and to.value is not None and est_sec - tail > to.value + 1e-9:
        warnings.append(f"the expected run time ({(est_sec - tail) / 60:.1f} min) is longer than timeout={to.value:g} s: "
                        "Modal stops a call at its timeout, so this run may fail before it finishes.")
    if sd.value > SCALEDOWN_WARN_SEC:
        warnings.append(f"scaledown_window={sd.value:g} s: an idle container keeps billing that long after the last "
                        f"call (~${rate * sd.value / 3600:.3f} each time at this GPU's rate); the estimate counts it "
                        "once.")
    unlisted = unlisted_local_files(args, list(inputs or []), sfile)
    if unlisted:
        warnings.append("script argument(s) " + ", ".join(unlisted) + " look like local files not passed with "
                        "--input: a change to them after this summary is not caught by the approval.")
    if scan["min_containers"]:
        warnings.append("min_containers/keep_warm > 0 in the script: a deployed app keeps containers warm and bills "
                        "while idle (only `modal run` is gated here).")
    if lower:
        warnings.append("startup time on Modal is not measured yet: the expected time and cost are lower bounds.")
    warnings.append("GPU only: Modal also bills CPU and memory per second (not in this estimate); the billed figure "
                    "comes from `moni-pod reconcile` after the run.")

    fp = fingerprint(sfile, script, args, g.name if g else None, n, workload, count, minutes, budget, input_fp)
    return ModalPlan(script=script, script_file=sfile, args=args, gpu=g.name if g else None, gpu_count=n,
                     gpu_source=source, rate_per_hr=round(rate, 6), workload=workload, count=count, minutes=minutes,
                     est_sec=None if est_sec is None else round(est_sec, 1),
                     est_usd=None if est_usd is None else round(est_usd, 4), est_tag=tag, est_detail=detail,
                     est_lower_bound=lower, timeout_found=to.source != "default", budget_usd=bud,
                     session_committed_usd=round(committed, 4), modal_cli=exe, configured=is_conf,
                     problems=problems, warnings=warnings, fingerprint=fp,
                     scaledown_sec=tail, scaledown_source=sd.source, scaledown_note=sd.describe(),
                     timeout_sec=to.value, timeout_source=to.source, timeout_note=to.describe(),
                     cap_usd=None if cap is None else round(cap, 4), inputs=shown_inputs)


def render(p: ModalPlan) -> str:
    lb = ">=" if p.est_lower_bound else ""
    gpu = f"Modal {p.gpu}" + (f" x{p.gpu_count}" if p.gpu_count > 1 else "") if p.gpu else "unknown"
    lines = [
        f"Modal run:  modal run {p.script}" + (" " + " ".join(redact_args(p.args)) if p.args else ""),
        f"GPU:        {gpu} ({'from --gpu' if p.gpu_source == '--gpu' else 'from the script' if p.gpu_source == 'script' else '-'})"
        + (f", ${p.rate_per_hr:.2f}/h (A, static price, {A.MODAL_PRICING_URL} checked {A.MODAL_CHECKED})"
           if p.gpu else ""),
    ]
    if p.est_usd is not None:
        lines.append(f"Expected:   {lb}{p.est_sec / 60:.1f} min, {lb}${p.est_usd:.3f} ({p.est_tag}) - {p.est_detail}")
    else:
        lines.append("Expected:   unknown")
    lines.append(f"Scaledown:  {p.scaledown_sec:g} s in the estimate - {p.scaledown_note}")
    if p.cap_usd is not None:
        gpu_n = f" x {p.gpu_count} GPUs" if p.gpu_count > 1 else ""
        lines.append(f"Hard cap:   ${p.cap_usd:.3f} per function call = GPU ${p.rate_per_hr / 3600:.6f}/s{gpu_n} x "
                     f"timeout {p.timeout_sec:g} s ({p.timeout_note}); a script that makes several calls (.map, a "
                     "loop) can bill that per call, plus the scaledown tail.")
    elif p.gpu:
        lines.append(f"Hard cap:   unknown - {p.timeout_note}")
    if p.inputs:
        lines.append("Inputs:     " + ", ".join(f"{x['path']} ({_size(x['size_bytes'])})" for x in p.inputs)
                     + " - sha256 in the approval: a change after this summary voids it")
    lines.append(f"Budget:    ${p.budget_usd:.2f} per session, RunPod and Modal together (already committed: "
                 f"${p.session_committed_usd:.2f}, left ${p.budget_left_usd:.2f})")
    lines.append("Stops:      by itself when the script ends (no pod, nothing billed while idle after the scaledown "
                 "window); Ctrl+C stops the app.")
    for w in p.warnings:
        lines.append(f"Note:       {w}")
    if p.problems:
        lines.append("REFUSED:")
        lines += [f"  - {x}" for x in p.problems]
    else:
        lines.append("OK to run. Needs the user's confirmation (one-time approval from /moni-pod:modal-run).")
    return "\n".join(lines)


def bind_approval(p: ModalPlan, session_id: str, now: datetime | None = None) -> guard.Token | None:
    """Tie the user's pending /moni-pod:modal-run approval to this run (only for an OK plan). None if there is no
    approval yet; TokenError if the approval is already tied to a different run."""
    if not p.ok or not session_id:
        return None
    if guard.find_valid("modal", session_id, now=now) is None:
        return None
    return guard.bind("modal", session_id, p.fingerprint, now=now)


# ---- execute -------------------------------------------------------------------------------------
class Interrupted(Exception):
    def __init__(self, exit_code: int | None):
        super().__init__("interrupted")
        self.exit_code = exit_code


def stream_subprocess(argv: list[str], on_line: Callable[[str], None]) -> int:
    """Run `modal run ...` and pass each output line to on_line. Ctrl+C reaches `modal run` too (same console), which
    stops its app; we wait for it, then raise Interrupted."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True,
                            encoding="utf-8", errors="replace", bufsize=1)
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            on_line(line.rstrip("\r\n"))
        return proc.wait()
    except KeyboardInterrupt:
        try:
            code = proc.wait(timeout=INTERRUPT_WAIT_SEC)
        except subprocess.TimeoutExpired:
            proc.terminate()
            code = proc.wait(timeout=10)
        raise Interrupted(code)


def execute(p: ModalPlan, *, session_id: str, ledger: Ledger | None = None, now: datetime | None = None,
            runner: Callable[[list[str], Callable[[str], None]], int] = stream_subprocess,
            echo: Callable[[str], None] = print, clock: Callable[[], datetime] = utcnow) -> ModalRun:
    if not p.ok:
        raise ModalRunRefused("; ".join(p.problems))
    tok = guard.consume("modal", session_id, now=now, fingerprint=p.fingerprint)  # TokenError without the user's go
    ledger = ledger or Ledger()
    started = now or clock()
    run = ModalRun(run_id="mr-" + secrets.token_hex(4), session_id=session_id, script=p.script,
                   args=redact_args(p.args), gpu=p.gpu, gpu_count=p.gpu_count, rate_per_hr=p.rate_per_hr,
                   started_at=to_iso(started), est_usd=p.est_usd or 0.0, est_sec=p.est_sec, est_tag=p.est_tag,
                   workload=p.workload, count=p.count, budget_usd=p.budget_usd, token_id=tok.id)
    ledger.add_modal(run)  # recorded before anything runs: a crash still leaves the entry

    def on_line(line: str) -> None:
        app = parse_app_id(line)
        if app and run.app_id is None:
            run.app_id = app
            ledger.update_modal(run.run_id, app_id=app)
        echo(mask_workspace(line))

    status, code = MODAL_FAILED, None
    try:
        code = runner(p.argv(), on_line)
        status = MODAL_DONE if code == 0 else MODAL_FAILED
    except Interrupted as e:
        status, code = MODAL_INTERRUPTED, e.exit_code
    except KeyboardInterrupt:
        status = MODAL_INTERRUPTED
    except OSError as e:
        echo(f"moni-pod: could not start `modal run`: {e}")
    except BaseException:
        ledger.update_modal(run.run_id, ended_at=to_iso(clock()), status=MODAL_FAILED, app_id=run.app_id)
        raise
    return ledger.update_modal(run.run_id, ended_at=to_iso(clock()), exit_code=code, status=status,
                               app_id=run.app_id)


# ---- reconcile -----------------------------------------------------------------------------------
@dataclass
class ModalSettlement:
    run_id: str
    app_id: str | None
    script: str
    status: str
    est_usd: float
    billed_usd: float | None
    final: bool
    note: str = ""


def _day(iso: str) -> datetime:
    d = parse_iso(iso)
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def billing_report(start: str, end: str, cli: str | None = None) -> list[dict]:
    """`modal billing report --json --start <day> --end <day>` through the user's own Modal CLI login (read-only;
    allowed by the lock). Returns the parsed list. Raises RuntimeError with a short reason."""
    exe = cli or modal_cli()
    if not exe:
        raise RuntimeError("the `modal` CLI is not on PATH")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    try:
        proc = subprocess.run([exe, "billing", "report", "--json", "--start", start, "--end", end],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                              timeout=BILLING_TIMEOUT_SEC)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"`modal billing report` failed: {type(e).__name__}") from e
    if proc.returncode != 0:
        tail = mask_workspace((proc.stderr or "").strip().splitlines()[-1] if proc.stderr.strip() else "")
        raise RuntimeError(f"`modal billing report` exited {proc.returncode}: {tail[:200]}")
    return parse_billing(proc.stdout)


def parse_billing(text: str) -> list[dict]:
    data = json.loads(text or "[]")
    if isinstance(data, dict):  # tolerate a wrapped shape
        data = data.get("data") or data.get("items") or []
    if not isinstance(data, list):
        raise RuntimeError("unexpected `modal billing report --json` shape")
    return [r for r in data if isinstance(r, dict)]


def cost_by_app(rows: list[dict]) -> dict[str, float]:
    """Sum of `cost` per `object_id` (an app that crossed UTC midnight has one row per day). Only ids and amounts are
    kept; descriptions and environment names are dropped."""
    out: dict[str, float] = {}
    for r in rows:
        oid = r.get("object_id")
        try:
            c = float(r.get("cost"))
        except (TypeError, ValueError):
            continue
        if isinstance(oid, str) and oid:
            out[oid] = out.get(oid, 0.0) + c
    return out


def reconcile(*, ledger: Ledger | None = None, now: datetime | None = None,
              report: Callable[[str, str], list[dict]] = billing_report) -> list[ModalSettlement]:
    """Fill in billed $ for Modal runs not final yet. One report call covers them all (UTC days, end exclusive)."""
    ledger = ledger or Ledger()
    now = now or utcnow()
    runs = [r for r in ledger.load_modal() if not r.billed_final and r.status != MODAL_RUNNING]
    out: list[ModalSettlement] = []
    todo = [r for r in runs if r.app_id]
    for r in runs:
        if not r.app_id:
            out.append(ModalSettlement(r.run_id, None, r.script, r.status, r.est_usd, None, False,
                                       "no app id was seen in the run output: billing cannot be matched"))
    if not todo:
        return out
    start = min(_day(r.started_at) for r in todo)
    end = max(_day(r.ended_at or r.started_at) for r in todo) + timedelta(days=1)
    costs = cost_by_app(report(start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")))
    for r in todo:
        new = costs.get(r.app_id)
        ended = parse_iso(r.ended_at or r.started_at)
        age_h = (now - ended).total_seconds() / 3600
        if new is None:
            out.append(ModalSettlement(r.run_id, r.app_id, r.script, r.status, r.est_usd, r.billed_usd, False,
                                       "not in the billing report yet (usually a few minutes after the run)"))
            continue
        new = round(new, 6)
        same = r.billed_usd is not None and abs(r.billed_usd - new) < 1e-6
        final = age_h >= FINAL_AFTER_HOURS or (same and age_h >= STABLE_MIN_HOURS)
        note = "final" if final else (
            "provisional: Modal's figure can still grow for a while; a later reconcile settles it")
        ledger.update_modal(r.run_id, billed_usd=new, billed_checked_at=to_iso(now), billed_final=final)
        out.append(ModalSettlement(r.run_id, r.app_id, r.script, r.status, r.est_usd, new, final, note))
    return out


def render_settlement(s: ModalSettlement) -> str:
    billed = "pending" if s.billed_usd is None else f"${s.billed_usd:.4f}" + ("" if s.final else " (provisional)")
    return (f"Modal {s.app_id or s.run_id} {s.script} [{s.status}]  estimate ${s.est_usd:.4f}  Modal billed {billed}"
            + (f"\n  {s.note}" if s.note and s.note != "final" else ""))
