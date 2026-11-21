# ADR-0009 — SessionStart syncs the ledger with RunPod before showing it

- Status: accepted (user chose "the more accurate way", 2026-11-21)
- Trigger: https://github.com/reddol18/moni_pod/issues/6 — a pod that stopped itself at its TTL (21:43Z) was shown
  13 h later as `RUNNING ... ~$16.65 so far`; RunPod had billed ~$2.31

## Context

The ledger learns about stops done outside our commands (TTL watchdog, console, `pod-action stop`) only when
`sync.py` runs, and only `moni-pod status` ran it. The SessionStart hook, the SessionEnd notification and the status
line read the ledger alone (M5 design: "no network, fast, works offline"), and `cost.estimate` runs an open run up
to `now`. So the most visible numbers were the least accurate ones.

Two options were offered: (a) keep the hook offline and only label RUNNING-past-deadline pods "not verified" with the
estimate capped at the deadline; (b) sync with RunPod in the hook. The user chose (b).

## Decision

1. `notify.refresh()` runs at SessionStart when the ledger has an open RUNNING/EXITED pod (else no network call). It
   calls `list_pods` and `sync.plan/apply` — the same facts-only reconciliation `status` does; no spending action.
   HTTP timeout 8 s, system-log read 3 s per changed pod, inside the hook's 30 s.
2. `summarize(..., verified)`:
   - verified, RUNNING before the deadline: as before.
   - verified, RUNNING past the deadline: `!!` warning "still RUNNING N min past its auto-stop time (TTL stop
     failed?)", real estimate, points to `/moni-pod:gpu-stop`.
   - not verified (no key, offline, error), RUNNING past the deadline: "probably stopped (not verified with RunPod)",
     estimate stops at the deadline; counted separately from running pods.
3. The message says whether it was checked (`checked with RunPod`, `... ledger updated - <changes>`, or
   `RunPod not checked/not reachable - ledger only`).
4. SessionEnd (5 s budget) and the status line (runs often) stay offline and use rule 2's "not verified" branch.

## Alternatives considered

- (a) offline label + cap only: no network in hooks, but a pod whose TTL stop failed would look "probably stopped"
  while it keeps billing — the worst case for this tool. With (b) that case becomes a loud warning.
- Sync in the status line too: it runs on every refresh; too many API calls and latency.

## Result

- 257 tests pass (8 new in `tests/test_notify.py`, using the issue's numbers: $2.18 capped vs $15.53 extrapolated).
- Real run against RunPod (read-only) with a temporary ledger holding a stale RUNNING record for a pod RunPod does not
  list: the hook marked it TERMINATED and showed nothing as running; it took ~1 s.

## Not covered here

The issue's side note — `pkill -f curl` inside the pod killed the TTL watchdog because its `sh -c` script text is on
the command line — needs a pod-creation change and a paid live check; tracked separately.
