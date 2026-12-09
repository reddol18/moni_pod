"""Model prefetch at pod start (issue 8, ADR-0010).

`/gpu-start --model <hf repo> [--include patterns]` makes the pod download the model in the background as soon as
the container starts, while the user's own setup runs. The TTL watchdog starts first and is not touched: the
download runs in its own background subshell, so it can neither delay nor outlive the auto-stop.

- Size and file list come from the public Hugging Face API (`/api/models/<repo>?blobs=true`), read-only, no token.
- `--include` keeps only matching files (Hugging Face `allow_patterns`, fnmatch), e.g. the diffusers layout of
  FLUX.1-dev without the duplicate single-file checkpoint.
- A gated model's token is a RunPod secret referenced in the pod env (`--hf-secret <name>`): moni_pod never reads,
  stores or prints the token itself. RunPod documents the `{{ RUNPOD_SECRET_<name> }}` reference for pod env
  (https://docs.runpod.io/pods/templates/secrets); that it resolves in a `POST /v2/pods` body is to be verified live
  (issue 10).
- The pod writes a small status JSON (state, start/end epoch, bytes) next to the model; `moni-pod prefetch-status`
  reads it over SSH and records it in the ledger and timings.
- Issue 12: `--model` may be given more than once. The pod downloads the models one after another in the same
  background prefetch; each model keeps its own directory and status JSON (same format as a single model), and the
  shared `--include` applies to every model. A single model keeps the 0.2.0 env format (MONI_POD_MODEL ...); several
  models are listed in MONI_POD_MODELS, one `repo|dir|status file` per line.
"""

from __future__ import annotations

import fnmatch
import json
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass

HF_API = "https://huggingface.co/api/models/"
USER_AGENT = "moni-pod/0.2"

SCRIPT_ENV = "MONI_POD_PREFETCH_SCRIPT"
PY_ENV = "MONI_POD_PREFETCH_PY"
MODEL_ENV = "MONI_POD_MODEL"
MODELS_ENV = "MONI_POD_MODELS"  # issue 12: several models, one "repo|dir|status file" per line
INCLUDE_ENV = "MONI_POD_MODEL_INCLUDE"  # newline separated patterns
DIR_ENV = "MONI_POD_MODEL_DIR"
STATUS_ENV = "MONI_POD_PREFETCH_STATUS"
DEFAULT_ROOT = "/workspace/models"
LOG_FILE = "/tmp/moni_pod_prefetch.log"


@dataclass
class ModelFiles:
    repo: str
    files: list[tuple[str, int]]  # (path, bytes)
    gated: bool

    def select(self, include: list[str] | None) -> list[tuple[str, int]]:
        if not include:
            return list(self.files)
        return [(p, n) for p, n in self.files if any(fnmatch.fnmatch(p, pat) for pat in include)]

    @property
    def total_bytes(self) -> int:
        return sum(n for _, n in self.files)


def fetch_model_files(repo: str, timeout: float = 15) -> ModelFiles:
    """Public metadata of a Hugging Face model repo (works for gated repos without a token)."""
    url = HF_API + urllib.parse.quote(repo, safe="/") + "?blobs=true"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    files = [(s["rfilename"], int(s.get("size") or 0)) for s in data.get("siblings") or []]
    return ModelFiles(repo=repo, files=files, gated=bool(data.get("gated")))


def model_dir(repo: str, root: str = DEFAULT_ROOT) -> str:
    return f"{root.rstrip('/')}/{repo}"


def status_path(repo: str, root: str = DEFAULT_ROOT) -> str:
    return f"{model_dir(repo, root)}/.moni_pod_prefetch.json"


# Hugging Face repo ids: `name` or `org/name`, letters, digits, `_`, `-`, `.`. Checked because the id goes into the
# in-pod script's status JSON and the MONI_POD_MODELS line format.
_REPO_RE = re.compile(r"^[A-Za-z0-9][\w.-]*(?:/[\w.-]+)?$")


def valid_repo(repo: str) -> bool:
    return bool(_REPO_RE.match(repo or "")) and ".." not in repo


