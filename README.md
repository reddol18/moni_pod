# moni-pod

[![CI](https://github.com/reddol18/moni_pod/actions/workflows/ci.yml/badge.svg)](https://github.com/reddol18/moni_pod/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![Platforms](https://img.shields.io/badge/tested-Linux%20%7C%20Windows%20%7C%20macOS-informational.svg)
[![Claude Code plugin](https://img.shields.io/badge/Claude%20Code-plugin-d97757.svg)](https://code.claude.com/docs/en/plugins)

**English** | [한국어](README.ko.md)

A Claude Code plugin that keeps an AI agent from running up a RunPod or Modal GPU bill.
On RunPod you start and stop pods yourself with explicit commands; every other path an agent could use to create
or start a pod is locked; and each pod stops itself when the agreed time runs out, even if your PC is off.
On Modal, runs started through `/moni-pod:modal-run` need your approval and are recorded in the ledger and the
session budget; the containers stop by themselves. When both are set up, `/moni-pod:gpu-advise` tells you which
one is cheaper for your plan.

```
/moni-pod:gpu-list 24           # which 24 GB+ GPUs are in stock, $/h, hours your balance covers
/moni-pod:gpu-estimate image-flux-dev-1024 10   # which in-stock GPU is cheapest per result, and how long you wait
/moni-pod:gpu-advise image-flux2-klein-4b-1024 37   # RunPod or Modal for this plan, and the count where that flips
/moni-pod:gpu-start 4090 2h     # quote -> you confirm -> pod starts with a 2 h auto-stop
/moni-pod:gpu-status            # running/stopped pods, TTL left, cost so far, disk still billing, SSH address
/moni-pod:gpu-extend pod-1 1h   # push back the auto-stop, extra cost confirmed first
/moni-pod:gpu-stop pod-1        # "results copied off?" -> stop or delete -> final cost vs billing
/moni-pod:modal-run app.py      # Modal: GPU, expected time and $ -> you confirm -> `modal run`, recorded and budgeted
```

## Why

Once an agent can create cloud GPUs from a conversation (RunPod's official Claude Code plugin does exactly
that), the cost is no longer in any single tool call. A pod-create call costs $0 when it runs. The money
builds up for **as long as the pod stays on**, and nothing in the loop owns that time.

| Existing tool | What it does | What it leaves open |
|---|---|---|
| [RunPod official Claude Code plugin](https://github.com/runpod/runpod-plugins-official) | Skills + hosted MCP: create/stop/delete pods, prices, spend | An agent can turn GPUs on by itself; nothing limits spend |
| [Runpod Idle Pod Monitor](https://github.com/runpod/Runpod-Idle-Pod-Monitor) | Stops a pod when CPU/GPU/memory use stays low | Looks at utilization only. A busy pod nobody needs keeps billing, and it has no budget or owner |
| Per-call agent budget guards | Block a tool call by the cost of that call | The create call costs $0, so a per-call guard cannot stop time-based spend |
| RunPod `stopAfter` | Was meant to stop a pod at a set time | Never fired and was removed ([runpod/runpodctl PR 330](https://github.com/runpod/runpodctl/pull/330)) |
| [aniket-desh/agents](https://github.com/aniket-desh/agents) | A personal RunPod + Claude Code setup with an allowance ledger and watchdog | Not a packaged plugin |

moni-pod covers the part those tools leave open: the **lifetime** of a pod an agent works with. You agree on
the start and the max cost, the spend is tracked while it runs, and you close it out yourself. It does not do
idle detection; use the official Idle Monitor for that.

## How it works

1. **You start and stop pods yourself.** `/gpu-start`, `/gpu-stop` and `/gpu-extend` cannot be invoked by the
   model. Typing one issues a one-time approval token, and the command shows a quote you confirm.
2. **Hooks lock everything else, and never decide anything themselves.** Create, start, update and delete calls through the RunPod
   MCP, `runpodctl` or raw REST/GraphQL in a shell are denied unless they carry that token. Every spending call
   also raises Claude Code's own permission prompt. This was verified in every permission mode, including
   `bypassPermissions` and `auto`.
3. **The last line of defense runs inside the pod.** The pod's entrypoint is wrapped with a timer, and the pod
   stops itself when the agreed time (TTL) runs out. It does not depend on your PC or Claude Code being alive.
   Default 2 h, cap 8 h, session budget $2; all of these can be changed in settings. The timer script is passed in
   an environment variable, not on the command line, so a clean-up like `pkill -f curl` inside the pod cannot kill it.
4. **Nothing is deleted automatically.** Deleting happens only in `/gpu-stop`, after you answer whether the results
   were copied off.
5. **Stopped does not mean free.** A stopped pod still pays for its disk; status, session start and the status line
   show how much and for how long.

Measured on real pods during development: the ledger estimate was within **0.4 %** of the actual charge
(7 pods, $0.1003 actual vs $0.1007 estimated). TTL self-stop, stop, delete, resume and in-place extend were each
tested on a live pod.

## Install

Requirements: [Claude Code](https://claude.com/claude-code), [uv](https://docs.astral.sh/uv/), Python 3.11+,
and a RunPod API key.

In Claude Code:

```
/plugin marketplace add reddol18/moni_pod
/plugin install moni-pod@moni-pod
```

Put the key where moni-pod can find it, for example `~/.moni_pod/.env`:

```
RUNPOD_API_KEY=your-key
```

Lookup order: the `RUNPOD_API_KEY` environment variable, then `.env` in the plugin folder,
`~/.moni_pod/.env`, the working directory, and the Claude project folder.

To update, run `claude plugin update moni-pod@moni-pod` in a terminal. A running session keeps
the command definitions it loaded at start, so run `/reload-plugins` afterwards (a restart is not needed). A slash
command added by the update, such as `/moni-pod:modal-run` in 0.3.0, does not show up until you do.

**Also on the RunPod side: keep Auto-Pay off.** With prepaid credit and Auto-Pay disabled, the most you can
lose is your balance. When the balance hits $0, RunPod stops your pods (pods without a network volume are
terminated). RunPod's spend limit (default $80/h) is shown in quotes and status for information only. You cannot
lower it ([RunPod billing docs](https://docs.runpod.io/accounts-billing/billing)).

### Optional

- **`/gpu-extend` needs non-interactive SSH**: a key without a passphrase, or one loaded in ssh-agent. Your local
  public key (`~/.ssh/id_ed25519.pub` and so on) is put on each pod; your RunPod account settings are not changed.
  Opt out with `--no-local-ssh-key`. On Windows, moni-pod uses the built-in OpenSSH (`C:\Windows\System32\OpenSSH\ssh.exe`);
  override with `MONI_POD_SSH`.
- **Status line** (plugins cannot set it; add it to `~/.claude/settings.json`):
  ```json
  { "statusLine": { "type": "command", "command": "uv run --quiet --project <plugin dir> moni-pod statusline", "refreshInterval": 60 } }
  ```
  Output example: `moni_pod: GPU 1 on $0.13/h, next stop 36m | 1 stopped $0.13/day (1 old!)`. It prints nothing when nothing is billing.
  The status line does not call RunPod; a pod past its auto-stop time shows as `1 past auto-stop (unverified)`.
- **Session warnings**: when a session ends, you get an OS notification (Windows toast, macOS, Linux `notify-send`).
  When the next session starts, moni-pod first checks your open pods with RunPod (read-only), records stops and
  deletions done elsewhere (TTL, web console), then lists running pods and stopped pods still paying for disk. A pod
  RunPod still reports as running after its auto-stop time is flagged as a failed TTL stop. If RunPod can't be reached,
  the list is marked "ledger only" and a pod past its auto-stop time is shown as "probably stopped, not verified" with
  its estimate stopped at that time. Both warnings only warn; neither stops or deletes anything.

## Modal

moni-pod also covers [Modal](https://modal.com) runs (serverless GPUs billed per second;
[ADR-0012](docs/adr/0012-modal-backend.md)). Requirements: the `modal` CLI on PATH and `modal setup` done by you in
your own terminal. moni-pod checks only that `~/.modal.toml` exists; it never reads, prints or copies it.

| What | RunPod | Modal |
|---|---|---|
| Prices and cost per result | `/moni-pod:gpu-list`, `/moni-pod:gpu-estimate` (live) | `--backend modal\|all` (static, dated table) |
| Which one for this plan | `/moni-pod:gpu-advise` (`moni-pod advise`, read-only) | same command |
| Start with your approval | `/moni-pod:gpu-start` (quote, single-use token) | `/moni-pod:modal-run` (summary, single-use token tied to that exact run) |
| Session budget | shared: RunPod pods + Modal runs | shared |
| Ledger and `/moni-pod:gpu-status` | pods | Modal runs (app id, GPU, time, estimate, billed $) |
| Billed figure | `moni-pod reconcile` (RunPod billing) | `moni-pod reconcile` (`modal billing report --json`) |
| Auto-stop | TTL watchdog in the pod | none needed: containers stop by themselves |
| Agent runs it directly | denied | `modal run/deploy/serve/shell` always asks you |

`/moni-pod:modal-run <script.py> [-- args]`: the agent shows an approval summary (`moni-pod modal-run ... --dry-run`)
with the GPU (from `gpu="..."` in the script or `--gpu`), the expected time and cost (from `--workload`/`--count`
using Modal timings you measured, M, or assumed ones, A; or `--minutes`) and the session budget left. The summary ties
your single-use approval to that run: a different script, edited script content, other arguments or another GPU is
refused. After you confirm, moni-pod runs your own `modal run` and streams its output (the workspace name in the
dashboard URL is masked), records the app id, start, end and exit status (Ctrl+C is recorded as interrupted), and
counts the estimate against the session budget until `moni-pod reconcile` reads the billed amount. Modal's figure
keeps growing a little for a while after a run, so it is shown as provisional until a later reconcile sees the same
value (at least 1 h after the run) or 24 h have passed. The summary warns when the script has no `timeout=`
(Modal's 300 s default applies) or a `scaledown_window` over 60 s. Set Modal's workspace usage limit to $30 so nothing
is billed to your card.

The estimate uses the script's own `scaledown_window` and shows its `timeout` as the hard cap per function call
(GPU $/s × timeout × GPU count). Both are read from the script's text, never by importing it: a number, a constant in
the same file, or a constant of a module next to it (`kb.SCALEDOWN_SEC` from `klein_bench.py`). When a value cannot be
read, the summary says so and uses Modal's default (60 s scaledown). `moni-pod estimate --backend modal|all --script
<app.py>` does the same for Modal rows. If the script reads local files (a jobs list, prompts), pass each with
`--input <path>` (repeatable): its sha256 goes into the approval, so editing it after the summary voids the approval.
The summary lists those files by name and size only, never their contents, and warns when a script argument looks
like a local file that was not passed with `--input`.

**Which backend?** `moni-pod advise --workload <id> --count N [--runs-per-month M] [--deadline-min T] [--script
app.py] [--model-cached runpod|modal|both|none] [--json]` (`/moni-pod:gpu-advise`, read-only) recommends a backend and
GPU for a usage plan. Per side it shows the parts of one run and their M/A tags - RunPod: pod start, model download
(none with a network volume), dependency install + model load, N results, copying them off, and the idle time until
the pod is stopped (billed, `--idle-min`, default 5 min); Modal: container start, model download (none when the model
is already on a Modal Volume), model load, N results and the scaledown window (from `--script`) - then the total $ and
wall time, the count N where the cheaper side flips (searched from 1 to 10,000), and up to four short reasons. With
`--runs-per-month` it compares the month, storage included (network volume vs re-download; Modal Volumes are free up to
1 TiB) and shows your Modal credit setting (moni-pod cannot read how much is left). `--deadline-min` drops options
that take longer. Which backends are usable is checked by existence only: the RunPod key through moni-pod's own lookup
(never shown), the `modal` CLI and `~/.modal.toml` or `MODAL_TOKEN_ID` (never read); with one usable the advice says
it made no cross-backend comparison. The agent is told to propose the result before starting anything; starting still
needs `/moni-pod:gpu-start` or `/moni-pod:modal-run`.

## Limits

These are the known gaps. Each one was found during development and is written up in [`docs/adr/`](docs/adr) and
[`docs/reports/`](docs/reports).

- The lock matches the direct paths an agent normally uses: RunPod MCP, `runpodctl`, and REST/GraphQL in a shell
  command. It cannot see calls hidden in a script file, an SDK, another MCP client, or the web console. The in-pod
  TTL and your prepaid balance are the backstops.
- The lock blocks spending, not reading the key. An agent running as your OS user can read `.env`. moni-pod removes
  the reason to: `/moni-pod:gpu-list` answers stock and price questions without the key, `moni-pod status --json`
  gives a running pod's SSH host, port and user, and Claude is told both at session start. OS-level key isolation is
  not implemented ([ADR-0006](docs/adr/0006-stock-lookup-and-key-access.md), [ADR-0007](docs/adr/0007-ssh-info-in-status.md)).
- A shell redirect into `~/.moni_pod` can forge the approval token. The native permission prompt still guards every
  spending call ([ADR-0002](docs/adr/0002-lock-mechanism.md)).
- RunPod pods only. RunPod serverless endpoints and network volumes are not locked or tracked.
- Modal: only runs through `/moni-pod:modal-run` are recorded and budgeted. A `modal run` the agent starts itself asks
  you but is not recorded; `python my_job.py` that imports modal inside the file is not seen at all. moni-pod cannot
  enforce a timeout on Modal code. The Modal estimate is GPU only (Modal also bills CPU and memory); the billed figure
  from `reconcile` includes everything.
- Estimates use the price at creation, and community prices can drift. RunPod's billing history posts hours late,
  so `/gpu-status` uses the account balance and current spend rate as the live reference.
- The TTL counts from container start. Image pull time before that may be billed.
- Stock is RunPod's catalog level (NONE/LOW/MEDIUM/HIGH), not a reservation. NONE is refused before creating;
  LOW can still fail. If a COMMUNITY create fails, the SECURE price for the same spec is shown, and you choose
  whether to start it.
- Without a volume, everything on the pod is wiped when the TTL stops it. GPU pods get a 20 GB volume by default.
- Pods created before 0.1.1 keep the old timer form (script on the command line), which `pkill -f curl` can still kill.

## Changes

**0.3.2** (2026-12-23) — `moni-pod advise`: RunPod or Modal from a usage plan
([issue 21](https://github.com/reddol18/moni_pod/issues/21) part B):

- New read-only `moni-pod advise` and `/moni-pod:gpu-advise` (see "Modal" above): recommended backend and GPU, $ and
  wall time per side, break-even N, reasons, monthly cost with storage, deadline filter, `--model-cached`. When the
  cheapest option rests on an assumed speed, it also shows the cheapest one with a measured speed.
- Modal rows (also in `estimate` and `modal-run`) use the download time of the workload's own model measured on Modal
  when there is one, instead of the throughput pooled over every model: FLUX.2 klein 4B 62 s (A) → 27 s (M, #13).
- Check against billed runs (Modal L40S, klein 4B, the dogfood script, scaledown 2 s; GPU only): 8 images with the
  model on the Volume $0.0236 vs billed $0.0287 (provisional); 37 images $0.0596 not cached / $0.0448 cached vs billed
  $0.0627 (cold) / $0.0550 (warm).

**0.3.1** (2026-12-23) — Modal estimate from the script's own settings, input files in the approval
([issue 22](https://github.com/reddol18/moni_pod/issues/22)):

- `modal-run` and `estimate --backend modal|all --script <app.py>` read `scaledown_window=` and `timeout=` from the
  script's text (number, same-file constant, or a sibling module's constant; never imported). The estimate uses that
  scaledown instead of the 60 s default (or says it fell back to 60 s), and the summary shows the hard cap per call,
  GPU $/s × timeout. First gated run (8 images, L40S, scaledown 2 s): estimate $0.0861 → $0.0541; billed $0.0287
  (provisional). The remaining gap is mostly the assumed model download, which a model cached on a Modal Volume skips.
- `modal-run --input <path>` (repeatable): each file's sha256 is part of the approval; a change after `--dry-run`
  voids it. The summary shows name and size only. A script argument that is an existing local file not passed with
  `--input` gets a warning.
- Docs: run `/reload-plugins` after a plugin update; new slash commands appear only then.

**0.3.0** (2026-12-23) — Modal runs through moni-pod
([issue 21](https://github.com/reddol18/moni_pod/issues/21) part A, [issue 20](https://github.com/reddol18/moni_pod/issues/20)):

- `/moni-pod:modal-run` and `moni-pod modal-run <script.py[::fn]> [--gpu] [--workload --count | --minutes] [--budget]
  [--dry-run] [-- args]`: the same approval model as `/gpu-start` - an approval summary with GPU, expected time and $
  (M/A), a single-use token tied to that exact run (script path and content, args, GPU), a session budget shared with
  RunPod pods, then your own `modal run` streamed and recorded in the ledger (app id, GPU, start/end, estimate, exit
  status; interrupted runs marked). The workspace name is never stored and is masked in the output.
- `/moni-pod:gpu-status` lists Modal runs (this session and the last 7 days) and the session budget committed by
  RunPod and Modal together; the lock's budget-left figure includes Modal runs.
- `moni-pod reconcile [--backend runpod|modal|all]` fills in Modal's billed amount per app id from
  `modal billing report --json` (provisional until a later reconcile sees the same value >= 1 h after the run, or
  24 h have passed). Without a RunPod key it still reconciles Modal.
- The lock: `moni-pod modal-run` without a valid approval is denied and with one raises the permission prompt (like
  `moni-pod start`); a raw agent `modal run/deploy/serve/shell` still always asks; the token-file rules are unchanged.
- Not built: start/stop/extend/TTL for Modal (containers stop by themselves) and the backend advisor (issue 21 part B).

**0.2.4** (2026-12-23) — Modal account findings and a Modal benchmark
([issue 13](https://github.com/reddol18/moni_pod/issues/13)):

- `list --backend modal` and the Modal note of `estimate --backend modal|all` state that Modal's $30/month Starter
  credit needs a payment method (without one: $1/month, usage limit fixed at $1), that the default usage limit after
  adding a card is $42.50 and rises by itself after $10 of charges is paid, and recommend lowering it to $30 so
  nothing is billed to the card. New setting `modal_monthly_credit_usd` (default 30) for the `h on $X` column.
- Timings measured on Modal (GPU named like estimate's Modal rows, e.g. `Modal L40S`) are used by Modal rows only:
  seconds per result on that Modal GPU, and download/startup measured on Modal. RunPod rows ignore them.
- `dogfood/modal_klein4b/`: a Modal benchmark that repeats the dogfood #10 FLUX.2 [klein] 4B runs with identical
  settings and writes a `timing import` file. Each run needs the user's approval. *Run on 2026-12-23: 1.30 s per
  warm image on a Modal L40S vs 1.31 s on RunPod; results and the stage 2-3 decision in ADR-0012.*
- Modal price table re-checked 2026-12-23: B300, RTX PRO 6000 and T4 added (T4 is excluded for bf16 workloads);
  Modal notes mention that Volumes are free up to 1 TiB/month.
- Dogfood guide: "Modal first-time setup" (token by the user, payment method, usage limit $30, Hugging Face secret).

**0.2.3** (2026-12-14) — fixes [issue 19](https://github.com/reddol18/moni_pod/issues/19):

- `estimate` no longer recommends GPUs without bf16 for bf16 workloads (it picked a Tesla V100 for FLUX.2 [klein]).
  Workloads state their precision (`dtype`: bf16, fp16 or fp32, with a source; also settable in
  `~/.moni_pod/workloads.json`, default bf16). For a bf16 workload, Volta, Turing and Pascal GPUs (V100, T4, RTX 20xx,
  Quadro RTX, Tesla P-series) are excluded from the recommendation and the cheapest-option notes and shown with
  `no bf16 (Volta)` in the table and `--json`; a GPU no rule matches says `bf16 support unknown` and is not excluded.
  The architecture table cites the CUDA compute-capability feature table and AMD's ROCm precision-support page.

**0.2.2** (2026-12-14) — from the second dogfood session
([issue 10](https://github.com/reddol18/moni_pod/issues/10); fixes
[issue 17](https://github.com/reddol18/moni_pod/issues/17) and
[issue 18](https://github.com/reddol18/moni_pod/issues/18)):

- `estimate` counts the time to copy results off the pod (the pod bills meanwhile): N x MB per result / MB/s is
  added to the total time, total $ and `$/res N` (RunPod rows; `$/res w` unchanged), shown on a `Retrieve:` line,
  with a note when it is 25% or more of the total. Workloads carry an assumed output size per result (1.5 MB per
  1024 px PNG and 21 MB per 120 s WAV, measured in dogfood #10 and #9); the default speed is 0.56 MB/s (scp,
  measured once in #10). New timing phase `retrieve` with `--mb` (`timing add`, and `mb` in `timing import`);
  measured MB/s and MB per result replace the assumed ones (ADR-0013).
- `estimate` workload `image-flux2-klein-4b-1024` (FLUX.2 [klein] 4B, 1024px, 4 steps; not gated; >= 13 GB VRAM and a
  15.98 GB diffusers download, both cited; no published seconds per image, so "no data" until measured).
- Dogfood guide: check a LoRA on the first image before a batch, the FLUX.2 [klein] LoRA tensor filter (load only
  attention / feed-forward tensors), `pip freeze` into the run folder, pack outputs into one archive and copy
  compressed previews first, and time and record the copy.

**0.2.1** (2026-12-09) — follow-ups from the first dogfood session
([issue 9](https://github.com/reddol18/moni_pod/issues/9); fixes
[issue 14](https://github.com/reddol18/moni_pod/issues/14) and
[issue 15](https://github.com/reddol18/moni_pod/issues/15)):

- `moni-pod status` without `--session` marks this session's pods from `CLAUDE_CODE_SESSION_ID` (set by Claude Code
  in its shell tools), so `status --json` and the `/moni-pod:gpu-stop` list agree; the JSON shows the `session_id` used.
- The Modal lock looks only at what runs: Modal commands mentioned in quoted text, here-strings or heredocs
  (`gh issue comment --body @'...'@`, `git commit -m "..."`) are no longer denied or asked. Code passed to
  `python -c`, `bash -c`, `ssh host "..."` or piped into an interpreter is still checked; the RunPod rules are unchanged.
- `reconcile` / `stop` read billing over the pod's own lifetime in daily buckets (before: the last 31 days only), and
  say "billing outside the lookup window" instead of "no charge" when RunPod's answer does not cover it.
  Records already closed are not reopened.
- `--hf-secret`: the pod also saves the token for SSH shells in `~/.cache/huggingface/token` (mode 600, never
  printed or logged; ADR-0010 decision 13).
- `estimate` speed table: RTX 3070, 3080, 3080 Ti, 3090, 3090 Ti, 4070 Ti, 4080, 5080, RTX A4000, A4500, V100 SXM2,
  H100 NVL, H200 NVL, B200, B300, each from an NVIDIA whitepaper or datasheet (cited in `assumptions.py`).
- Dogfood guide: test the script before the pod starts, load from the prefetch directory with `HF_HUB_OFFLINE=1`
  (stable-audio-3 example), copy MP3 listening copies instead of WAVs.

**0.2.0** (2026-12-09) — cost per result and model prefetch (not yet measured on a live pod; the dogfood sessions
[issue 9](https://github.com/reddol18/moni_pod/issues/9) and [issue 10](https://github.com/reddol18/moni_pod/issues/10)
will measure them, see [`docs/dogfood-guide.md`](docs/dogfood-guide.md)):

- `moni-pod estimate` / `/moni-pod:gpu-estimate` (read-only): for a workload (FLUX.1-dev image, Hunyuan3D-2 mesh,
  Wan2.1 14B video clip, MusicGen large track, Stable Audio Open sound effect, or your own in
  `~/.moni_pod/workloads.json`) and every in-stock GPU, shows seconds and $
  per result, time to the first result, total time and cost for N. It recommends the cheapest GPU for N (cold start
  included) that meets `--max-wait` and the budget (`--budget`, else the session budget, the same for RunPod and Modal
  rows; when nothing fits it names the cheapest option and the `--budget` it needs), and says when the cheapest GPU
  per hour is not the cheapest on that same basis. Interactive mode
  shows keep-warm cost vs cold start; `--sessions-per-month` compares re-downloading the model with a network volume.
  Every number is tagged measured (`M`, your runs via `moni-pod timing add`) or assumed (`A`, with its source)
  ([issue 7](https://github.com/reddol18/moni_pod/issues/7), [ADR-0011](docs/adr/0011-estimate-cost-per-result.md)).
- `moni-pod timing add|import|list` / `/moni-pod:gpu-timing`: record cold and warm generation, startup and download
  times; `import` reads a JSON Lines file with timing fields only (a line with any other key, such as a prompt,
  refuses the whole file).
- `/gpu-start ... --model <hf repo> --include "<patterns>" --hf-secret <RunPod secret name>`: the pod downloads the
  model in the background from its start, without touching the auto-stop. The quote shows the size, estimated download
  time and its billed cost next to a network volume's monthly cost; `moni-pod prefetch-status` records the measured
  download ([issue 8](https://github.com/reddol18/moni_pod/issues/8), [ADR-0010](docs/adr/0010-model-prefetch.md)).
- Modal, stage 0-1 ([issue 4](https://github.com/reddol18/moni_pod/issues/4), [ADR-0012](docs/adr/0012-modal-backend.md)):
  `moni-pod list --backend modal` shows a static, dated Modal GPU price table (no account needed);
  `moni-pod estimate --backend modal|all` adds Modal rows billed per second, checked against the same session budget.
  Modal is not startable from moni-pod yet. When an agent (or a subagent) runs `modal run/deploy/serve/shell` or inline
  Python that calls Modal, you are always asked first; deleting Modal volumes and reading or writing the Modal token
  file (`~/.modal.toml`) are blocked. moni-pod cannot enforce a timeout on Modal code an agent writes, and does not see `python my_job.py` that
  imports modal inside the file: set a Modal workspace spend budget equal to your moni-pod session budget.

**0.1.1** (2026-11-21) — fixes from real use, each verified on a live pod or a live Claude Code run:

- `/gpu-stop`, `/gpu-status` and `/gpu-extend` failed before running on setups that deny the Bash tool (common on
  Windows with Git Bash installed). Their pre-run status call now runs in PowerShell where available and is
  pre-approved, read-only only ([issue 5](https://github.com/reddol18/moni_pod/issues/5), [ADR-0008](docs/adr/0008-command-pre-run-permissions.md)).
- A pod that had stopped itself was still shown as running, with an estimate growing for hours. Session start now
  checks with RunPod first ([issue 6](https://github.com/reddol18/moni_pod/issues/6), [ADR-0009](docs/adr/0009-session-start-sync.md)).
- `pkill -f curl` inside a pod killed the TTL timer. The timer script now comes from an environment variable
  ([issue 6](https://github.com/reddol18/moni_pod/issues/6)).
- Korean (non-ASCII) text in `/gpu-start` arguments broke the approval on Windows; a hook failure now says so instead
  of looking like a missing approval ([issue 2](https://github.com/reddol18/moni_pod/issues/2)).
- `moni-pod status --json` returned no SSH address because RunPod's pod list omits it; running pods with SSH are now
  read one by one ([issue 3](https://github.com/reddol18/moni_pod/issues/3)).

## Development

```
uv run pytest
```

Tests use a mock RunPod client; no test calls the real API. Design notes are in [`docs/PLAN.md`](docs/PLAN.md)
and [`docs/adr/`](docs/adr), and milestone reports with measurements are in [`docs/reports/`](docs/reports).
The plan, reports and task files are partly in Korean.

## License

[MIT](LICENSE)
