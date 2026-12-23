---
description: Run a Modal app (`modal run <script>`) through moni-pod - GPU, expected time and cost shown first, you confirm, then it is recorded and counted against the session budget.
argument-hint: "<script.py[::function]> [gpu] [workload and count, or minutes] [-- script args]"
disable-model-invocation: true
---

The user typed `/moni-pod:modal-run`. A one-time approval token for this session was just issued by the moni_pod
hook. It is tied to the first run whose approval summary (`--dry-run`) is shown, and works for that exact run only
(script path, script content, args, GPU, estimate inputs). Request: $ARGUMENTS

Run every command below exactly with this prefix (call it `MONI`):
`uv run --quiet --project "${CLAUDE_PLUGIN_ROOT}" moni-pod`
Session id: `${CLAUDE_SESSION_ID}`

Steps:

1. Work out the run from the request: the Modal app file (optionally `file.py::function`), the arguments for the
   script (they go after `--`), and for the estimate either `--workload <id> --count <N>` (ids: `MONI estimate`) or
   `--minutes <expected minutes>`. The GPU comes from the `gpu="..."` in the script; pass `--gpu <name>` (e.g. `L40S`,
   `A100-80GB`, `H100:2`) only if the script names several GPUs or none, or the user names one. If the script or the
   estimate input is missing or ambiguous, ask the user (AskUserQuestion). Do not invent a budget; the default comes
   from settings (`--budget` overrides).
   Never open, print or copy `~/.modal.toml`; moni-pod checks only that it exists.
2. Approval summary (read-only; it also ties the approval to this run):
   `MONI modal-run <script> --session "${CLAUDE_SESSION_ID}" <--gpu/--workload/--count/--minutes> --dry-run [-- <script args>]`.
   Show the output to the user as is.
3. If it says `REFUSED` or `NOT APPROVED`, explain the reasons and stop. Do not run `modal run` another way.
4. Ask the user to confirm with AskUserQuestion, quoting the GPU, the expected time and the **expected cost**, and
   any `Note:` lines (no `timeout=` in the script, long `scaledown_window`). Proceed only on an explicit yes.
5. Run: the same command **without** `--dry-run`, nothing else changed (a changed script, argument or GPU is refused).
   The output of `modal run` streams through; the dashboard URL's workspace name is masked. Report the final
   `MODAL RUN ...` line (status, app id, exit code). If it says `NOT RUN`, report the reason and stop.
6. Tell the user: the containers stop by themselves; the run is in `/moni-pod:gpu-status`; the billed amount comes
   from `MONI reconcile` a few minutes after the run, and stays "provisional" until a later reconcile sees the same
   figure (or a day has passed). Ctrl+C during the run stops the Modal app; moni-pod records it as interrupted.

Never run `modal run/deploy/serve/shell` yourself for this request; that path asks the user separately and is not
recorded by moni-pod.
