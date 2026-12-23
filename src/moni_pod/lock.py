"""PreToolUse lock (ADR-0002). The hook does not judge spending; it only locks.

- Our CLI's spending calls (`moni-pod start|extend`, `moni-pod stop --action terminate`, and since 0.3.0
  `moni-pod modal-run` without `--dry-run`, token minted by /moni-pod:modal-run):
  no valid user-minted token → deny; with one → **ask** (key 2: Claude Code's own permission prompt,
  which M4 showed is raised in every permission mode incl. bypassPermissions and auto). The `modal run` that
  `moni-pod modal-run` starts is its own subprocess, not an agent tool call, so this hook never sees it.
- Every other create/start/restart/terminate path → deny: RunPod MCP tools, runpodctl, raw REST/GraphQL.
- Stopping is never blocked (it only lowers spend).
- Writes to ~/.moni_pod (ledger, tokens) by the agent → deny (no self-issued approvals).
- Modal (ADR-0012 decision 6): `modal run|deploy|serve|shell|launch` (also via `python -m modal`) and inline Python
  that imports modal and calls `Sandbox.create` / `.remote(` / `.map(` / `.spawn(` → **ask**, every time, also from
  subagents; `modal volume rm|delete`, writes to ~/.modal.toml (`modal token new|set` included) and any read of it
  (shell commands naming it other than a bare existence check, the Read tool) → deny; everything
  else (`modal app list|stop|logs`, `modal billing report`, `modal --help`) → no output.
  The Modal rules look only at text that runs (`executed_text`, issue 14): a `gh issue comment --body @'...'@` or
  `git commit -m "..."` that mentions `modal volume rm` is not a Modal call.
Text matching catches the direct paths an agent normally takes, not deliberate obfuscation (README limits).
"""

from __future__ import annotations

import re
import shlex
from typing import Callable

from . import guard

GATE = dict(guard.GATE_COMMAND)  # start/stop/extend + modal (issue 21 A: /moni-pod:modal-run)

MCP_RUNPOD = re.compile(r"^mcp__.*runpod.*__(?P<tool>[\w-]+)$", re.I)
MCP_DENY = {"create-pod", "delete-pod", "update-pod", "create-cluster", "update-cluster", "delete-cluster"}

RUNPODCTL = re.compile(
    r"\brunpodctl(?:\.exe)?\s+(?:pods?\s+)?(?P<verb>create|start|restart|reset|update|delete|remove|rm|terminate)\b", re.I)
READ_LOOKUP = re.compile(r"\brunpodctl(?:\.exe)?\s+(?:gpu|datacenter|dc|cpu)\s+list\b", re.I)
RUNPOD_HOST = re.compile(r"\b(?:api|rest)\.runpod\.(?:io|ai)\b", re.I)
REST_PODS = re.compile(r"/(?:v\d/)?pods\b", re.I)
MUTATING = re.compile(
    r"-X\s*['\"]?(?:POST|DELETE|PATCH)|--request\s+['\"]?(?:POST|DELETE|PATCH)|-Method\s+['\"]?(?:Post|Delete|Patch)"
    r"|--data\b|--post-data|\s-d\s|requests\.(?:post|delete|patch)|method\s*=\s*['\"](?:POST|DELETE|PATCH)"
    r"|\b(?:POST|DELETE|PATCH)\b", re.I)
SPEND_ACTION = re.compile(r"['\"]?action['\"]?\s*:\s*['\"]?(?:start|restart|terminate)", re.I)
STOP_ONLY = re.compile(r"['\"]?action['\"]?\s*:\s*['\"]?stop\b", re.I)
GQL_MUTATION = re.compile(
    r"pod(?:FindAndDeploy\w*|RentInterruptable|Resume|Terminate|EditJob|Reset|Restart)|deployCpuPod", re.I)
LEDGER_PATH = re.compile(r"\.moni_pod[\\/]", re.I)
WRITEISH = re.compile(r">|\b(?:rm|del|mv|cp|tee|sed\s+-i|Remove-Item|Set-Content|Add-Content|Out-File|Move-Item|"
                      r"Copy-Item|New-Item)\b", re.I)