def split_models(values) -> list[str]:
    """`--model` values (repeatable, each may be a comma list) -> repo ids in order, duplicates dropped."""
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for v in values:
        for r in str(v).split(","):
            r = r.strip()
            if r and r not in out:
                out.append(r)
    return out


def secret_ref(name: str) -> str:
    """RunPod's reference to an account secret inside a pod env value (resolved by RunPod at start)."""
    if not name or not all(c.isalnum() or c in "_-" for c in name):
        raise ValueError("secret name may contain letters, digits, _ and - only")
    return "{{ RUNPOD_SECRET_" + name + " }}"


# Runs inside the pod (python3). Reads its inputs from the environment; writes only the status file and the model.
PREFETCH_PY = r"""
import json, os, time
st = os.environ["MONI_POD_PREFETCH_STATUS"]
def put(**kw):
    tmp = st + ".tmp"
    with open(tmp, "w") as f:
        json.dump(kw, f)
    os.replace(tmp, st)
t0 = float(os.environ.get("MONI_POD_PREFETCH_T0") or time.time())
repo = os.environ["MONI_POD_MODEL"]
dest = os.environ["MONI_POD_MODEL_DIR"]
inc = [p for p in os.environ.get("MONI_POD_MODEL_INCLUDE", "").splitlines() if p.strip()] or None
t1 = time.time()
put(state="downloading", model=repo, started=t0, download_started=t1)
try:
    from huggingface_hub import snapshot_download
    snapshot_download(repo_id=repo, allow_patterns=inc, local_dir=dest)
except Exception as e:
    put(state="failed", model=repo, started=t0, download_started=t1, failed=time.time(), error=str(e)[:300])
    raise SystemExit(1)
t2 = time.time()
size = 0
for d, _, fs in os.walk(dest):
    if "/.cache" in d.replace(os.sep, "/"):
        continue
    for n in fs:
        try:
            size += os.path.getsize(os.path.join(d, n))
        except OSError:
            pass
put(state="done", model=repo, started=t0, download_started=t1, finished=t2, bytes=size)
""".strip()

# Runs inside the pod (sh), in the background after the TTL watchdog has started. Installs huggingface_hub with
# whatever the image has (uv, else pip), then runs PREFETCH_PY once per model, one model after another (issue 12).
# huggingface_hub >= 0.32 pulls in hf_xet by itself (no extra needed); HF_XET_HIGH_PERFORMANCE=1 in the env is its
# fast mode. hf_transfer is deprecated and unused. A failed model does not stop the next one; the exit code is 1 if
# any model failed. Each model's `started` is when its turn began, so `download_sec` never includes an earlier model.
# Issue 15 (ADR-0010 decision 13): with a token in the env (--hf-secret), it is first written once to the Hugging Face
# token file of the login user (~/.cache/huggingface/token, mode 600, created under umask 077), where huggingface_hub
# and the `hf` CLI look when HF_TOKEN is not set - so SSH shells, which do not get the container env, can download
# gated models. `printf` is a shell builtin (no process command line); an existing token file is never overwritten;
# the token is never echoed, logged or put in the status JSON.
PREFETCH_SH = r"""
if [ -n "${HF_TOKEN:-}" ]; then
  hf_tf="${HOME:-/root}/.cache/huggingface/token"
  if [ -s "$hf_tf" ]; then
    echo "moni_pod: $hf_tf already exists; left as is"
  else
    ( umask 077; mkdir -p "$(dirname "$hf_tf")" && printf '%s' "$HF_TOKEN" > "$hf_tf" && chmod 600 "$hf_tf" ) \
      && echo "moni_pod: HF token saved for SSH shells in $hf_tf (mode 600)" \
      || echo "moni_pod: could not save the HF token file for SSH shells"
  fi
fi
models="${MONI_POD_MODELS:-}"
if [ -z "$models" ]; then
  models="${MONI_POD_MODEL:?}|${MONI_POD_MODEL_DIR:?}|${MONI_POD_PREFETCH_STATUS:?}"
fi
put() { mkdir -p "$(dirname "$3")"; printf '{"state":"%s","model":"%s"%s}\n' "$1" "$2" "${4:-}" > "$3"; }
each() { printf '%s\n' "$models" | while IFS='|' read -r r d s; do [ -n "$r" ] && put "$1" "$r" "$s" "${2:-}"; done; }
each queued
run_py() { "$@" -c 'import os; exec(os.environ["MONI_POD_PREFETCH_PY"])' </dev/null; }
use_uv=
if command -v uv >/dev/null 2>&1; then
  use_uv=1
else
  py=$(command -v python3 || command -v python)
  if [ -z "$py" ]; then
    each failed ',"error":"no python3 or uv in the image"'
    exit 1
  fi
  "$py" -m pip install -q -U "huggingface_hub>=0.32" 2>/dev/null \
    || "$py" -m pip install -q -U --break-system-packages "huggingface_hub>=0.32" \
    || { each failed ',"error":"pip install huggingface_hub failed"'; exit 1; }
fi
rc=0
while IFS='|' read -r repo dir st; do
  [ -n "$repo" ] || continue
  mkdir -p "$dir"
  MONI_POD_PREFETCH_T0=$(date +%s)
  export MONI_POD_MODEL="$repo" MONI_POD_MODEL_DIR="$dir" MONI_POD_PREFETCH_STATUS="$st" MONI_POD_PREFETCH_T0
  put installing "$repo" "$st" ",\"started\":$MONI_POD_PREFETCH_T0"
  if [ -n "$use_uv" ]; then
    run_py uv run --no-project --quiet --with "huggingface_hub>=0.32" python3 || rc=1
  else
    run_py "$py" || rc=1
  fi
done <<MONI_POD_EOF
$models
MONI_POD_EOF
exit $rc
""".strip()


