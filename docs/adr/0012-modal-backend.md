# ADR-0012 — Modal as a second GPU backend (planning)

- Status: **accepted (user decisions 2026-12-09); stage 0-1 to implement next** — see "User decisions", which
  override the proposal text below where they differ (notably Q4: `ask`, not deny). *2026-12-23: stage 0-1 built;
  after dogfood #13 the user accepted a minimal stage 2 and no stage 3 — see "Decision on stages 2-3".
  Revised the same day: Modal runs through moni-pod with approval tokens, ledger, budget and reconcile (0.3.0) — see
  "Revision (2026-12-23, user decision)".*
- Trigger: https://github.com/reddol18/moni_pod/issues/4 ("Proposal: support Modal as a GPU backend")
- Related: https://github.com/reddol18/moni_pod/issues/7 (cost per result; per-second serverless vs warm-pod idle cost)
- Sources (read 2026-12-09): https://modal.com/docs/guide/billing, https://modal.com/pricing,
  https://modal.com/docs/guide/cold-start, https://modal.com/docs/guide/timeouts, https://modal.com/docs/guide/sandbox.
  Anything not on those pages is marked **unverified** below.

## User decisions (2026-12-09)

1. **Direction**: same commands + a backend layer (`--backend modal`), as recommended (Q3).
2. **Scope**: start with stage 0 (read-only prices / Modal column in `estimate`, no account). Stage 1 (lock) is
   implemented together with it, in the form of decision 6.
3. **Plan**: unknown — the user has no Modal account and has never used Modal. Design for **Starter**: no billing
   report API, estimates only (Q2). Revisit when an account exists. Anything that needs a Modal token (stage 2+)
   waits for an account **and** the user's go.
4. **Budget** (open items 4/5): Modal runs count against the **same** moni-pod session budget
   (`session_budget_usd`, default $2) and the **same** TTL cap (8 h) as RunPod.
5. **Modal-side budget**: when an account is created, the Modal workspace spend budget should match these settings.
   moni-pod recommends this (README, `list --backend modal` note); it does not enforce or read it.