OUR_CLI = re.compile(r"\bmoni-pod(?:\.exe)?\s+(?P<sub>start|stop|extend|modal-run)(?![\w-])(?P<rest>[^;&|]*)")

# ---- Modal (ADR-0012 stage 1, user decision 6) ------------------------------------------------
# Spending Modal CLI verbs, also as `python -m modal <verb>` / `uv run modal <verb>` (the text "modal <verb>" is there).
_MODAL = r"(?:^|(?<=[\s;&|(/\\\"'`]))modal(?:\.exe)?\s+"
MODAL_SPEND = re.compile(_MODAL + r"(?P<verb>run|deploy|serve|shell|launch)\b", re.I)
MODAL_PY_IMPORT = re.compile(r"\bimport\s+modal\b|\bfrom\s+modal\b")
MODAL_PY_SPEND = re.compile(r"Sandbox\.create\b|\.remote\(|\.map\(|\.spawn\(")
MODAL_VOLUME_DELETE = re.compile(_MODAL + r"volume\s+(?:rm|delete|del|remove)\b", re.I)
MODAL_TOKEN_CMD = re.compile(_MODAL + r"token\s+(?:new|set)\b", re.I)
MODAL_TOKEN_FILE = re.compile(r"\.modal\.toml\b", re.I)
MODAL_UNENFORCED = ("moni-pod cannot enforce a timeout/TTL on agent-written Modal code; "
                    "Modal runs count against the same session budget")


# ---- what actually runs (issue 14.2) ---------------------------------------------------------------
# The Modal patterns are matched against the command with inert text blanked out: quoted strings, PowerShell
# here-strings (@'...'@, @"..."@) and heredocs (<<EOF ... EOF) passed as arguments (`gh issue comment --body`,
# `git commit -m`, `--body-file - <<EOF`, `Set-Content x.md @'...'@`). Text is kept when it is executed:
# - the argument of -c / -Command / /c / -e (python -c, bash -c, pwsh -Command, cmd /c, node -e) or iex/eval;
# - every quoted string of a segment whose command is a shell or ssh (bash, sh, pwsh, powershell, cmd, wsl, ssh);
# - a here-string/heredoc fed to an interpreter (`@'...'@ | python -`, `python - <<EOF`, `ssh host bash <<EOF`);
# - a double-quoted string with $( ) (command substitution runs);
# - a quoted string without whitespace (a path or a single argument, e.g. "$HOME\.modal.toml") or a quoted path
#   that ends in .modal.toml.
# An unterminated quote keeps the rest of the line as is. The RunPod and ledger rules still see the raw command.
_EXEC_FLAG = re.compile(r"(?:^|[\s;&|(])(?:-c|-Command|--command|/c|/k|-e|-EncodedCommand)$|"
                        r"(?:^|[\s;&|(])(?:iex|Invoke-Expression|eval|exec)$", re.I)
_SHELL_SEGMENT = re.compile(r"^\s*(?:&\s*)?['\"]?(?:[\w.:~/\\-]*[/\\])?(?:ssh|bash|sh|zsh|dash|pwsh|powershell|cmd|wsl)"
                            r"(?:\.exe)?['\"]?(?:\s|$)", re.I)
_INTERP = re.compile(r"(?:^|[\s|&;(/\\])(?:python\d*(?:\.\d+)?|py|sh|bash|zsh|dash|pwsh|powershell|node|ssh|"
                     r"iex|Invoke-Expression)(?:\.exe)?(?:\s|$)", re.I)
_PIPE_INTERP = re.compile(r"^\s*\|\s*(?:&\s*)?(?:uv\s+run\s+)?(?:python\d*(?:\.\d+)?|py|sh|bash|zsh|pwsh|powershell|"
                          r"node|iex|Invoke-Expression|ssh)\b", re.I)
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\2")
_TOKEN_PATH = re.compile(r"^\s*(?:[A-Za-z]:|[~$%./\\])[^\n]*[\\/]\.modal\.toml\s*$", re.I)


def _segment(prefix: str) -> str:
    """The current simple command: text after the last newline or ; & | ( in what was emitted so far."""
    return re.split(r"[\n;&|(]", prefix)[-1]