def env(repo: str | list[str], include: list[str] | None, *, root: str = DEFAULT_ROOT,
        hf_secret: str | None = None) -> dict:
    """Env vars for POST /v2/pods that make the TTL wrapper start the prefetch (see ttl.WATCHDOG).
    One repo: the 0.2.0 format (MONI_POD_MODEL, _DIR, _PREFETCH_STATUS). Several: MONI_POD_MODELS lines."""
    repos = [repo] if isinstance(repo, str) else list(repo)
    if not repos:
        raise ValueError("no model")
    for r in repos:
        if not valid_repo(r):
            raise ValueError(f"not a Hugging Face repo id: {r!r}")
    out = {SCRIPT_ENV: PREFETCH_SH, PY_ENV: PREFETCH_PY}
    if len(repos) == 1:
        out.update({MODEL_ENV: repos[0], DIR_ENV: model_dir(repos[0], root),
                    STATUS_ENV: status_path(repos[0], root)})
    else:
        out[MODELS_ENV] = "\n".join(f"{r}|{model_dir(r, root)}|{status_path(r, root)}" for r in repos)
    out["HF_XET_HIGH_PERFORMANCE"] = "1"
    if include:
        out[INCLUDE_ENV] = "\n".join(include)
    if hf_secret:
        out["HF_TOKEN"] = secret_ref(hf_secret)
    return out


def status_command(status_path: str) -> str:
    """Remote command for `moni-pod prefetch-status`: print the status JSON (or nothing)."""
    q = status_path.replace("'", "")
    return f"cat '{q}' 2>/dev/null || true"


SEP = "@@moni_pod_status@@"


def status_command_multi(paths: list[str]) -> str:
    """One SSH call for several models: each status JSON (or nothing), each followed by a separator line."""
    parts = [f"cat '{p.replace(chr(39), '')}' 2>/dev/null; echo; echo '{SEP}'" for p in paths]
    return "; ".join(parts)


def split_multi(text: str, n: int) -> list[str]:
    chunks = (text or "").split(SEP)
    return [(chunks[i] if i < len(chunks) else "") for i in range(n)]


def parse_status(text: str) -> dict | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        d = json.loads(text.splitlines()[-1])
    except json.JSONDecodeError:
        return None
    return d if isinstance(d, dict) else None