6. **Agent-run Modal is not hard-denied; it is always confirmed by the user, every time, including when a subagent
   runs it.** Covered commands: `modal run`, `modal deploy`, `modal serve`, `modal shell`, `modal launch` (if it
   exists), `python -m modal ...` with those verbs, and inline `python -c` / here-strings containing
   `Sandbox.create`, `.remote(`, `.map(`, `.spawn(` together with `import modal`. Design:
   - The PreToolUse hook (Bash/PowerShell) returns **`ask`** — Claude Code's own permission prompt, which the agent
     cannot answer. ADR-0002 (M4) showed `ask` reaches the prompt in every permission mode, including
     `bypassPermissions` and `auto`; the hooks docs say the same for auto mode: "a PreToolUse hook's `"ask"`
     normally sends the tool call to the permission prompt, and the classifier doesn't decide it"
     (https://code.claude.com/docs/en/hooks).
   - `permissionDecisionReason` (shown in the prompt, labelled `[plugin:moni-pod]`) states: the command; that
     **moni-pod cannot enforce a timeout/TTL on agent-written Modal code** (the limit is whatever the code sets,
     max 24 h per M6/M7); and the **session budget left** (`session_budget_usd` minus this session's committed spend
     from the ledger), computed by the hook, not taken from Claude's text.
   - No approval token is required or consumed; the prompt is the confirmation. **Recommendation: do not also
     require a `/moni-pod:...` command token.** The user's requirement is "always confirmed", which the prompt meets
     on every call; a token would make the user type a command before every agent run (and subagents cannot mint
     one), adding friction without adding a second human-only key beyond the prompt itself. Revisit if `ask` turns
     out not to reach the user from some agent type (see open items).
   - Each approved call is written to the ledger as an "agent-run Modal, cost not metered" entry, so `status` and
     the session-start message show that unmetered Modal work happened in this session.
   - In a `-p` run with no one to answer, the docs say Claude Code denies the call and Claude reads the reason
     ("When Claude Code denies the call in a `-p` run where no one can answer that prompt, Claude reads the reason in
     the tool result instead", https://code.claude.com/docs/en/hooks) — i.e. it fails closed.
   - **Subagents** — the hooks docs state: "Hooks from settings files, managed policy settings, and plugins also run
     inside subagents. When a subagent calls a tool, tool events such as `PreToolUse` and `PostToolUse` fire the same
     configured hooks as in the main conversation, and the input carries the `agent_id` and `agent_type` common input
     fields that identify the subagent." (https://code.claude.com/docs/en/hooks, read 2026-12-09). So the plugin's
     PreToolUse hook fires for subagent tool calls. **Not stated** in the docs: how an `ask` raised inside a subagent
     (especially a background subagent) is shown to the user, and what happens if nobody answers — **unverified**;
     test idea in open items. The reason text should include `agent_type` when present, so the user sees which agent
     asked.
   - Limit kept: `python my_job.py` where the file imports modal is **not seen** by text matching. The Modal-side
     workspace budget (decision 5) and Modal's own timeouts are the backstop.
   - Still **denied** (unchanged from Q4): `modal volume rm` / `delete` (results protection) and writes to the Modal
     token file. Still allowed without prompt: read-only and spend-reducing calls (`modal app list/stop/logs`,
     `modal volume get/ls`, `modal billing report`).

## Context

User feedback (2026-11-19): for GPU tests that do not need network isolation, Modal (serverless, monthly free
credit) is also worth using. moni-pod today is built around one RunPod object, the **pod**: it is created once,
runs until stopped, and keeps billing while it is on. Every guarantee (PLAN §2, ADR-0002/0003/0004/0009) assumes
that object.

Modal has no pod. Work runs as:

- **Functions** (`@app.function(gpu=...)`, called with `.remote()` / `.map()` / `.spawn()`, or started with
  `modal run` / `modal deploy` / `modal serve`). A container starts per call (or is reused while warm) and scales
  down after `scaledown_window`.
- **Sandboxes** (`modal.Sandbox.create(...)`): one container you start, `exec` into and terminate. This is the
  closest thing Modal has to a pod.

Facts used in this ADR (verified on the source pages above):

| # | Fact | Source |
|---|---|---|
| M1 | Billing is per second, "no minimum usage-time increments" | https://modal.com/docs/guide/billing |
| M2 | GPU $/s: A10 0.000275 (~$0.99/h), L4 0.000206 (~$0.74/h), L40S 0.000553 (~$1.99/h), A100 40GB 0.000608 (~$2.19/h), A100 80GB 0.000747 (~$2.69/h), H100 SXM5 0.001192 (~$4.29/h), H200 0.001386, B200 0.002081. *2026-12-23: unchanged; B300, RTX PRO 6000, T4 added (see "Price table refresh").* | https://modal.com/pricing |
| M3 | Plans: Starter "$30 / month free credits"; Team "$250 + compute", "$100 / month free credits". *2026-12-23: the $30 applies only with a payment method on file (M11 below).* | https://modal.com/pricing |
| M4 | "Containers boot in about one second", but global-scope code / `@modal.enter` (e.g. model load) can take seconds to minutes | https://modal.com/docs/guide/cold-start |
| M5 | `scaledown_window` "defaults to 60 seconds and can be set anywhere between two seconds and sixty minutes" | https://modal.com/docs/guide/cold-start |
| M6 | Function timeout: default 300 s, range 1 s to 24 h | https://modal.com/docs/guide/timeouts |
| M7 | Sandboxes: default max lifetime 5 min, `timeout` up to 24 h, `idle_timeout` supported; "billed on the greater of the resources you requested or the resources actually used" | https://modal.com/docs/guide/sandbox |
| M8 | Billing reports API (`modal.billing.workspace_billing_report`, CLI `modal billing report`) only on Team and Enterprise; amounts are **before credits** | https://modal.com/docs/guide/billing |
| M9 | "Modal supports both Workspace-level and Environment-level spend budgets"; workspace budget on Starter and Team, environment budgets Team and up | https://modal.com/docs/guide/billing |
| M10 | `modal shell` billing is **not documented** (unverified) | — |

RunPod SECURE prices for comparison (`moni-pod list`, 2026-12-03): A40 $0.59/h, RTX A6000 $0.69/h, L4 $0.69/h,
L40S $1.09/h, A100-SXM4-80GB $2.19/h, H100 PCIe $2.89/h, H100 80GB HBM3 $4.39/h.

## Question 1 — which guarantees carry over

| moni-pod guarantee | Carries over? | How, for Modal | What Modal offers natively |
|---|---|---|---|
| **User-minted single-use approval token + native `ask` prompt** (ADR-0002) | **Yes, unchanged**, but only for paths that go through `moni-pod` CLI | `UserPromptExpansion` mints the token on a user-typed command; PreToolUse `ask` on `moni-pod start --backend modal ...`. The quote in the prompt is computed from M2 × requested max time. | Nothing equivalent. Modal has no per-run approval. |
| **TTL self-stop inside the pod** (ADR-0003/0004) | **Replaced by a native, server-side limit — stronger than ours.** | moni-pod sets the limit itself when it creates the run: Sandbox `timeout = TTL` (cap 8 h, below Modal's 24 h, M7) and an `idle_timeout`; for a function run through moni-pod, `timeout` (M6). No watchdog script, no `pkill` risk (issue 6), works when this PC is off. | Function `timeout` (default 300 s, max 24 h), Sandbox `timeout` / `idle_timeout`, `scaledown_window` (2 s–60 min). **Gap:** for code the agent writes and runs itself (`modal run`, `.remote()`), the timeout is whatever is in that code; moni-pod cannot enforce its cap there. |
| **Session budget + ledger** (PLAN §7, ADR-0004) | **Partly.** | Ledger records backend `modal`, sandbox/app id, GPU, $/s at start, requested timeout, start/end. Quote = $/s × timeout (× max containers for functions). Budget check as today. Spend so far = estimate only (see Q2). | **Workspace spend budget** (Starter and Team, M9) and environment budgets (Team+). These are account-side and survive everything moni-pod cannot see; recommend the user sets one (Q3). What Modal does when the budget is hit is **unverified** — open item. |
| **PreToolUse lock hook** (ADR-0002) | **Yes, extended, and weaker.** | New deny patterns (Q4). On RunPod the spend starts from a few well-known calls; on Modal **any Python that imports `modal` can spend**, so text matching covers far less. | None on the agent side. |
| **Never auto-delete unretrieved results** (PLAN §2.4) | **Does not carry over by itself — the timeout itself deletes.** When a Sandbox or function container ends (timeout, idle, scale-down), its filesystem is gone. There is no "stopped but disk kept" state. | moni-pod's own runs mount a Modal Volume for outputs by default and the quote says "files outside /<volume> are lost at TTL". moni-pod never deletes Volumes; the lock denies volume delete (Q4). | Modal Volumes persist across containers. Volume storage pricing was **not verified** — open item. |
| **"Stopped is not free"** (PLAN §2.5) | **Carries over, different items.** A finished sandbox costs nothing. What still bills: warm containers during `scaledown_window` (up to 60 min, M5), deployed apps kept warm (`min_containers`, **unverified name/behaviour, check docs**), and Volume storage (**unverified**). | `status` lists, per backend, "still billing without doing work": deployed apps and their warm settings, live sandboxes. Needs a Modal token (read-only). | `modal app list` / `modal app stop` (stop is allowed, it only reduces spend). |

Summary: the two-key gate and the ledger carry over as is; the in-pod TTL is replaced by Modal's server-side
timeouts (better); "never delete results" turns into "outputs must go to a Volume"; the lock covers much less.

## Question 2 — how cost and spend are read

1. **Prices**: Modal publishes prices on https://modal.com/pricing. Whether there is a price API is **unverified**.
   Proposed: a static table in the code with the source URL and date, tagged `assumed` (same tagging as issue #7),
   shown with its date in `list`. GPU only: Modal also bills CPU and memory per second as separate items, which this
   table leaves out — the quote says so.
2. **Spend estimate**: $/s × seconds (M1). For sandboxes, use the requested resources (M7: billed on the greater of
   requested and used). For functions add one `scaledown_window` per idle-gap (the warm tail bills, M5).
3. **Actual spend**:
   - Team/Enterprise: `modal billing report` / `workspace_billing_report` (M8). Shown as "billed, before credits".
     How soon a run shows up there is **unverified** (RunPod's billing posts hours late).
   - Starter: **no billing API** (M8). moni-pod shows its own estimate only, labelled `estimate (Modal billing not
     readable on Starter)`, and points to the Modal dashboard.
4. **Free credit**: moni-pod cannot read the remaining credit on any plan (reports are before credits, M8).
   Show it as text from M3 ("Starter: $30/month free credit, per modal.com/pricing") plus a user setting
   `modal.monthly_credit_usd` against which moni-pod subtracts **its own** estimates for this month, labelled as an
   estimate that excludes runs moni-pod did not see. Example, GPU only (M2): $30 ≈ 40 h of L4, ≈ 15 h of L40S,
   ≈ 7 h of H100.

## Question 3 — scope

**Recommendation: one backend layer behind the same commands (`--backend modal`), introduced read-only first.**

Reasons:
- The user-facing guarantees (two-key gate, quote, budget, ledger, status, session-start warnings) are the product;
  duplicating them in separate `/modal-*` commands doubles the gate surface that ADR-0002/0008 had to verify.
- `list` / `estimate` (issue #7) are more useful when RunPod and Modal appear in one table.
- A Modal **Sandbox** maps to `start` / `status` / `stop` well enough (create with timeout, see it, terminate).
- What does *not* map — arbitrary `modal run` / `modal deploy` of the user's own app — stays **out of the gated
  commands** in v1: it is locked (Q4), not wrapped. Wrapping it would give a quote moni-pod cannot enforce.

Separate commands (rejected for now): clearer that the model differs, but duplicates the gate, the ledger views
and the permissions work, and splits the cost comparison.

Phases (each needs user approval to start):

| Phase | What | Modal account/token? | Real spend? |
|---|---|---|---|
| 0 | `moni-pod list --backend modal` and the Modal column in `estimate` (#7): static price table (M2), per-result cost formula, free-credit hours. Read-only, mock tests. | **No** | No |
| 1 | Lock patterns for Modal (Q4), mock tests + headless deny check like ADR-0002 M4. | No (deny happens before Modal is called) | No |
| 2 | `status` reads live sandboxes / deployed apps; billing report if the plan allows. Modal token handled like the RunPod key (`.env`, never printed). | **Yes** (token) | No (read-only) |
| 3 | Gated `start/stop --backend modal` as Sandbox with timeout = TTL, idle_timeout, output Volume. One live check. | Yes | **Yes — user approval each time** (GPU, max time, quote shown first, e.g. L4 for 10 min ≈ $0.12 GPU only) |

**Minimal first step: phase 0.** It needs no account, cannot spend, and directly feeds issue #7.

### Relation to issue #7

Per-second billing changes the interactive-mode trade-off in #7. With p = $/h:

- Warm pod: cost = p_pod × wall time of the session (idle gaps included).
- Modal function: cost per result ≈ p_modal × (cold start + model load + generation + scaledown tail) (M1, M4, M5).
  Cold start + model load are workload measurements (`measured`/`assumed` in #7), not Modal constants.

Ignoring cold start, Modal is cheaper when the GPU is busy for less than p_pod / p_modal of the session's wall time:

| GPU | RunPod SECURE | Modal | Break-even busy share |
|---|---|---|---|
| L4 | $0.69/h | ~$0.74/h | ~93 % |
| L40S | $1.09/h | ~$1.99/h | ~55 % |
| A100 80GB | $2.19/h | ~$2.69/h | ~81 % |
| H100 (PCIe on RunPod / SXM5 on Modal) | $2.89/h | ~$4.29/h | ~67 % |
| H100 (80GB HBM3 on RunPod / SXM5 on Modal) | $4.39/h | ~$4.29/h | Modal cheaper per hour |

So for the "look at a result, then take the next step" loop in #7, Modal often wins despite a higher hourly price,
unless model load is long and repeated on every cold start. `estimate` should print this break-even next to the
pod idle cost. The numbers above are list prices only; they are not measurements.

## Question 4 — what the lock must newly block

> **Superseded in part by user decision 6:** the spending commands below get **`ask`** (always confirmed), not
> deny. Volume delete and token-file writes stay denied.

Proposed (before the decision): deny (PreToolUse on Bash/PowerShell), with the reason naming the gate command, as in ADR-0002:

- `modal run`, `modal deploy`, `modal serve` — start containers that bill.
- `modal shell` — starts a container; billing not documented (M10), treat as spending.
- `modal launch ...` (e.g. Jupyter/VS Code) — **unverified** that it exists in the current CLI; check `modal --help`.
- `python -m modal ...` with the verbs above.
- `python -c` / here-strings whose text contains `modal.Sandbox.create`, `.remote(`, `.map(`, `.spawn(` together
  with `import modal`.
- `modal volume rm` / `modal volume delete` (and similar) — protects unretrieved results (PLAN §2.4).
- Write/Edit to the Modal token file (location to verify) — same reason as `~/.moni_pod/tokens.json`.
- Allowed: `modal app list`, `modal app stop`, `modal app logs`, `modal volume get/ls`, `modal billing report` —
  read-only or spend-reducing.
- A Modal MCP server, if one exists, is **unverified**; if found, its mutating tools get a matcher like F1 in ADR-0002.

Hook `if` filter: add `*modal*` to the Bash/PowerShell filter (ADR-0002 performance decision). Cost: every shell
command containing "modal" (also unrelated ones, e.g. a frontend "modal dialog" grep) pays the ~359 ms hook start.

Limits of text matching (README "guard limits", stronger here than for RunPod):
- **`python my_job.py` where the file does `import modal` and calls `.remote()` is invisible to the hook.** On
  RunPod the agent rarely writes SDK code to create a pod; on Modal writing such code *is* the normal way to use it.
  So the lock catches the CLI paths only.
- Options considered for that gap: deny Write/Edit of files containing `@app.function(gpu=` or `Sandbox.create`
  (fragile, blocks legitimate editing, and is the hook judging code — against PLAN §2.2); or deny every
  `python <file>` when the file imports modal (the hook would have to read files; slow and easy to bypass).
  Neither is proposed.
- Therefore the real backstops for Modal are account-side: the **workspace spend budget** (M9) and the native
  function/sandbox timeouts (M6, M7). Phase 1 documents this and asks the user to set a budget.

## Decision (proposed)

> Accepted with changes — see "User decisions" at the top. Item 3's "locked, not wrapped" became "always confirmed
> with `ask`, not wrapped"; budget and TTL cap are shared with RunPod; design for Starter.

1. Add Modal as a backend behind the existing commands (`--backend modal`), not as separate commands.
2. Start with phase 0 (read-only list / estimate, static dated price table, no account); phases 1–3 each need a
   separate go-ahead; phase 3 spends money and needs approval per run.
3. moni-pod's Modal "pod" is a **Sandbox** with `timeout` = TTL (cap 8 h) and `idle_timeout`, outputs on a Volume.
   Arbitrary `modal run` / `deploy` / `serve` / `shell` are **locked, not wrapped**.
4. Spend: estimates from M2; billing report only on Team/Enterprise, shown as "before credits"; free credit shown as
   text plus a user-set monthly figure tracked against moni-pod's own estimates.
5. README states that on Modal the lock covers CLI paths only and that the workspace spend budget is the backstop.

## Alternatives

- **Separate `/modal-*` commands** — clearer separation, but duplicates the gate and splits cost comparison (Q3).
- **Wrap `modal run` in the gate** (token + `ask` before the agent's own `modal run`) — the quote would rest on a
  timeout in code moni-pod does not control; the prompt would show a number it cannot enforce. Possible later if
  the user wants it, with the quote marked "unenforced".
- **Use RunPod serverless instead of Modal** — also per-second, same account and key; ADR-0002 notes serverless
  endpoints are not locked today. Not what issue #4 asks; can be compared in #7's table later.
- **Do nothing; rely on Modal's workspace budget only** — no ledger, no comparison, no gate. Simplest; loses the
  "you agreed to this run" property.

## Consequences

- New backend layer in code (price source, quote, ledger fields, status), tests with a mocked Modal client.
- A second secret (Modal token) from phase 2 on, under CLAUDE.md rule 3.
- The guarantee on Modal is weaker than on RunPod for agent-written code; README must say so plainly.
- Hook filter gets broader (`*modal*`), with some latency on unrelated commands.

## Result (stage 0-1, 2026-12-09)

Built (no Modal account, nothing sent to Modal, no spend):

- **Stage 0.** `assumptions.MODAL_GPUS`: the M2 prices as assumed Figures (source modal.com/pricing, checked
  2026-12-09); VRAM only where a source states it (modal.com/docs/guide/gpu: L40S 48, A100-40GB/80GB, H200 141; A10 =
  "up to 96 GB" / 4; L4 and H100 from NVIDIA pages; B200 unknown). Speed: Modal GPU → existing TFLOPS entry (A100 →
  A100, H100 → H100 SXM, L40S, L4, H200); A10 and B200 → "no data". Starter credit $30 and `scaledown_window` 60 s
  as assumed Figures.
  - `moni-pod list --backend modal|all`: static table ($/s, $/h, VRAM, hours $30 covers), labelled static/assumed,
    no stock, no RunPod key needed for `modal`.
  - `moni-pod estimate --backend runpod|modal|all`: Modal rows billed per second for download + startup + N results +
    one `scaledown_window` (no idle cost), marked "not startable from moni-pod yet (stage 2+)". When `--budget` is not
    given, Modal rows over `session_budget_usd` are excluded (decision 4). RunPod rows are unchanged (their start gate
    checks the session budget at quote time). *Since 0.2.0 RunPod rows use the same session budget (ADR-0011 note).* Interactive mode on a Modal pick shows the scaledown tail instead of
    keep-warm cost; the network-volume comparison uses RunPod rows only.
- **Stage 1.** `lock.py`: `modal run|deploy|serve|shell|launch` (also `python -m modal`, `uv run modal`, `modal.exe`)
  and inline Python with `import modal`/`from modal` plus `Sandbox.create` / `.remote(` / `.map(` / `.spawn(` →
  `ask`, reason = the command + "moni-pod cannot enforce a timeout/TTL on agent-written Modal code; Modal runs count
  against the same session budget" + session budget left (ledger) + the subagent's `agent_type` when present.
  `modal volume rm|delete` and `modal token new|set` / shell writes to `~/.modal.toml` / Write|Edit of it → deny.
  `modal app list|stop|logs`, `modal billing report`, `modal volume ls|get`, `modal --help` → no output.
  A spending `moni-pod` call and Modal in one command: a deny wins; otherwise one `ask` naming both.
- **Hook filter** (`hooks/hooks.json`): no `*modal*` catch-all. Narrow `if` filters per shell: `*modal run*`,
  `*modal deploy*`, `*modal serve*`, `*modal shell*`, `*modal launch*`, `*modal volume*`, `*modal token*`,
  `*import modal*`, `*from modal*`, `*.modal.toml*`, `*modal.exe *`; plus `Write|Edit(~/.modal.toml)`. "modal dialog"
  greps and `modal app list` do not start the hook. Observed during development: the installed plugin's hook denied
  one of the developer's own PowerShell calls that mentioned the token file with a write — the filter reaches the hook.
- Tests: `tests/test_lock.py` (ask for 14 command shapes × Bash/PowerShell, budget-left text and its omission,
  subagent event with `agent_id`/`agent_type`, no carry-over between calls, deny cases, allow cases incl.
  `python my_job.py` as the documented gap, combined command, hooks.json filter coverage via fnmatch);
  `tests/test_estimate.py` (table sources, per-second hand values, session budget, `all` table, interactive, `list`
  without a key). Full suite 391 passed.
- Not done: the headless subagent `ask` test below (needs a `claude -p` run); a ledger entry per approved Modal call
  (needs a PostToolUse hook — PreToolUse cannot see the answer); whether `if` patterns with `*` match across the
  newlines of a here-string.
- *Note 2026-12-09 (0.2.0): reading `~/.modal.toml` is now denied too ("never read secrets", same as the RunPod key):
  any shell command naming the file except a bare existence check as the whole command (`Test-Path ~/.modal.toml`,
  `test -f`, `[ -e … ]`), and the Read tool (new `Read` matcher with `if: Read(~/.modal.toml)`; Grep events with that
  path are denied by `lock.py` too, but no hook filter routes Grep yet). Whether `Read(~/.modal.toml)` matches the
  Windows absolute path in a live session is not verified (same as the existing `Write|Edit(~/.modal.toml)` filters).*

## Account findings (2026-12-23, issue 13)

The user created a real Modal account (https://github.com/reddol18/moni_pod/issues/13). Seen in the dashboard, not
on modal.com/pricing:

| # | Finding |
|---|---|
| M11 | **The $30/month Starter credit (M3) applies only with a payment method on file.** Without one the credit is $1/month and Modal fixes the usage limit at $1. Adding a card makes a ~$0.50 authorization. |
| M12 | After adding a card the default workspace usage limit is **$42.50** ($30 credit + $12.50 billed to the card), and the dashboard says that after $10 of charges is paid the limit is raised automatically. The default limit is therefore above the credit and grows by itself. |

Consequences (0.2.4): M3 and the "h on $30" figure hold only with a card. `list --backend modal` and the Modal note of
`estimate --backend modal|all` say so and recommend **lowering the usage limit to $30** so nothing is billed to the
card (this is the workspace budget of decision 5 / M9; moni-pod still does not read or enforce it). A setting
`modal_monthly_credit_usd` (default 30; `~/.moni_pod/config.json`) sets the credit behind the `h on $X` column, e.g. 1
for an account without a card. The setup order is in `docs/dogfood-guide.md` ("Modal first-time setup").

Also in 0.2.4: timings measured on Modal are named by estimate's Modal row name (`Modal L40S`). Modal rows use
seconds per result measured on that Modal GPU first, and download/startup measured on Modal when there are any;
RunPod rows ignore Modal timings (a Modal container has no pip install in its startup). Benchmark:
`dogfood/modal_klein4b/` (no run yet: needs the user's approval). *Run on 2026-12-23 - results below.*

### Price table refresh (2026-12-23)

modal.com/pricing re-read on 2026-12-23 (GPU Tasks, per hour): B300 $8.99, B200 $7.49, H200 SXM $4.99, H100 SXM5
$4.29, RTX PRO 6000 $3.39, A100 80GB $2.69, A100 40GB $2.19, L40S $1.99, A10 $0.99, L4 $0.74, T4 $0.54. Existing rows
unchanged; `MODAL_CHECKED` = 2026-12-23. Added rows, `gpu=` strings from https://modal.com/docs/guide/gpu:

| Name | `gpu=` | $/s | VRAM (source) | Speed ref | bf16 |
|---|---|---|---|---|---|
| B300 | `"B300"` (needs CUDA 13.1+) | 0.002497 | 288 GB = "up to 2,304 GB GPU RAM" / 8 (Modal GPU guide) | `NVIDIA B300 SXM6 AC` | Blackwell |
| RTX PRO 6000 | `"RTX-PRO-6000"` | 0.000942 | 96 GB (NVIDIA RTX PRO 6000 Blackwell Server Edition page; Modal states none) | none (no dense BF16 figure in `GPU_TFLOPS`) → "no data" | Blackwell (new rule `rtx pro \d{4}`) |
| T4 | `"T4"` | 0.000150 | 16 GB (NVIDIA T4 page; Modal states none) | none | **no (Turing)** → excluded for bf16 workloads |

Other prices on the page: CPU $0.0473/core/h (min 0.125 core), memory $0.0080/GiB/h (still left out: GPU-only
rows); **Volumes $0.09/GiB/month with 1 TiB/month free** (answers the open "Volume storage pricing" item; now in
the `list --backend modal` and `estimate` Modal notes); egress $0.04/GiB (the plan includes some).

## Dogfood #13 results (2026-12-23)

Numbers only (dummy prompts; no prompts or outputs recorded). Issue: https://github.com/reddol18/moni_pod/issues/13

**Image** — FLUX.2 klein 4B + pixel-art LoRA, 1024 px, 4 steps, 37 images, `dogfood/modal_klein4b/`:

| | Modal L40S | RunPod |
|---|---|---|
| Warm, per image | 1.30 s (run 1) / 1.325 s (run 2) | L40S (#10-B) 1.31 s |
| First image | 2.06–2.08 s | — |
| Model download | 15.98 GB in 26.8 s | prefetch 62.6 s; plain 23.74 GB in 32.7 s (A40) |
| Startup | model load 23.1 s from a Volume | 7 s load + 58 s dependency install |
| Call to function entry | ~7 s | — |
| Run 2 local round trip | 98.6 s incl. 37 PNGs returned | — |
| Billed | run 1 (cold, image build + download) $0.0627; run 2 (warm, PNGs returned) $0.0550 | #10-B whole session $0.1499; #10-A (A40) $0.1599 |

**Audio** — Stable Audio 3.0 (pinned commit 4007b6f), `dogfood/modal_audio_sa3/`. Modal A10 vs RunPod A40 (#9):
Modal has no A40; A10 is the same GA102 family with fewer SMs.

| | Modal A10 | RunPod A40 (#9) |
|---|---|---|
| sfx, small model, 2–3 s, warm | 0.40 s | 0.33–0.41 s |
| music, medium model, 120 s, warm | 2.17–2.18 s | 1.71 s (Modal ~25 % slower) |
| audio-to-audio, 120 s | 3.13 s | 2.50–2.54 s |
| Model load | from Volume: small 8.5–8.7 s, medium 19.3–19.4 s (+ import ~5.4 s) | small 16.6–39.8 s, medium 30–75 s |
| Downloads | small 3.49 GB in 13.6 s, medium 10.44 GB in 41.6 s | — |
| Peak VRAM | small 2.28 GB, medium 9.35 GB | — |
| Billed | run 1 (cold) $0.0667; run 2 (warm + a2a + 23 WAVs returned) $0.0376 (may still grow) | #9 whole session (45 results) $0.6893 |

**Total Modal spend on 2026-12-23: ~$0.222** of the $30 credit.

Friction found:

1. Returning torch-typed values from the function broke deserialization on the local side. Fixed: the benches
   return plain JSON, also print one `MONI_RESULT_JSON` log line, and a `recover` step reads it from the logs.
2. Modal clients ≥ 1.7 and Image builder 2026.10 reject Python 3.10 images. The SA3 bench moved to Python 3.11 with
   the cp311 build of the same flash-attn 2.6.3 wheel.
3. The default name of Modal's Hugging Face secret template is `huggingface-secret`.
4. Without a card the credit is $1 (M11 above).
5. Containers stop by themselves (scaledown 2 s in the benches) and Volumes are free up to 1 TiB, so the
   pod-specific guards — TTL watchdog, terminate prompts, disk cost while stopped — matter much less on Modal.

Also seen: `modal billing report --json` returned per-app cost on this account, a few minutes after each run (M8 says
the report is Team/Enterprise only; it worked here — re-check if the plan changes).

## Decision on stages 2-3 (accepted by the user, 2026-12-23)

Replaces the phase 2-3 rows of the Question 3 table.

- **Build a minimal stage 2** (not implemented yet; separate task):
  - moni-pod records Modal runs in the ledger and counts them against the shared session budget, with the spend
    read from `modal billing report --json` (per-app cost, ~minutes of delay; read-only, already allowed by the lock).
  - The `ask` prompt on every agent-run `modal run` (decision 6) stays as is.
  - `estimate` recommends Modal for short or occasional jobs, where pod overhead (dependency install, download,
    idle) dominates, and RunPod for long batches, where its lower hourly price wins (#13: same warm speed on L40S,
    ~25 % slower on A10 vs A40, Modal $/h higher).
- **Do not build stage 3** (gated `start/stop --backend modal`, Sandbox with TTL). Reasons: Modal has no long-lived
  pod to forget — containers scale down by themselves after `scaledown_window`, nothing bills while stopped, and
  the model cache on a Volume is free up to 1 TiB — so the start/stop gate, TTL watchdog and terminate prompts
  that protect RunPod spend have little to protect here; the per-run `ask` plus the workspace usage limit (M12,
  lowered to $30) already cover the spending path.
- Alternatives considered: full stage 3 (more code and a second gate for little saved money); no stage 2 (Modal
  spend stays invisible to the session budget and `status`).

## Revision (2026-12-23, user decision)

Requested by the user after dogfood #13 (https://github.com/reddol18/moni_pod/issues/21 part A; it also covers
https://github.com/reddol18/moni_pod/issues/20). It revises the "Do not build stage 3" bullet above **in part**: Modal
runs that go through moni-pod with an approval token are added. The rest of that decision stands: there is still no
start/stop/extend/TTL for Modal, because containers stop by themselves. The history above is kept as it was. The
backend advisor (issue 21 part B, `advise`) comes later.

What changes against the earlier text:
- Decision 6 recommended no `/moni-pod:...` token for agent-run Modal. That still holds for a raw `modal run`
  (prompt only, unchanged). The new gated path is a separate, opt-in way to run a Modal app: the user types
  `/moni-pod:modal-run`, which mints the token, exactly like `/moni-pod:gpu-start`.
- "Arbitrary `modal run` ... locked, not wrapped" (Question 3, Decision item 3): `modal run` of a user script is now
  also wrappable. The quote rests on an estimate, not on an enforced limit, and says so (see "Alternatives": "wrap
  `modal run` in the gate ... with the quote marked unenforced").

Built in 0.3.0:
- **`moni-pod modal-run <script.py[::fn]> [--gpu] [--workload --count | --minutes] [--budget] [--dry-run] [-- args]`**
  and the user-only slash command `/moni-pod:modal-run` (`disable-model-invocation: true`).
  - GPU: `--gpu`, else a text scan of the script for one `gpu="..."` literal (several or none → refused, pass
    `--gpu`; `H100:2` counts GPUs). The script is never imported or run by moni-pod.
  - Expected time and $: estimate's Modal row for `--workload`/`--count` (Modal-measured timings first, M/A tags;
    lower bound when startup is unknown) plus one scaledown tail, or `--minutes` + tail; the larger if both. GPU only.
  - Session budget shared with RunPod pods (`start.session_committed` now adds this session's Modal runs: billed $ when
    known, else the approved estimate); refused when estimate + committed > budget; `--budget` overrides as for pods.
    The RunPod quote, resume, extend and the lock's "budget left" see Modal spend through the same function.
  - Checks by existence only: `modal` on PATH, `~/.modal.toml` exists (or `MODAL_TOKEN_ID` is set; value not read).
  - Warnings from the text scan: no `timeout=` (Modal's 300 s default applies), `scaledown_window` > 60 s (with the
    tail's $), `min_containers`/`keep_warm` > 0.
- **Approval token tied to one run.** Token kind `modal` (`guard.KINDS`), minted by the UserPromptExpansion hook for
  `moni-pod:modal-run`. The approval summary (`--dry-run`, read-only towards Modal) ties the newest unused token to a
  fingerprint of: absolute script path, `::function`, sha256 of the script content, args, GPU and count, workload,
  count, minutes, budget. The run consumes only a token with that fingerprint; a different script, edited content,
  other args or another GPU is refused, and a token tied to one run cannot be re-tied to another (the user types the
  command again). A refused summary ties nothing. Why tie at the summary and not at mint time: the slash command's
  free-text arguments are not a reliable spec; the summary is what the user sees and confirms.
- **Run.** The token is consumed, a ledger entry (status RUNNING) is written before anything starts, then the user's
  own `modal run <script> <args>` runs as a subprocess with its output streamed. The app id comes from the
  `https://modal.com/apps/<workspace>/<env>/ap-...` line; only `ap-...` is stored, and the workspace segment of Modal
  dashboard URLs is replaced by `<workspace>` in everything moni-pod echoes. At the end: `ended_at`, exit code and
  status DONE (exit 0), FAILED (non-zero) or INTERRUPTED (Ctrl+C; `modal run` gets the same Ctrl+C and stops its app,
  moni-pod waits up to 60 s, then terminates it). Args are stored with secret-looking option values redacted.
- **Ledger.** `ledger.json` gets a `modal_runs` list beside `pods` (`ledger.ModalRun`); pod writes keep it and Modal
  writes keep the pods. Modal runs are never PodRecords, so RunPod sync never touches them.
- **`status`** shows Modal runs (this session, plus the last 7 days, at most 10 others) after the pods, and
  "Session budget: $X of $Y committed (RunPod pods + Modal runs)" when the session is known.
- **`reconcile`** (`--backend runpod|modal|all`, default all; Modal works without a RunPod key): one
  `modal billing report --json --start <first UTC day> --end <day after the last>` for all Modal runs not final yet,
  `cost` (a string in the JSON) summed per `object_id` = app id (an app crossing UTC midnight has one row per day).
  Only ids and amounts are kept (`description`/`environment` dropped). **Provisional → final**: final when a later
  reconcile sees the same value and the run ended at least `STABLE_MIN_HOURS` = 1 h earlier, or when
  `FINAL_AFTER_HOURS` = 24 h have passed since the run ended. Why: on 2026-12-23 one app went $0.0640 → $0.0667
  minutes apart; the 1 h floor keeps two reconciles a minute apart from settling a figure that is still growing, and
  24 h bounds how long a run stays open. Live check (read-only, 2026-12-23, `--start 2026-12-22 --end 2026-12-24`):
  4 rows, `object_id`/`description`/`environment`/`interval_start`/`cost`; the parser gave ap-BNS8… $0.055040,
  ap-dQwF… $0.062716, ap-9vyH… $0.066738, ap-P2do… $0.037647.
- **Lock** (`lock.py`): `moni-pod modal-run` joins the spending CLI calls: no valid `modal` token → deny, with one →
  `ask` whose text is computed by the hook from the command (GPU, expected time and $, budget, and whether it matches
  the approved summary). `--dry-run` passes; a `--dry-run` or `--session` after `--` belongs to the script and does not
  count. A raw agent `modal run/deploy/serve/shell` still asks (unchanged); volume delete and the token-file rules are
  unchanged. The `modal run` that moni-pod starts is a child process, not an agent tool call, so PreToolUse never sees
  it. The hook filter `*moni-pod*` already routes the gated command; `UserPromptExpansion` matcher now
  `^moni-pod:(gpu-(start|stop|extend)|modal-run)$`.
- Not built: start/stop/extend/TTL for Modal; a ledger entry for raw agent `modal run` (needs PostToolUse);
  the advisor (issue 21 B).
- Not verified: a real gated run (the first one needs the user's approval: GPU, time and $ shown first);
  `billing_report()` itself against the live CLI (the parser was checked on the live JSON); that Ctrl+C in a Claude
  Code tool call reaches `modal run` the same way as in a terminal.

### Note (0.3.1, issue 22)

https://github.com/reddol18/moni_pod/issues/22, found in the first real gated run (8 images, Modal L40S, estimate
$0.0861 vs provisional billed $0.0287).
- **The script's own scaledown and timeout.** `modal_script.read_settings()` reads `scaledown_window=` (also the old
  `container_idle_timeout=`) and `timeout=` from the keywords of `.function(...)`, `.cls(...)` and
  `.with_options(...)` calls with `ast.parse` only — nothing is imported or executed. Accepted: number literals (and
  `+ - *` of them), module-level constants of the same file, and constants of a sibling `.py` in the same folder
  imported at module level (`import klein_bench as kb` → `kb.SCALEDOWN_SEC`; `from m import X`). Several functions →
  the largest value. If the file does not parse, number literals by regex. Not set → Modal's defaults (60 s, 300 s);
  set but unreadable → scaledown falls back to 60 s and the summary says so, the timeout cap is shown as unknown.
  `modal-run` uses the scaledown as the estimate's tail; `estimate --backend modal|all --script <app.py>` (new
  option) does the same for Modal rows. The summary's `Hard cap:` line is GPU $/s × timeout × GPU count, per function
  call (a script with several calls or `.map()` can bill that per call, plus the tail); a warning is added when the
  expected time exceeds the timeout. CPU and memory are still not estimated ("GPU only" note kept): the share needs
  Modal's CPU/memory prices and the container's reservation, which moni-pod does not have verified.
- **Check against reality** (read-only `--dry-run`, timings on this PC): klein 4B on L40S, `--count 8`: $0.0861
  (155.8 s) → $0.0541 (97.8 s); billed $0.0287 provisional. `--count 37`: $0.1073 (194 s) → $0.0752 (136 s); #13
  billed cold $0.0627, warm $0.0550. The remaining gap is mostly the assumed 62 s model download (A), which the real
  runs skipped or shortened (model already on the Modal Volume; measured 26.8 s when it was not); CPU/memory are on the
  other side of the scale. Not changed here.
- **`--input <path>`** (repeatable) on `modal-run`: sorted [absolute path, sha256] of each file joins the approval
  fingerprint, so a change after `--dry-run` is refused like an edited script. The bytes go into sha256 only; the
  summary, the `--json` output and the ledger carry the name and size, never the contents. A script argument (or the
  value of `key=value`) that is an existing local file not passed with `--input` gets a warning (secret-looking
  values are redacted before the check).
- Docs: `/reload-plugins` after a plugin update makes new slash commands appear (no restart).

### Note (0.3.2, issue 21 B: the advisor)

`moni-pod advise --workload --count [--runs-per-month] [--deadline-min] [--script] [--model-cached
runpod|modal|both|none] [--idle-min] [--json]` and the model-invocable `/moni-pod:gpu-advise` (read-only, no token).
- Usable backends by existence only: RunPod = `config.load_api_key()` finds a key (never printed); Modal = `modal` on
  PATH or in uv's tool bin/tool folder, and `~/.modal.toml` exists or `MODAL_TOKEN_ID` is set (never opened; a test
  asserts `open`/`Path.read_*` are not called on it). One usable → advice within it, "no cross-backend comparison".
- Per side, the cheapest option among estimate's rows that fit (VRAM, precision, a seconds-per-result figure), priced
  as one run: RunPod = estimate's row (download + startup + N × s/result + retrieval, unchanged) + pod start (7 s, A,
  M2 report) as wall time + an idle tail until the pod is stopped (`--idle-min`, default 5 min, A placeholder) as
  billed time; Modal = container start (7 s, A, #13 "call to function entry", counted as billed) + download + model
  load + N × s/result, billed + one scaledown (`--script` via modal_script, else 60 s A). Image build on the first run
  of a script and returning results are not counted (notes). `--model-cached` removes the download on that side
  (default none, with a one-line hint that `modal` can change the result).
- Break-even: N = 1..10,000 scanned with the same assumptions (deadline not applied); every flip is listed.
- Monthly: RunPod min(re-download every run, network volume + cached runs); Modal first run downloads to a Volume,
  later runs cached, storage $0 below 1 TiB; Modal credit = the `modal_monthly_credit_usd` setting, remaining credit
  not readable.
- When a side's cheapest option rests on an assumed (TFLOPS-scaled) speed, its cheapest option with a measured speed is
  shown too: the scaled figures pick small GPUs (RTX A4000/A4500/3070) that were never measured for these workloads.
- Gap fixed (found in #22): Modal rows now use downloads of the workload's own model measured on Modal; with the same
  size (±2 %) the time is tagged M. klein 4B: 62 s (A, pooled 0.257 GB/s) → 26.8 s (M). Also changes `estimate` and
  `modal-run` Modal rows; RunPod rows unchanged.
- Check (read-only, timings on this PC, 2026-12-23; GPU only): Modal L40S with the dogfood script (scaledown 2 s) —
  8 images cached $0.0236 vs billed $0.0287 (provisional); 37 not cached $0.0596 vs billed run 1 $0.0627, cached
  $0.0448 vs run 2 $0.0550. RunPod L40S SECURE 37 images by the same formula ≈ $0.17 vs #10-B session $0.1499.

## Open items (user decisions and checks)

User decisions: all six were decided on 2026-12-09 (see "User decisions" at the top). Still pending: Modal plan,
once an account exists.

Tests to add with stage 1 (no Modal account, no spend):
- **Subagent `ask` test (headless, like ADR-0002 M4)**: with the plugin loaded and a `--permission-prompt-tool`
  recorder, have (a) a foreground subagent and (b) a background subagent run `modal run x.py` (no Modal installed is
  fine — the hook fires before execution). Check that the hook input has `agent_id`/`agent_type`, that the prompt is
  raised for each call, and that an unanswered prompt ends in denial, not execution. Repeat in `bypassPermissions`
  and `auto`. Also check that two calls in a row raise two prompts (no "allow for session" carry-over from `ask`).
  *2026-12-09: not run - left for a manual check. User instruction: no Anthropic API use (no `claude -p`, no SDK);
  this and the discoverability check (does an agent pick `gpu-estimate` / `gpu-timing` over the key or the RunPod
  MCP) will be done later from an interactive Claude Code session, e.g. with subagents, after the plugin is updated.
  Also check there that `Read(~/.modal.toml)` reaches the hook.*
- Unit tests for the matcher: covered commands → `ask` with the three reason parts; `modal app stop` → no prompt;
  `modal volume rm` → deny; `python my_job.py` → not matched (documented limit).

Checks before the matching phase (no spend):
- What Modal does when a workspace budget is reached (stop running apps? block new ones?).
- Price API existence. *(CPU/memory prices and Volume storage pricing: answered 2026-12-23, see "Price table
  refresh".)*
- `modal shell` billing (M10); whether `modal launch` exists; Modal token file location; any Modal MCP server.
- `min_containers` / keep-warm parameter name and how it bills.
- Delay before a run appears in the billing report (Team). *(2026-12-23: a few minutes on this account.)*