def _keep_quoted(prefix: str, content: str, quote: str) -> bool:
    return bool(_EXEC_FLAG.search(prefix.rstrip()) or _SHELL_SEGMENT.match(_segment(prefix))
                or not re.search(r"\s", content) or _TOKEN_PATH.match(content)
                or (quote == '"' and "$(" in content))


def _close_quote(cmd: str, i: int) -> int:
    """Index of the quote closing the one at i, or -1. '' / "" inside count as escapes (PowerShell); in double
    quotes a backslash (sh) or backtick (PowerShell) escapes the next character."""
    q, j, n = cmd[i], i + 1, len(cmd)
    while j < n:
        ch = cmd[j]
        if q == '"' and ch in "\\`":
            j += 2
            continue
        if ch == q:
            if j + 1 < n and cmd[j + 1] == q:
                j += 2
                continue
            return j
        j += 1
    return -1


def executed_text(cmd: str) -> str:
    """The command with inert quoted / here-string / heredoc text replaced by empty quotes (see above)."""
    out: list[str] = []
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        # PowerShell here-string: @' or @" at the end of a line, closed by '@ / "@ at the start of a line.
        if c == "@" and i + 1 < n and cmd[i + 1] in "'\"" and re.match(r"[ \t]*\r?\n", cmd[i + 2:]):
            q = cmd[i + 1]
            m = re.compile(r"\n" + re.escape(q) + "@").search(cmd, i + 2)
            if m:
                prefix = "".join(out)
                after = cmd[m.end():].split("\n", 1)[0]
                keep = _EXEC_FLAG.search(prefix.rstrip()) or _PIPE_INTERP.match(after)
                out.append(cmd[i:m.end()] if keep else q + q)
                i = m.end()
                continue
        # heredoc: <<TAG / <<-TAG / <<'TAG' ... a line that is TAG
        if cmd.startswith("<<", i) and not cmd.startswith("<<<", i):
            m = _HEREDOC.match(cmd, i)
            nl = cmd.find("\n", m.end()) if m else -1
            if m and nl != -1:
                tag = re.escape(m.group(3))
                end = re.compile((r"^[ \t]*" if m.group(1) else "^") + tag + r"[ \t]*\r?$", re.M).search(cmd, nl + 1)
                stop = end.end() if end else n
                rest = cmd[m.end():nl]
                keep = _INTERP.search(_segment("".join(out))) or _PIPE_INTERP.match(rest)
                out.append(cmd[i:m.end()] + executed_text(rest) + "\n")
                out.append(cmd[nl + 1:stop] if keep else "")
                i = stop
                continue
        if c in "'\"":
            j = _close_quote(cmd, i)
            if j == -1:  # unbalanced (e.g. an apostrophe in a word): keep the rest as is
                out.append(cmd[i:])
                break
            content = cmd[i + 1:j]
            out.append(cmd[i:j + 1] if _keep_quoted("".join(out), content, c) else c + c)
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


LOOKUP_HINT = " For GPU, price or stock lookups use `moni-pod list` (/moni-pod:gpu-list) instead of the API key."


def deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": "moni_pod: " + reason + LOOKUP_HINT}}


def hint(text: str) -> dict:
    """No decision (the read goes ahead) - just steer Claude to the keyless lookup (task 0002)."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "moni_pod: " + text}}


def ask(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                   "permissionDecisionReason": "moni_pod: " + reason}}


def _split(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _opt(args: list[str], name: str) -> str | None:
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def check_mcp(tool: str, tool_input: dict) -> dict | None:
    m = MCP_RUNPOD.match(tool)
    if not m:
        return None
    name = m.group("tool").lower()
    if name in MCP_DENY:
        verb = "create" if name.startswith("create") else ("delete" if name.startswith("delete") else "change")
        return deny(f"{name} is locked. To {verb} a pod the user types {GATE['start'] if verb == 'create' else GATE['stop']}.")
    if name == "pod-action":
        action = str(((tool_input or {}).get("body") or {}).get("action", "")).lower()
        if action != "stop":
            return deny(f"pod-action '{action}' is locked (only stop is allowed). "
                        f"Start/resume: the user types {GATE['start']}; delete: {GATE['stop']}.")
    return None


def _deny_plain(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": "moni_pod: " + reason}}


def session_budget_left(session_id: str) -> float | None:
    """Session budget minus this session's committed spend (ledger, local file). None if it cannot be read."""
    if not session_id:
        return None
    try:
        from . import settings
        from .ledger import Ledger, utcnow
        from .start import session_committed
        led = Ledger()
        return settings.load().session_budget_usd - session_committed(led.load(), session_id, utcnow(),
                                                                       led.load_modal())
    except Exception:  # the prompt must still be raised; the figure is only informative
        return None


