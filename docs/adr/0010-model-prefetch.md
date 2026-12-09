# ADR-0010 — Model prefetch at `/gpu-start`, beside the TTL watchdog

- Status: accepted for implementation (2026-12-09); live measurement pending (issue 10)
- Trigger: https://github.com/reddol18/moni_pod/issues/8 — every session on a fresh pod starts by downloading the
  model while the GPU bills; a network volume avoids that but bills every month

## Context

A large model (FLUX.1-dev ~34 GB in the diffusers layout, Wan2.1 I2V 14B ~82 GB) takes minutes to download, and the
GPU bills the whole time. The issue asks for: a model id and include patterns at `/gpu-start`, a background download
from pod start, fast transfer, a quote that compares the billed download with a network volume, the download recorded
in the ledger as its own line, the token never on a command line, and the TTL stop untouched.

## Decision

1. **Options**: `moni-pod quote|start --model <org/repo> [--include "p1,p2"] [--hf-secret <name>]`.
2. **Sizing before start (read-only)**: `GET https://huggingface.co/api/models/<repo>?blobs=true` lists every file
   with its size, without a token, also for gated repos (`gated` is in the answer). `--include` is applied with
   `fnmatch`, as Hugging Face's `allow_patterns` does. Refused when no file matches, when the repo cannot be read, or
   when the selected size does not fit the volume (or the container disk without a volume) with 5 % headroom; the
   message says which `--volume`/`--disk` to pass.
3. **Where**: `<volume mount>/models/<org>/<repo>` when the pod has a volume (kept across a TTL stop), else
   `/workspace/models/...` on the container disk.
4. **How the pod runs it**: the TTL wrapper (`ttl.WATCHDOG`) starts the watchdog subshell first, then, only if
   `MONI_POD_PREFETCH_SCRIPT` is set, `( eval "$MONI_POD_PREFETCH_SCRIPT" ) >> /tmp/moni_pod_prefetch.log 2>&1 &`,
   then `exec "$@"` as before. The download is a sibling background job: it can neither delay the watchdog (started
   first) nor keep the pod alive (the stop is an API call that stops the whole container).
5. **The in-pod script** (`prefetch.PREFETCH_SH`, `PREFETCH_PY`, both passed in env vars like the timer script,
   ADR-0009 side note) installs `huggingface_hub>=0.32` with `uv` if present, else `pip`, and calls
   `snapshot_download(repo_id, allow_patterns, local_dir)`. It writes a small status JSON next to the model:
   `state` installing → downloading → done | failed, epoch `started`, `download_started`, `finished`, `bytes`, a short
   `error`.
