---
description: Record measured GPU timings (model download, startup, cold and warm generation per image/clip/track, copying results off the pod) so moni-pod estimate uses real numbers instead of assumptions, or list what was recorded. Numbers and ids only - never prompts or outputs. No approval needed, no RunPod call.
when_to_use: After generating on a RunPod pod - "record that one image took 42 s on an A40, warm", "save these generation times", "import the timings file from the pod", "what timings have we measured". Also after a session to compare predicted vs measured with moni-pod estimate.
argument-hint: "[add|import|list] [seconds] [gpu or pod id] [workload] [warm|cold]"
---

Record or list measured timings. Request: $ARGUMENTS

Run every command with the prefix `uv run --quiet --project "${CLAUDE_PLUGIN_ROOT}" moni-pod` (call it `MONI`).
These commands only write `~/.moni_pod/timings.json` through moni-pod itself; they never call RunPod.

What to record (each is one entry):
- **generate**: seconds for `--results N` results. The first result on a fresh pod (model just loaded) is **cold**;
  the following ones, with the pipeline already loaded, are **warm** (`--warm`). Record them separately.
- **startup**: dependency install + model load on a fresh pod, after the download, before the first result.
- **download**: recorded automatically by `MONI prefetch-status --pod <id>` once a `--model` prefetch is done.
  Only for a manual download: `--phase download --seconds S --gb G --model <org/repo>`.
- **retrieve**: seconds to copy the results off the pod to the user's machine (scp, runpodctl, an archive...),
  with their total size `--mb M` (required) and how many results they were `--results N`:
  `--phase retrieve --seconds 105 --mb 56 --results 37 --workload <id>`. `estimate` uses the median MB/s over all
  retrieves (any GPU) and, per workload, MB per result; the pod is billed while copying, so it counts in the total.

One entry:
`MONI timing add --phase generate --seconds 42 --pod <pod id> --workload <id> [--results N] [--warm] [--note "1024px 28 steps"]`
(`--pod` fills the GPU from the ledger; or `--gpu "<GPU type id>"`). Workload ids: `MONI estimate` without
`--workload` lists them (e.g. `image-flux-dev-1024`, `video-wan21-i2v-14b-720p`, `music-musicgen-large`,
`sfx-stable-audio-open`, `sfx-stable-audio-3-small`, `music-stable-audio-3-small`, `music-stable-audio-3-medium`).
An id that is not a known workload prints a WARNING with the closest known ids but is still recorded; add
`--strict` (to `add` or `import`) to refuse instead. If you see the warning for a typo, tell the user.

Many entries (e.g. a file the generation script wrote on the pod, copied back with scp):
`MONI timing import <file.jsonl> [--pod <pod id>] [--gpu "<GPU type id>"] [--workload <id>]`
- one JSON object per line with only these keys: `phase`, `seconds`, `results`, `warm`, `workload`, `gpu`, `gb`,
  `mb`, `model`, `note` (max 120 characters); missing `gpu`/`workload` come from the options (`--pod` → the pod's GPU);
- a line with any other key (a prompt, an output path) or a wrong type refuses the **whole file** and nothing is
  recorded; fix it and import again (no duplicates). It prints the counts per phase and cold/warm.

List: `MONI timing list [--json]`.

Then show the user what was recorded. To compare predicted vs measured, run
`MONI estimate --workload <id> --count <N>`: measured figures show as `M`, assumed ones as `A`.

Never put prompts, captions, file names of outputs or any generated content in a timing or its note: the note is
for settings only (resolution, steps, length). Do not edit `~/.moni_pod/timings.json` directly.
