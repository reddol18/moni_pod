---
description: RunPod or Modal for a usage plan (what, how many, how often, by when) - recommended backend and GPU, expected $ and wall time on each side, the break-even count where the winner flips, short reasons, every number tagged measured or assumed. Read-only, no approval needed.
when_to_use: Before starting any GPU work when there is a usage plan - "make 37 pixel-art images", "6 music tracks every week", "500 images by tonight", "RunPod or Modal for this?", "is it worth keeping the model on a volume?". Run this and propose the result to the user before anything is started.
argument-hint: "[workload] [count] [runs per month] [deadline min] [script.py] [model cached: runpod|modal|both]"
---

Read-only backend advice for a usage plan. Request: $ARGUMENTS

When you have a usage plan - what to generate (the workload), how many per run, how often, by when - run this and
**propose the result to the user before starting anything**. Starting still needs the user's approval: they type
`/moni-pod:gpu-start` (RunPod) or `/moni-pod:modal-run` (Modal). `advise` itself starts nothing, needs no approval
and sends nothing to Modal.

Run `uv run --quiet --project "${CLAUDE_PLUGIN_ROOT}" moni-pod advise --workload <id> --count <N>` with, as the plan
says:
- `--runs-per-month <M>`: also compares the monthly cost with storage (RunPod network volume vs re-download; a Modal
  Volume is free up to 1 TiB) and shows the Modal credit setting (moni-pod cannot read how much credit is left);
- `--deadline-min <T>`: drops options whose wall time for one run is longer, and says why;
- `--script <app.py>`: the Modal app the run would use; its `scaledown_window` and `timeout` are read by a text scan
  (never imported);
- `--model-cached runpod|modal|both|none` (default none): the model is already on a RunPod network volume / a Modal
  Volume, so that side has no download. Do not assume this yourself - ask the user or use what you know from earlier
  runs; the output prints a hint when `modal` would change the result;
- `--idle-min <minutes>`: how long a RunPod pod stays up after the work until it is stopped (default 5, assumed);
- `--json`. Workload ids: `moni-pod estimate` without `--workload` lists them.

Which backends are usable is checked by existence only: RunPod = moni-pod finds the API key (never shown); Modal = the
`modal` CLI is installed and `~/.modal.toml` exists or `MODAL_TOKEN_ID` is set (the file is never read). With only
one usable, the advice stays within it and says that no cross-backend comparison was made; with neither, it says what
is missing - tell the user, do not try to fix credentials yourself.

Show the user: the recommendation, both sides' $ and wall time, the break-even N, the reasons, and the hint and notes.
Say that `A` figures are assumptions and `M` figures are measured on the user's own runs; `>=` means a lower bound.
When the cheapest option rests on an assumed speed, the output also shows the cheapest option with a measured speed -
mention it. Do not read the RunPod API key or the Modal token file, and do not call the RunPod API, `runpodctl`, the
RunPod MCP tools or `modal` directly for this.