6. **Fast transfer**: `huggingface_hub` ≥ 0.32 installs `hf_xet` by itself; the env sets `HF_XET_HIGH_PERFORMANCE=1`.
   `HF_HUB_ENABLE_HF_TRANSFER` is deprecated and has no effect, so `hf_transfer` is not used
   (https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables,
   https://huggingface.co/docs/huggingface_hub/guides/download; latest release 2.6.0, 2026-12-04).
7. **Token**: `--hf-secret <name>` puts `HF_TOKEN={{ RUNPOD_SECRET_<name> }}` in the pod env. RunPod substitutes the
   secret when the pod boots (https://docs.runpod.io/pods/templates/secrets). moni_pod never reads, stores or prints the
   token; the ledger keeps the secret's name only. The name is restricted to letters, digits, `_` and `-`.
   **Not verified yet**: RunPod documents the reference for templates/pod env, not explicitly for a `POST /v2/pods`
   body; the quote says so, and issue 10 verifies it.
8. **Quote**: files and GB selected vs the whole repo, estimated download time at the download speed figure
   (measured median from `timings.json`, else an assumed placeholder of 0.1 GB/s), its cost at the pod's running
   rate, the network volume $/month for the same GB ($0.07/GB-month under 1 TB, $0.05 over,
   https://docs.runpod.io/pods/pricing) and the break-even sessions per month. Warnings: gated without `--hf-secret`;
   the secret reference not yet verified; download estimate longer than the TTL. The permission prompt text
   (`explain_spend`) adds the model, its size and the estimated billed download.
9. **Ledger**: `PodRecord.prefetch` holds model, include, selected GB, dir, status file, estimate and
   `state: requested`. `moni-pod prefetch-status --pod ID` (read-only on RunPod, SSH like `/gpu-extend`) reads the
   status JSON, records state, times (UTC), `install_sec`, `download_sec`, bytes and `download_usd` (download seconds
   × the pod's rate), and, once done, adds one measured `download` Timing (used by `estimate` and the next quote).
   `moni-pod status` shows it as its own `prefetch:` line under the pod.
10. **No network volume is created** by any of this.

11. **Several models (issue 12, 2026-12-09)**: `--model` is repeatable and also takes a comma list
    (`--model a/x --model b/y` = `--model a/x,b/y`; duplicates dropped). **One shared `--include` applies to every
    model** (fnmatch per model; a model where it matches nothing is refused, so a typo is never silent). Per-model
    `repo:patterns` was not added: the issue 9 case uses the same layout for both models, `:` and `,` already mean
    other things on the command line, and a per-model form can be added later without breaking this one.
    - Quote: each model's files, selected and repo GB, estimated minutes; the total; the disk check, download
      estimate, cost and network-volume comparison use the total; the gated warning is per model.
    - Env: **one model keeps the 0.2.0 format** (`MONI_POD_MODEL`, `MONI_POD_MODEL_DIR`, `MONI_POD_PREFETCH_STATUS`);
      several use `MONI_POD_MODELS`, one `repo|dir|status file` per line (repo ids are checked against
      `[A-Za-z0-9][\w.-]*(/[\w.-]+)?`, so `|` and quotes cannot appear). The same `PREFETCH_SH` handles both: it
      writes `queued` for every model, installs `huggingface_hub` once (pip) or per call (`uv run --with`, cached),
      then runs `PREFETCH_PY` for each model in turn. Each model has its own directory and status JSON, in the
      single-model format; its `started` is when its turn began, so its `download_sec` never includes an earlier
      model. A failed model does not stop the next; the script exits 1 if any failed.
    - TTL: unchanged. All models run inside the one background prefetch subshell started after the watchdog.
    - Ledger: `prefetch.models[]` (model, selected GB, dir, status file, estimate, state) beside the totals; a
      single-model record has no `models` key (0.2.0 records stay readable as they are).
    - `prefetch-status`: one SSH call reads every status file (separator lines), merges each model, and records
      **one `download` Timing per finished model** (`timing_recorded` per model, so never twice). The overall state
      is `done` when all are done, `failed` when none is pending and one failed, else the earliest pending state;
      totals count finished models only.
12. **Secret name check (issue 11, 2026-12-09)**: with `--hf-secret`, the quote lists the account's secret names
    read-only (`GET /v2/account/secrets`, https://docs.runpod.io/api-reference-v2/account/list-secrets; the value is
    write-only and never returned). `RunPodClient.list_secret_names()` keeps only `name` and drops every other field
    at once, so a value-like field could not leak even if one appeared. Missing name → refused, with the console path
    (https://www.console.runpod.io/user/secrets → Create Secret) and the names that do exist; a name that differs only
    in case → warning; lookup failure (network, a key without `secrets:read`) → warning, not refused. `moni-pod
    secrets` lists the names for agents (read-only; the lock hook does not match it).

13. **HF token in SSH shells (issue 15, 2026-12-09)**: dogfood #9 showed that the RunPod secret reference works
    (the gated prefetch succeeded) but `HF_TOKEN` lives only in the container's own environment (`/proc/1/environ`);
    SSH sessions do not inherit it, so a second model downloaded by hand got 401. Decision: when `HF_TOKEN` is set,
    `PREFETCH_SH` first writes it once to the login user's Hugging Face token file,
    `${HOME:-/root}/.cache/huggingface/token`, in a subshell with `umask 077` and then `chmod 600`. That is
    `$HF_HOME/token` with the default `HF_HOME` - the path `huggingface_hub` and the `hf` CLI read when `HF_TOKEN` is
    not set (https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables, `HF_TOKEN`,
    `HF_TOKEN_PATH`, `HF_HOME`). The default path is used on purpose: an `HF_HOME` set only in the container env is
    not seen by SSH shells either. Rules: the value goes through the shell builtin `printf` from the env (no process
    command line, no literal in any script); an existing token file is never overwritten (`left as is` in the log);
    the log line names the path only; the token is never in stdout, the prefetch log, the status JSON, the ledger or
    `moni-pod status`. The file lives on the container disk under `/root`, not on the `/workspace` volume, so it does
    not outlive the container disk.
    - Alternative rejected: an `export HF_TOKEN=$(... /proc/1/environ ...)` line in the root shell profile. It keeps
      the token off the disk, but puts it in every SSH shell's environment, where any `env`/`printenv`/`set` an agent
      runs while debugging prints it into the conversation. The token file is read only by Hugging Face code and has
      to be named on purpose to be shown.
    - Alternative rejected: `huggingface_hub.login(token=...)`: it validates over the network (a transient failure
      would skip the file) and prints status lines; the file format is just the token, so writing it is enough.
    - Limits: only users whose home is `$HOME` at container start (root on RunPod images) get it; an image that runs
      SSH as another user needs the same file in that user's home. A pod started without `--model` runs no prefetch,
      so it gets no file either (`--hf-secret` only takes effect together with `--model`). Tests (local `sh`, fake env token):
      file written with the token and mode 600 (mode checked on POSIX), the fake token in none of stdout, stderr or
      the status JSON; an existing token file left alone; no file without `HF_TOKEN`.

## Alternatives considered

- **Download in the original command / user's own setup**: the user does that today; it gives no size, estimate or
  record, and it starts only after the user's setup.
- **Start the download before the watchdog**: any failure or blocking in the download path would delay the auto-stop.
  Rejected.
- **`hf_transfer`**: deprecated in current `huggingface_hub`; Xet is the supported fast path.
- **Token in a plain env var passed by moni_pod**: moni_pod would have to read the token and it would sit in the pod
  spec. A RunPod secret keeps it out of moni_pod entirely.
- **Polling the status from the hook or status line**: needs SSH on every refresh; an explicit read-only command is
  enough.

## Result

- Tests (mock only): quote with model fits / refuses (volume, container disk) / include matches nothing / gated
  warning / secret reference only (no token value anywhere in the body) / bad secret name / download longer than TTL;
  ledger record at start; status merge with hand values; `prefetch-status` with a fake SSH (one Timing only, even
  when checked twice); status line; a real-`sh` run of the in-pod scripts with a fake `uv` and a fake
  `huggingface_hub` (status JSON, `allow_patterns`, `.cache` excluded from the size); a real-`sh` run where the TTL
  stop fires while a slow fake prefetch is still running and the original command still runs; the watchdog command
  line is unchanged (ADR-0009, `pkill -f`).
- `pkill -f`: the prefetch's own command line shows `uv run ... python3 -c "import os; exec(os.environ[...])"`, so
  `pkill -f python` inside a pod can kill the download (not the watchdog, whose command line is unchanged).
- Issues 11/12 tests (mock + local `sh`): secret present / missing (refused, how to create) / case-only / lookup
  failure (warning) / no value in CLI output, quote, ledger or any file under `~/.moni_pod` with a fake response that
  carries `value` fields / hook does not block `moni-pod secrets`; two-model quote (per-model sizes, total, disk
  check on the total, gated per model, env lines); a real-`sh` run downloading two models in order with their own
  status files; first model failing while the second still downloads; TTL stop firing while the second download
  runs; `prefetch-status` with one Timing per model and no duplicates; the single-model env unchanged.
- Still to do live (issue 10): plain download vs Xet high-performance + include filter on a 10 GB+ model; the secret
  reference in an API-created pod; TTL stop while the download runs.
