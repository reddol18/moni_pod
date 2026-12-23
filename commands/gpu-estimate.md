---
description: Pick a RunPod GPU by cost per result and wait time, not by hourly price - per in-stock GPU, seconds and $ per result, time to the first result, total time and cost for N results, every number tagged measured or assumed. Read-only, no approval needed.
when_to_use: Questions like "which GPU is cheapest for 10 FLUX images", "how long and how much for 5 Wan video clips", "is the cheaper GPU also cheaper per result", "should I keep the model on a network volume or download it each time", "how long should I keep the pod warm between requests".
argument-hint: "[workload] [count] [max wait s] [budget] [interactive|batch]"
---

Read-only GPU estimate for a generation workload. Request: $ARGUMENTS

When there is a usage plan (what, how many, how often, deadline) and the question is RunPod or Modal, run
`moni-pod advise` instead (Skill `moni-pod:gpu-advise`) and propose its result to the user before starting anything;
starting still needs the user's approval via `/moni-pod:gpu-start` or `/moni-pod:modal-run`.

Run `uv run --quiet --project "${CLAUDE_PLUGIN_ROOT}" moni-pod estimate` with, as the request asks:
- no `--workload` first if you do not know the workload id: it lists them (image `image-flux-dev-1024`,
  `image-flux2-klein-4b-1024`, video
  `video-wan21-i2v-14b-720p`, 3D `3d-hunyuan3d2`, music `music-musicgen-large`, sound effects
  `sfx-stable-audio-open`, plus the user's own);
- `--workload <id> --count <N>`; `--max-wait <seconds per result once the pod is warm>`; `--budget <USD for N>`
  (without it, moni-pod's session budget applies to every row, RunPod and Modal alike: rows over it are marked
  "over session budget" and not recommended; when nothing fits, the output names the cheapest option and the
  `--budget` it needs - tell the user, do not pick a budget yourself);
- `--mode interactive` (a few results, user waits for each: shows keep-warm vs cold-start cost and an idle stop
  suggestion) or `--mode batch` (default);
- `--sessions-per-month <M>` for re-download vs network volume; `--datacenter <id>` for stock in the data center a
  network volume would pin pods to; `--cloud SECURE|COMMUNITY`; `--json`;
- `--backend runpod|modal|all` (default runpod): `all` adds Modal rows to the same table, `modal` shows Modal only
  (no RunPod key needed). Modal rows use static, assumed prices, are billed per second for cold start + N results +
  a 60 s scaledown tail (no idle cost). A Modal run goes through moni-pod when the user types `/moni-pod:modal-run`.

Show the table to the user. Say which GPU is recommended and why, and point out the note when the cheapest GPU per
hour is not the cheapest for the N results (both compare total cost, cold start included). `$/res w` is the warm
cost of one result; `$/res N` is total / N with the cold start spread over the N results. Say clearly that `A` figures are assumptions (published or scaled numbers,
placeholders) and `M` figures are measured on the user's own runs; `>=` means the startup time is not known yet.
"no data" means no figure exists for that GPU - do not fill it in yourself.

After a real run, record measurements, which replace the assumptions (Skill `moni-pod:gpu-timing`):
`moni-pod timing add --phase generate|startup|download --seconds S --pod <id> --workload <id> [--results N] [--warm]`
or many at once with `moni-pod timing import <file.jsonl> --pod <id>`. Never record prompts or output content.

This command never starts a pod. To start one, the user types `/moni-pod:gpu-start`. Do not read the RunPod API key
or call the RunPod API, `runpodctl` or the RunPod MCP tools directly for this.
