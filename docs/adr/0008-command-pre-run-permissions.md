# ADR-0008 — Permissions for the commands' `!` pre-run status line

- Status: accepted (user asked to fix the open bugs in order, 2026-11-21)
- Trigger: https://github.com/reddol18/moni_pod/issues/5 — `/moni-pod:gpu-stop` aborted before running, twice; a pod
  that could not be stopped kept billing until its TTL (~$0.95 extra)

## Context

`gpu-status`, `gpu-stop` and `gpu-extend` start with a `!` line that runs `moni-pod status` while the command renders.
Per the Claude Code skills docs (https://code.claude.com/docs/en/skills.md, "Permission checks on injected
commands"), injected commands never prompt: outside auto mode, anything other than "allow" aborts the whole command
with `Shell command permission check failed for pattern "..."`. The commands declared no `allowed-tools`.

Reproduced headless on Windows 10 (Claude Code 2.1.330, `claude -p ... --permission-mode default`):

| frontmatter | result |
|---|---|
| none (as shipped) | abort: "Permission to use Bash has been denied" |
| `allowed-tools: Bash(uv run *)` | abort (same) |
| `shell: powershell`, no `allowed-tools` | abort: PowerShell part "requires approval" |
| `shell: powershell` + narrow Bash/PowerShell rules | renders, status shown |

Why `allowed-tools` alone was not enough: the `!` shell defaults to Bash whenever Git Bash is installed, and this
user's settings deny `Bash` outright (PowerShell-first after a Git Bash hang, CLAUDE.md §2). A deny rule beats
`allowed-tools`. Windows users who prefer PowerShell are likely to have the same deny.

## Decision

Each command with a `!` line gets:

```yaml
shell: powershell
allowed-tools: Bash(uv run --quiet --project * moni-pod status *) PowerShell(uv run --quiet --project * moni-pod status *)
```

- `shell: powershell` uses the PowerShell tool where it is on (Windows default); elsewhere the docs fall back to Bash,
  so macOS/Linux keep working. The command line is valid in both shells.
- The rules cover only the read-only `moni-pod status` call. The grant lasts the invoking turn, so it must not cover
  `start`/`stop`/`extend`/`quote`; a test checks that.

## Alternatives considered

- **Broad `Bash(uv run *)`**: would also pre-approve `moni-pod start` etc. for the turn; and it did not fix the deny case.
- **Drop the `!` line, have the agent run status as step 1**: no render-time check, but the agent's call then needs a
  prompt in every session and the command loses its "already fetched" listing. Kept as a fallback if the pre-run
  breaks again.
- **Move to `skills/<name>/SKILL.md`**: the docs' preferred format for new work, same frontmatter and same check. Not
  needed for this fix.

## Result

- 250 tests pass (`tests/test_commands.py`, 7 new: shell pinned, both rules match each `!` command, rules stay read-only).
- Real headless runs via `--plugin-dir`: `gpu-status`, `gpu-stop`, `gpu-extend` all render and show status.
- Version bumped to 0.1.1. Correction: during the fix it looked as if the installed plugin read a stale copy under
  `~/.claude/plugins/cache/moni-pod/moni-pod/<version>/`; it does not. This install reads the source folder directly
  (`claude plugin update` says so, and every pre-run showed `--project "<source folder>"`). The edits "not taking
  effect" were the Bash deny rule above. Users of a marketplace install get the fix with the new version.
