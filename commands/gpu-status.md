---
description: Show RunPod pods - running/stopped, elapsed time, TTL left, estimated cost. Read-only.
disable-model-invocation: true
# Issue 5: the `!` pre-run below aborts the whole command unless a permission rule allows it.
# - shell: powershell -> runs via the PowerShell tool where it is on (Windows), else Bash. With Git Bash installed
#   the default is Bash, which many Windows setups deny outright (a deny rule beats allowed-tools).
# - allowed-tools pre-approves only the read-only status call, for this turn only.
shell: powershell
allowed-tools: Bash(uv run --quiet --project * moni-pod status *) PowerShell(uv run --quiet --project * moni-pod status *)
---

## moni_pod status (already fetched, read-only)

!`uv run --quiet --project "${CLAUDE_PLUGIN_ROOT}" moni-pod status --billing --session "${CLAUDE_SESSION_ID}"`

Show the status above to the user, in the user's language. Rules:

- Do not call any RunPod tool, `runpodctl`, or API to "fix" anything. This command is read-only.
- Lead with running pods and their TTL left. Point out every note line (TTL failed, over budget, sync pending, stopped-but-billing-disk).
- Remind the user that a stopped pod still costs disk money, and that the figures are estimates; RunPod billing is final and lags.
- A `prefetch:` line is a model download started at `/gpu-start`; its download time is billed GPU time, shown on its
  own. To refresh it, suggest `moni-pod prefetch-status --pod <id>` (read-only, over SSH).
- `Modal runs` lists runs made with `/moni-pod:modal-run` (this session `*`, plus recent ones). They count against the
  same session budget: the billed $ when known, else the approved estimate. `prov.` means the billed figure may still
  grow; suggest `moni-pod reconcile` (read-only) to refresh it. Modal containers stop by themselves - there is
  nothing to stop.
- If something needs action, tell the user which command to type (`/moni-pod:gpu-stop`, `/moni-pod:gpu-extend`); do not do it yourself.