MODAL_TOKEN_READ_REASON = ("the Modal token file (~/.modal.toml) holds the token secret; it is never read, printed or "
                           "copied by an agent (same rule as the RunPod API key). To check that Modal is configured, "
                           "use `Test-Path ~/.modal.toml` / `test -f ~/.modal.toml` or ask the user.")
# The only shell use of the token file that passes: a bare existence check, as the whole command.
MODAL_TOKEN_EXISTS = re.compile(
    r"^\s*(?:Test-Path(?:\s+-(?:Path|LiteralPath))?|test\s+-[ef]|\[\s+-[ef])\s+['\"]?[^\s;&|<>'\"]*\.modal\.toml['\"]?"
    r"(?:\s+\])?\s*$", re.I)


def modal_deny(command: str) -> dict | None:
    run = executed_text(command)  # issue 14.2: quoted / here-string text passed as an argument is not run
    if MODAL_VOLUME_DELETE.search(run):
        return _deny_plain("deleting Modal volumes or files on them is locked (they may hold unretrieved results). "
                           "The user can do it in their own terminal.")
    if MODAL_TOKEN_CMD.search(run) or (MODAL_TOKEN_FILE.search(run) and WRITEISH.search(run)):
        return _deny_plain("the Modal token file (~/.modal.toml) is written only by the user.")
    if MODAL_TOKEN_FILE.search(run) and not MODAL_TOKEN_EXISTS.match(command):
        # cat/type/Get-Content/gc/more/grep/Select-String/python open(...) or anything else that names the file
        return _deny_plain(MODAL_TOKEN_READ_REASON)
    return None


def modal_ask(command: str, session_id: str, agent_type: str | None = None) -> dict | None:
    """Agent-run Modal that can start containers: always the user's own permission prompt (never allow, never deny)."""
    run = executed_text(command)  # issue 14.2: only what runs; the prompt still shows the whole command
    m = MODAL_SPEND.search(run)
    inline = MODAL_PY_IMPORT.search(run) and MODAL_PY_SPEND.search(run)
    if not m and not inline:
        return None
    shown = " ".join(command.split())
    shown = shown if len(shown) <= 200 else shown[:197] + "..."
    what = f"`modal {m.group('verb').lower()}`" if m else "inline Python that calls Modal"
    reason = f"agent-run Modal ({what}): {shown} - {MODAL_UNENFORCED}"
    left = session_budget_left(session_id)
    reason += f" (session budget left: ${left:.2f})." if left is not None else "."
    if agent_type:
        reason += f" Requested by subagent '{agent_type}'."
    return ask(reason)