class PrefetchStatusError(RuntimeError):
    pass


def _iso(epoch) -> str | None:
    from datetime import datetime, timezone
    from .ledger import to_iso
    try:
        return to_iso(datetime.fromtimestamp(float(epoch), timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def merge_status(pf: dict, st: dict, rate_per_hr: float) -> dict:
    """Ledger prefetch dict updated with the pod's status JSON. Download time = download_started -> finished
    (install time before it is kept apart as `install_sec`); its cost at the pod's rate is the billed waiting."""
    out = dict(pf)
    out["state"] = st.get("state") or out.get("state")
    for k in ("started", "download_started", "finished", "failed"):
        if st.get(k) is not None:
            out[k] = _iso(st[k])
    if st.get("error"):
        out["error"] = str(st["error"])[:300]
    try:
        if st.get("download_started") is not None and st.get("started") is not None:
            out["install_sec"] = round(float(st["download_started"]) - float(st["started"]), 1)
        if st.get("state") == "done" and st.get("finished") is not None and st.get("download_started") is not None:
            sec = max(0.0, float(st["finished"]) - float(st["download_started"]))
            out["download_sec"] = round(sec, 1)
            out["download_usd"] = round(rate_per_hr * sec / 3600, 4)
        if st.get("bytes") is not None:
            out["bytes"] = int(st["bytes"])
            out["gb"] = round(int(st["bytes"]) / 1e9, 3)
    except (TypeError, ValueError):
        pass
    return out


def check(pod_id: str, *, client, ledger=None, timings_store=None, ssh=None, now=None) -> dict:
    """`moni-pod prefetch-status` (read-only on RunPod): read the status JSON over SSH, update the ledger and,
    once done, add one measured download Timing. Returns the updated prefetch dict."""
    from . import extend, status as status_mod, timings
    from .ledger import Ledger
    ledger = ledger or Ledger()
    timings_store = timings_store or timings.Timings()
    ssh = ssh or extend.run_ssh
    rec = ledger.get(pod_id)
    if rec is None:
        raise PrefetchStatusError(f"{pod_id} is not in the moni_pod ledger")
    if not rec.prefetch:
        raise PrefetchStatusError(f"{pod_id} was started without --model; nothing to check")
    target = status_mod.ssh_target(client.get_pod(pod_id))
    if target is None:
        raise PrefetchStatusError("pod has no direct SSH right now (not running, or no 22/tcp)")
    rate = rec.cost_per_hr + rec.running_disk_per_hr
    include = rec.prefetch.get("include")
    entries = rec.prefetch.get("models")
    if not entries:  # one model: the 0.2.0 ledger format, one status file
        proc = ssh(*target, status_command(rec.prefetch["status_file"]))
        _ssh_ok(proc)
        st = parse_status(proc.stdout)
        if st is None:
            return {**rec.prefetch, "state": rec.prefetch.get("state") or "requested", "note": "no status file yet"}
        pf = merge_status(rec.prefetch, st, rate)
        _record_timing(pf, include, rec, pod_id, timings_store, timings)
        ledger.update(pod_id, prefetch=pf)
        return pf
    # Issue 12: several models, one status file each, read in one SSH call; one download Timing per model.
    proc = ssh(*target, status_command_multi([e["status_file"] for e in entries]))
    _ssh_ok(proc)
    merged = []
    for e, chunk in zip(entries, split_multi(proc.stdout, len(entries))):
        st = parse_status(chunk)
        m = merge_status(e, st, rate) if st else {**e, "state": e.get("state") or "requested"}
        _record_timing(m, include, rec, pod_id, timings_store, timings)
        merged.append(m)
    pf = {**rec.prefetch, "models": merged, **aggregate(merged)}
    pf.pop("note", None)
    if all(m.get("state") in (None, "requested") for m in merged):
        pf["note"] = "no status file yet"
    ledger.update(pod_id, prefetch=pf)
    return pf


def _ssh_ok(proc) -> None:
    if proc.returncode != 0:
        raise PrefetchStatusError(f"SSH failed (exit {proc.returncode}): {(proc.stderr or '').strip()[:200]}")


def _record_timing(pf: dict, include, rec, pod_id: str, timings_store, timings) -> None:
    """Once a model is done: one measured download Timing for it (never twice: `timing_recorded`)."""
    if pf.get("state") == "done" and pf.get("download_sec") and pf.get("gb") and not pf.get("timing_recorded"):
        timings_store.add(timings.Timing(phase="download", seconds=max(pf["download_sec"], 0.1), gpu=rec.hw_id,
                                         model=pf.get("model"), gb=pf["gb"], pod_id=pod_id,
                                         note="include: " + ",".join(include) if include else ""))
        pf["timing_recorded"] = True


def aggregate(models: list[dict]) -> dict:
    """Overall state and totals of a multi-model prefetch. done = every model done; failed = none still pending
    and at least one failed; otherwise the earliest pending state."""
    states = [m.get("state") or "requested" for m in models]
    if all(s == "done" for s in states):
        state = "done"
    elif all(s in ("done", "failed") for s in states):
        state = "failed"
    elif any(s in ("installing", "downloading") for s in states):
        state = "downloading"
    elif any(s == "queued" for s in states):
        state = "queued"
    else:
        state = "requested"
    out: dict = {"state": state}
    done = [m for m in models if m.get("state") == "done"]
    if done:
        out["download_sec"] = round(sum(m.get("download_sec") or 0 for m in done), 1)
        out["download_usd"] = round(sum(m.get("download_usd") or 0 for m in done), 4)
        out["gb"] = round(sum(m.get("gb") or 0 for m in done), 3)
        out["models_done"] = len(done)
    return out


def summary_line(pf: dict | None) -> str | None:
    """One line for `moni-pod status`: the prefetch and its billed download time, apart from the run total."""
    if not pf:
        return None
    state = pf.get("state") or "requested"
    def gb(v):
        return f"{v:g}" if isinstance(v, (int, float)) else "?"
    if pf.get("models"):  # issue 12: several models, one segment each
        parts = []
        for m in pf["models"]:
            s = m.get("state") or "requested"
            seg = f"{m.get('model')} ({gb(m.get('selected_gb'))} GB) {s}"
            if s == "done" and m.get("download_sec") is not None:
                seg += f" {m['download_sec'] / 60:.1f} min ~${m.get('download_usd', 0):.3f}"
            elif s == "failed":
                seg += f" ({m.get('error', 'see /tmp/moni_pod_prefetch.log on the pod')})"
            parts.append(seg)
        head = f"{len(pf['models'])} models ({gb(pf.get('selected_gb'))} GB selected): {state} - " + "; ".join(parts)
        if state == "done" and pf.get("download_sec") is not None:
            return (f"{head} - total {pf['download_sec'] / 60:.1f} min, billed ~${pf.get('download_usd', 0):.3f} "
                    "of GPU time while waiting (measured)")
        if state == "failed":
            return head
        est = pf.get("download_sec_est")
        tail = f" - estimate {est / 60:.0f} min total, ~${pf.get('download_usd_est', 0):.3f} (assumed)" if est else ""
        return head + tail + "; check with `moni-pod prefetch-status --pod <id>`"
    head = f"model {pf.get('model')} ({gb(pf.get('selected_gb'))} GB selected): {state}"
    if state == "done" and pf.get("download_sec") is not None:
        return (f"{head} - downloaded {gb(pf.get('gb'))} GB in {pf['download_sec'] / 60:.1f} min, "
                f"billed ~${pf.get('download_usd', 0):.3f} of GPU time while waiting (measured)")
    if state == "failed":
        return f"{head} - {pf.get('error', 'see /tmp/moni_pod_prefetch.log on the pod')}"
    est = pf.get("download_sec_est")
    tail = f" - estimate {est / 60:.0f} min, ~${pf.get('download_usd_est', 0):.3f} (assumed)" if est else ""
    return head + tail + "; check with `moni-pod prefetch-status --pod <id>`"
