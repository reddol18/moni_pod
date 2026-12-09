# ADR-0011 — `moni-pod estimate`: cost per result and wait time, every figure tagged

- Status: accepted for implementation (2026-12-09); measured figures pending (issues 9, 10)
- Trigger: https://github.com/reddol18/moni_pod/issues/7 (and its comment on re-download vs network volume);
  cold vs warm split from https://github.com/reddol18/moni_pod/issues/10

## Context

`moni-pod list` ranks GPUs by $/h. For generation work the cost of one result is rate × (cold start + load +
generation), so a cheap-per-hour GPU can cost more per result and make the user wait longer. The issue asks for
workload profiles, a per-GPU table, a recommendation under a wait-time target and budget, learning from real runs,
an interactive vs batch mode, and (comment) re-download vs network volume with its break-even.

## Decision

1. **Read-only command** `moni-pod estimate --workload W --count N [--max-wait S] [--budget USD]
   [--cloud SECURE|COMMUNITY] [--mode interactive|batch] [--sessions-per-month M] [--datacenter ID] [--json]`;
   without `--workload` it lists workloads. Prices and stock come from `catalog.gpu_offers` (same path as `list`,
   moni_pod's own key handling); it never creates anything. Model-invocable command doc `commands/gpu-estimate.md`.
2. **Figures** (`assumptions.py`): every number not read live is a `Figure(value, tag, source)`, tag `measured`
   (`M`) or `assumed` (`A`). Assumed figures cite a URL; where nothing is published the source says
   "placeholder - to be measured (issue 10)".
   - Workloads: image `image-flux-dev-1024` (FLUX.1-dev bf16; 7.3 s on H100 from the PyTorch blog; min VRAM 40 GB
     assumed from the diffusers docs), 3D `3d-hunyuan3d2` (16 GB VRAM; no published time), video
     `video-wan21-i2v-14b-720p` (Wan2.1 README: A100 2715.5 s, H100 1491.6 s, single GPU with offload; 80 GB).
     Model sizes from the Hugging Face file listing (2026-12-09) with include patterns. No music workload: no published
     time or VRAM for MusicGen large / Stable Audio (issue 9 will measure; users can add one).
     *Note 2026-12-09 (0.2.0): audio workloads added for the issue 9 session - `music-musicgen-large` (13.72 GB,
     transformers layout, not gated; 16 GB VRAM from audiocraft's general "We recommend 16GB" line) and
     `sfx-stable-audio-open` (5.30 GB, diffusers layout, gated → `--hf-secret`; 16 GB VRAM placeholder). Both have no
     seconds per result ("no data", no recommendation) and VRAM sources say "placeholder - to be measured (issue 9)".*
   - User file `~/.moni_pod/workloads.json` adds workloads or replaces one by id.
   - Measured (`timings.json`, `moni-pod timing add`, `prefetch-status`) beats published for that GPU; warm runs are
     preferred over cold ones for s/result.
   - A GPU without a figure gets a **scaled** figure: reference seconds × reference TFLOPS / GPU TFLOPS (dense BF16,
     NVIDIA datasheets), from the known GPU with the nearest TFLOPS (measured references beat published). Tagged
     assumed with the scaling in the source. Crude on purpose: it ignores memory bandwidth and offload. A GPU missing
     from the TFLOPS table gets **"no data"** — never a guess. A workload with no time at all (Hunyuan3D-2) shows
     "no data" everywhere and no recommendation.
3. **Columns** per in-stock GPU and cloud: VRAM fit, s/result, $/result, first result (cold = download + startup +
   1 result), total time and total $ for N (download + startup + N × s/result). Unknown startup → times are shown as
   lower bounds (`>=`) and a note says how to record one.
4. **`--max-wait` = seconds the user waits per result once the pod is warm.** The cold start is shown separately
   (first-result column, interactive block). Reason: the cold start happens once per session and is the same for every
   GPU apart from load speed; mixing it into the per-result limit would exclude every GPU for a large model. GPUs over
   the limit stay in the table with the reason, and are excluded from the recommendation.
5. **Recommendation**: lowest total cost among rows that fit VRAM, have a figure, meet `--max-wait` and `--budget`.
   A note always compares the cheapest-per-hour GPU with the cheapest-per-result one and says "NOT the cheapest per
   result" when they differ.
   *Note 2026-12-09 (ADR-0012 Task A): the note now compares on the recommendation's own basis — total for N, cold
   start included (= `$/res N`) — not warm $/result, which had contradicted the recommendation.*
   *Note 2026-12-09 (0.2.0, user decision: RunPod and Modal share one session budget): without `--budget`, the
   session budget (`settings.session_budget_usd`) now applies to RunPod rows exactly as to Modal rows; rows over it
   are marked "over session budget $B ($X)" and not recommended. When the budget alone leaves nothing (rows fit, have
   a figure and meet `--max-wait`), no recommendation is printed; instead the cheapest option and the `--budget` it
   needs (rounded up to the cent, `>=` when startup is unknown) - also `cheapest_over_budget` / `budget_needed_usd` in
   `--json`. The estimate uses the whole session budget, not what is left of it (it has no session id); the start
   gate still checks what is left.*
6. **Interactive mode** (for the recommended GPU, else the cheapest known): keep-warm idle cost per hour vs cold-start
   time and cost. Both are billed at the same rate, so the **break-even idle gap equals the cold-start time**; the
   suggested idle stop is that time rounded up to minutes (set a short `--hours` TTL or stop the pod). Per-second
   serverless is mentioned only as a pointer to issue 4 (its ADR-0012 is separate).
7. **Storage vs re-download** (always when the workload has a model): re-download cost per session = rate × download
   time; per month = M × that; network volume = GB × $0.07/GB-month (https://docs.runpod.io/pods/pricing);
   break-even = volume ÷ per-session cost.
   **Deviation from the issue's formula**: the issue counts download + install/load time per session. We count the
   download only, because the model load (and dependency install, unless baked into the image) happens with a network
   volume too; only the download is saved by the volume.
8. **Data center**: `GET /v2/catalog/gpus` has no data-center filter. `--datacenter ID` reads
   `GET /v2/catalog/datacenters?include=GPU_AVAILABILITY` (`dataCenters[].gpuAvailability[]`,
   https://docs.runpod.io/api-reference-v2/catalog/list-data-centers.md) and keeps only GPUs in stock there, SECURE
   prices only (the case of a network volume, which pins pods to one data center).
9. **Timings store** `~/.moni_pod/timings.json`: phase download | startup | generate, seconds, GPU, workload, model,
   results, warm, GB, pod id, time, a short note. No prompt or output field exists; the command docs say not to put
   prompts in the note.
   *Note 2026-12-09 (0.2.0): `moni-pod timing import <file.jsonl> [--pod] [--gpu] [--workload]` for agents that time
   runs on the pod (helper snippet in `docs/dogfood-guide.md`, not shipped into pods). Allowed keys: phase, seconds,
   results, warm, workload, gpu, gb, model, note (≤ 120 chars); any other key or a wrong type refuses the **whole
   file** (all or nothing, so a fixed file can be imported again without duplicates, and a prompt or output path
   cannot be smuggled in). Refused content is not echoed. Model-invocable doc `commands/gpu-timing.md`.*

## Alternatives considered

- Ranking by $/h only (today's `list`): the problem the issue describes.
- Guessing figures for GPUs without data (e.g. by VRAM or price tier): would look precise and be wrong; "no data"
  plus scaled figures only where a TFLOPS figure exists is honest about what is known.
- `--max-wait` as time to the first result: excludes everything for 30-80 GB models on a fresh pod; kept the cold
  start visible instead.
- A live Hugging Face size lookup in `estimate`: an extra network call for a number that changes rarely; the quote of
  `/gpu-start --model` does the live lookup anyway.

## Result

- Tests (fake catalog): table hand values; cheapest per hour ≠ cheapest per result; `--max-wait` excludes GPUs
  (required by the issue); budget and VRAM exclusions; measured overrides assumed (warm preferred); measured startup
  and download speed; TFLOPS scaling from the nearest GPU; no-data GPUs and workloads; lower bounds without startup;
  user workloads file; break-even and interactive math with hand values (issue 8's 140 GB / 15 min / $0.69/h →
  $0.1725 per session, $9.80/month, 56.8 sessions); data-center stock filter; CLI JSON.
- Not done (needs live runs, issue 10): at least one workload measured on two GPU types.