def check_shell(command: str, session_id: str, explain: Callable[[str, list[str], str], str] | None,
                agent_type: str | None = None) -> dict | None:
    if not command:
        return None
    m = RUNPODCTL.search(command)
    if m:
        return deny(f"`runpodctl {m.group('verb')}` is locked. Use {GATE['start']} / {GATE['stop']}. "
                    "Stopping (`runpodctl pod stop`) is allowed.")
    if RUNPOD_HOST.search(command):
        if "graphql" in command.lower() and GQL_MUTATION.search(command):
            return deny("RunPod GraphQL pod mutations are locked. Use the moni_pod commands.")
        if REST_PODS.search(command) and MUTATING.search(command):
            if STOP_ONLY.search(command) and not SPEND_ACTION.search(command):
                return None  # direct stop is allowed
            return deny(f"direct RunPod REST pod changes are locked. Use {GATE['start']} / {GATE['stop']}.")
    if LEDGER_PATH.search(command) and WRITEISH.search(command):
        return deny("~/.moni_pod (ledger, approvals) is written only by moni_pod itself.")
    out = modal_deny(command)
    if out:
        return out
    m_ask = modal_ask(command, session_id, agent_type)
    if m_ask is None and (READ_LOOKUP.search(command) or (RUNPOD_HOST.search(command) and "catalog" in command.lower())):
        return hint("this RunPod lookup needs the API key; `moni-pod list` (Skill 'moni-pod:gpu-list') "
                    "answers GPU stock and price questions without it.")

    calls = list(OUR_CLI.finditer(command))
    spending = []
    for c in calls:
        args = _split(c.group("rest"))
        sub = c.group("sub")
        if sub == "modal-run":
            own = args[:args.index("--")] if "--" in args else args  # after `--`: the script's own args
            if "--dry-run" in own:
                continue  # the approval summary: read-only (it only ties a pending approval to the run)
            spending.append((sub, args))
            continue
        if sub == "start" and "--dry-run" in args:
            continue
        if sub == "stop" and _opt(args, "--action") != "terminate":
            continue  # stop: allowed without approval
        spending.append((sub, args))
    if not spending:
        return m_ask
    if len(spending) > 1:
        return deny("run one spending moni-pod command at a time.")
    sub, args = spending[0]
    kind = {"stop": "stop", "modal-run": "modal"}.get(sub, sub)
    claimed = _opt(args[:args.index("--")] if "--" in args else args, "--session")
    if claimed and session_id and claimed != session_id:
        return deny("--session must be this Claude Code session's id.")
    if guard.find_valid(kind, session_id) is None:
        return deny(f"no approval for this. The user must type {GATE[kind]} first "
                    "(approvals are per session, single use, 15 min).")
    try:
        reason = explain(sub, args, session_id) if explain else ""
    except (Exception, SystemExit) as e:  # pricing or arg parsing failed: still ask, say so
        reason = f"(could not price it: {e})"
    out = ask(reason or f"confirm `moni-pod {sub}`")
    if m_ask:  # both in one command: one prompt that names both
        out["hookSpecificOutput"]["permissionDecisionReason"] += " ALSO " + \
            m_ask["hookSpecificOutput"]["permissionDecisionReason"].removeprefix("moni_pod: ")
    return out


def check_write(tool: str, tool_input: dict) -> dict | None:
    path = str((tool_input or {}).get("file_path") or (tool_input or {}).get("notebook_path") or "")
    if LEDGER_PATH.search(path.replace("\\", "/")):
        return deny("~/.moni_pod (ledger, approvals) is written only by moni_pod itself.")
    if MODAL_TOKEN_FILE.search(path):
        return _deny_plain("the Modal token file (~/.modal.toml) is written only by the user.")
    return None


def check_read(tool: str, tool_input: dict) -> dict | None:
    """Read (and Grep, if routed here) of the Modal token file -> deny."""
    ti = tool_input or {}
    path = str(ti.get("file_path") or ti.get("path") or "")
    if MODAL_TOKEN_FILE.search(path) or (tool == "Grep" and MODAL_TOKEN_FILE.search(str(ti.get("glob") or ""))):
        return _deny_plain(MODAL_TOKEN_READ_REASON)
    return None


def handle_pre_tool_use(event: dict, explain=None) -> dict | None:
    """Same for the main conversation and subagents: hooks fire for subagent tool calls too, with `agent_id` /
    `agent_type` in the event (https://code.claude.com/docs/en/hooks)."""
    tool = event.get("tool_name", "")
    ti = event.get("tool_input") or {}
    if tool.startswith("mcp__"):
        return check_mcp(tool, ti)
    if tool in ("Bash", "PowerShell"):
        return check_shell(str(ti.get("command", "")), event.get("session_id", ""), explain,
                           agent_type=event.get("agent_type"))
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        return check_write(tool, ti)
    if tool in ("Read", "Grep"):
        return check_read(tool, ti)
    return None
