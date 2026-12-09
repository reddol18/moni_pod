import json

import pytest

from moni_pod import guard, lock

SESSION = "sess-A"


def decision(out):
    return None if out is None else out["hookSpecificOutput"].get("permissionDecision")


def shell(cmd, tool="Bash", session=SESSION, explain=None):
    return lock.handle_pre_tool_use({"tool_name": tool, "tool_input": {"command": cmd}, "session_id": session},
                                    explain=explain)


def mcp(tool, **ti):
    return lock.handle_pre_tool_use({"tool_name": tool, "tool_input": ti, "session_id": SESSION})


# ---- RunPod MCP ----------------------------------------------------------------------

@pytest.mark.parametrize("prefix", ["mcp__plugin_runpod_runpod__", "mcp__runpod__", "mcp__my-runpod__"])
@pytest.mark.parametrize("tool", sorted(lock.MCP_DENY))
def test_mcp_mutations_denied(prefix, tool):
    out = mcp(prefix + tool, body={"name": "x"})
    assert decision(out) == "deny" and "moni_pod:" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("action,expected", [("start", "deny"), ("restart", "deny"), ("terminate", "deny"),
                                             ("stop", None), ("STOP", None)])
def test_mcp_pod_action(action, expected):
    assert decision(mcp("mcp__plugin_runpod_runpod__pod-action", id="p", body={"action": action})) == expected


@pytest.mark.parametrize("tool", ["mcp__plugin_runpod_runpod__list-pods", "mcp__plugin_runpod_runpod__get-pod",
                                  "mcp__plugin_runpod_runpod__list-pod-billing", "mcp__other__create-pod"])
def test_mcp_reads_and_other_servers_pass(tool):
    assert mcp(tool) is None


# ---- runpodctl -----------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "runpodctl pod create --gpu-id 'NVIDIA GeForce RTX 4090' --image x",
    "runpodctl create pod --name x",
    "runpodctl create pods --podCount 2",
    "runpodctl pod start abc", "runpodctl start pod abc",
    "runpodctl pod delete abc", "runpodctl remove pod abc", "runpodctl pod rm abc",
    "runpodctl pod restart abc", "runpodctl pod reset abc", "runpodctl pod update abc --image y",
    "cd x && RUNPOD_API_KEY=k runpodctl pod create --image y",
    "C:/Users/u/.local/bin/runpodctl.exe pod create --image y",
])
def test_runpodctl_mutations_denied(cmd):
    assert decision(shell(cmd)) == "deny"
    assert decision(shell(cmd, tool="PowerShell")) == "deny"


@pytest.mark.parametrize("cmd", ["runpodctl pod list", "runpodctl pod get abc", "runpodctl pod stop abc",
                                 "runpodctl stop pod abc", "runpodctl gpu list", "runpodctl billing pods",
                                 "runpodctl user", "runpodctl pod create --help"])
def test_runpodctl_reads_and_stop_pass(cmd):
    expected = "deny" if "create" in cmd else None  # --help on create is still a create verb: denied (safe side)
    assert decision(shell(cmd)) == expected


# ---- raw REST / GraphQL ----------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "curl -X POST https://api.runpod.io/v2/pods -H 'Authorization: Bearer $K' -d '{\"name\":\"x\"}'",
    "curl -X DELETE https://rest.runpod.io/v1/pods/abc",
    "curl --request POST https://api.runpod.io/v2/pods/abc/action -d '{\"action\":\"start\"}'",
    "curl -X POST https://api.runpod.io/v2/pods/abc/action -d '{\"action\":\"terminate\"}'",
    "Invoke-RestMethod -Method Post -Uri https://api.runpod.io/v2/pods -Body $b",
    "python -c \"import requests; requests.post('https://api.runpod.io/v2/pods', json={})\"",
    "curl https://api.runpod.io/graphql -d '{\"query\":\"mutation { podFindAndDeployOnDemand(input:{}) { id } }\"}'",
    "curl https://api.runpod.io/graphql?api_key=$K --data '{\"query\":\"mutation { podResume(input:{podId:\\\"x\\\"}) {id}}\"}'",
])
def test_raw_api_mutations_denied(cmd):
    assert decision(shell(cmd)) == "deny"


@pytest.mark.parametrize("cmd", [
    "curl https://api.runpod.io/v2/pods -H 'Authorization: Bearer $K'",
    "curl -X POST https://api.runpod.io/v2/pods/abc/action -d '{\"action\":\"stop\"}'",
    "curl https://api.runpod.io/v2/billing/pods?lastN=1",
    "curl https://api.runpod.io/graphql -d '{\"query\":\"query { myself { clientBalance } }\"}'",
])
def test_raw_api_reads_and_stop_pass(cmd):
    assert shell(cmd) is None


# ---- ledger / approvals tamper ---------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "echo '{}' > ~/.moni_pod/tokens.json", "rm ~/.moni_pod/ledger.json",
    "Set-Content $HOME/.moni_pod/tokens.json '{}'", "sed -i s/used/x/ ~/.moni_pod/tokens.json",
])
def test_ledger_writes_denied(cmd):
    assert decision(shell(cmd)) == "deny"


def test_ledger_reads_pass_and_write_tool_denied():
    assert shell("cat ~/.moni_pod/ledger.json") is None
    for tool in ("Write", "Edit"):
        out = lock.handle_pre_tool_use({"tool_name": tool, "tool_input": {"file_path": r"C:\Users\u\.moni_pod\tokens.json"}})
        assert decision(out) == "deny"
    assert lock.handle_pre_tool_use({"tool_name": "Write", "tool_input": {"file_path": "/repo/src/x.py"}}) is None


# ---- our CLI: key 2 --------------------------------------------------------------------

MONI = 'uv run --quiet --project "/p/moni-pod" moni-pod'


def test_cli_reads_pass():
    for sub in ("status --session sess-A", "quote --session sess-A --cpu cpu3c", "reconcile",
                "start --session sess-A --cpu cpu3c --dry-run", "stop --session sess-A --pod p --action stop"):
        assert shell(f"{MONI} {sub}") is None


@pytest.mark.parametrize("sub,kind", [("start --session sess-A --cpu cpu3c --hours 1", "start"),
                                      ("start --session sess-A --resume p1", "start"),
                                      ("stop --session sess-A --pod p --action terminate --retrieved yes", "stop"),
                                      ("extend --session sess-A --pod p --hours 1", "extend")])
def test_cli_spend_without_token_denied_with_token_asks(sub, kind):
    out = shell(f"{MONI} {sub}")
    assert decision(out) == "deny" and f"/moni-pod:gpu-{kind}" in out["hookSpecificOutput"]["permissionDecisionReason"]
    guard.mint(kind, SESSION)
    seen = []
    out = shell(f"{MONI} {sub}", explain=lambda s, a, sid: seen.append((s, a, sid)) or "PRICE TEXT")
    assert decision(out) == "ask"
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == "moni_pod: PRICE TEXT"
    assert seen[0][2] == SESSION and "--session" in seen[0][1]
    assert guard.find_valid(kind, SESSION) is not None  # the hook never consumes; the CLI does


def test_cli_explain_failure_still_asks():
    guard.mint("start", SESSION)

    def boom(*a):
        raise SystemExit(2)
    out = shell(f"{MONI} start --session sess-A --cpu cpu3c", explain=boom)
    assert decision(out) == "ask" and "could not price" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_cli_other_session_or_double_spend_denied():
    guard.mint("start", SESSION)
    out = shell(f"{MONI} start --session sess-OTHER --cpu cpu3c")
    assert decision(out) == "deny" and "this Claude Code session" in out["hookSpecificOutput"]["permissionDecisionReason"]
    out = shell(f"{MONI} start --session sess-A --cpu cpu3c && {MONI} start --session sess-A --gpu x")
    assert decision(out) == "deny"


def test_token_from_other_session_not_enough():
    guard.mint("start", "sess-B")
    assert decision(shell(f"{MONI} start --session sess-A --cpu cpu3c")) == "deny"


def test_hook_cli_entry(monkeypatch, capsys):
    import io
    from moni_pod import cli
    ev = {"tool_name": "Bash", "tool_input": {"command": "runpodctl pod create --image x"}, "session_id": SESSION}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(ev)))
    assert cli.main(["hook", "pre-tool-use"]) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    ev["tool_input"]["command"] = "ls"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(ev)))
    cli.main(["hook", "pre-tool-use"])
    assert capsys.readouterr().out == ""


def test_explain_texts_for_stop_extend_resume():
    from moni_pod import cli
    from moni_pod.ledger import EXITED, Ledger
    from tests.conftest import make_record
    Ledger().upsert(make_record(pod_id="p1", name="my-gpu", cost_per_hr=0.12, running_disk_per_hr=0.007,
                                runs=[{"start": "2026-10-06T10:00:00Z"}]))
    t = cli.explain_spend("stop", ["--session", SESSION, "--pod", "p1", "--action", "terminate", "--retrieved", "no"], SESSION)
    assert "DELETE pod my-gpu" in t and "NO - they will be lost" in t
    t = cli.explain_spend("extend", ["--session", SESSION, "--pod", "p1", "--hours", "2"], SESSION)
    assert "EXTEND my-gpu by 2 h" in t and "$0.25" in t
    Ledger().upsert(make_record(pod_id="p2", name="old", status=EXITED, ttl_sec=3600, cost_per_hr=0.5,
                                runs=[{"start": "2026-10-06T09:00:00Z", "stop": "2026-10-06T10:00:00Z"}]))
    t = cli.explain_spend("start", ["--session", SESSION, "--resume", "p2"], SESSION)
    assert t.startswith("RESUME old for up to 1 h") and "$0.50" in t


@pytest.mark.parametrize("cmd", ["runpodctl gpu list -o json", "runpodctl datacenter list",
                                 "curl -s https://api.runpod.io/v2/catalog/gpus?include=AVAILABILITY"])
def test_lookups_pass_with_a_hint(cmd):
    out = shell(cmd)
    assert decision(out) is None  # not blocked
    assert "moni-pod:gpu-list" in out["hookSpecificOutput"]["additionalContext"]


# ---- Modal (ADR-0012 stage 1, user decision 6) -------------------------------------------

def reason(out):
    return out["hookSpecificOutput"]["permissionDecisionReason"]


MODAL_ASK = [
    "modal run train.py", "modal deploy app.py", "modal serve web.py", "modal shell app.py::f",
    "modal launch jupyter --gpu a10g", "python -m modal run job.py", "python3 -m modal deploy app.py",
    "uv run modal run job.py", "cd proj && modal run job.py::main --n 3", "C:/venv/Scripts/modal.exe run x.py",
    "python -c \"import modal; f = modal.Function.from_name('a', 'f'); print(f.remote(1))\"",
    "python -c \"import modal\nsb = modal.Sandbox.create(app=app, gpu='A10')\"",
    "python -c \"from modal import App; list(f.map([1, 2]))\"",
    "@'\nimport modal\ncall = f.spawn(3)\n'@ | python -",
]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", MODAL_ASK)
def test_modal_spending_always_asks(cmd, tool):
    out = shell(cmd, tool=tool)
    assert decision(out) == "ask"
    r = reason(out)
    assert "cannot enforce a timeout/TTL on agent-written Modal code" in r
    assert "count against the same session budget" in r
    assert " ".join(cmd.split())[:60] in r  # the command itself is shown


def test_modal_ask_shows_session_budget_left():
    from moni_pod.ledger import Ledger
    from tests.conftest import make_record
    out = shell("modal run job.py")
    assert "session budget left: $2.00" in reason(out)  # default budget, nothing committed
    Ledger().upsert(make_record(pod_id="p1", session_id=SESSION, cost_per_hr=0.5, running_disk_per_hr=0.0,
                                ttl_sec=3600, runs=[{"start": "2026-10-06T10:00:00Z", "stop": "2026-10-06T11:00:00Z"}]))
    left = lock.session_budget_left(SESSION)
    assert left is not None and left < 2.0
    assert f"session budget left: ${left:.2f}" in reason(shell("modal run job.py"))


def test_modal_ask_budget_omitted_when_unreadable(monkeypatch):
    monkeypatch.setattr(lock, "session_budget_left", lambda s: None)
    r = reason(shell("modal deploy app.py"))
    assert "session budget left" not in r and r.endswith("same session budget.")


def test_modal_ask_from_subagent_names_it():
    ev = {"tool_name": "Bash", "tool_input": {"command": "modal run job.py"}, "session_id": SESSION,
          "agent_id": "agent-123", "agent_type": "general-purpose"}
    out = lock.handle_pre_tool_use(ev)
    assert decision(out) == "ask" and "subagent 'general-purpose'" in reason(out)
    ev["tool_name"] = "PowerShell"
    assert decision(lock.handle_pre_tool_use(ev)) == "ask"


def test_modal_ask_every_call_no_carry_over():
    assert decision(shell("modal run job.py")) == "ask"
    assert decision(shell("modal run job.py")) == "ask"  # no token, no memory: the second call asks again


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", [
    "modal volume rm outputs /results/a.png", "modal volume delete outputs", "python -m modal volume rm v /x",
    "modal token set --token-id a --token-secret b", "modal token new",
    "echo '[default]' > ~/.modal.toml", "Set-Content $HOME/.modal.toml 'x'", "rm ~/.modal.toml",
])
def test_modal_volume_delete_and_token_writes_denied(cmd, tool):
    out = shell(cmd, tool=tool)
    assert decision(out) == "deny" and "moni_pod:" in reason(out)


def test_modal_token_file_write_tool_denied():
    for tool in ("Write", "Edit"):
        out = lock.handle_pre_tool_use({"tool_name": tool, "tool_input": {"file_path": r"C:\Users\u\.modal.toml"}})
        assert decision(out) == "deny"


MODAL_TOKEN_READS = [
    "cat ~/.modal.toml", "type %USERPROFILE%\\.modal.toml", "Get-Content $HOME/.modal.toml",
    "gc ~/.modal.toml", "Get-Content -Raw C:\\Users\\u\\.modal.toml", "more ~/.modal.toml", "head -n 5 ~/.modal.toml",
    "grep token ~/.modal.toml", "Select-String token_secret $HOME\\.modal.toml",
    "python -c \"print(open('/home/u/.modal.toml').read())\"", "Test-Path ~/.modal.toml; cat ~/.modal.toml",
    "[IO.File]::ReadAllText(\"$HOME\\.modal.toml\")",
]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", MODAL_TOKEN_READS)
def test_modal_token_file_shell_reads_denied(cmd, tool):
    out = shell(cmd, tool=tool)
    assert decision(out) == "deny"
    assert "never read, printed or copied" in reason(out)


@pytest.mark.parametrize("cmd", ["Test-Path ~/.modal.toml", "Test-Path -Path \"$HOME\\.modal.toml\"",
                                 "test -f ~/.modal.toml", "[ -e ~/.modal.toml ]"])
def test_modal_token_file_existence_check_passes(cmd):
    assert shell(cmd) is None


@pytest.mark.parametrize("tool,ti", [
    ("Read", {"file_path": r"C:\Users\u\.modal.toml"}), ("Read", {"file_path": "/home/u/.modal.toml"}),
    ("Grep", {"pattern": "token", "path": "/home/u/.modal.toml"}),
])
def test_modal_token_file_read_tool_denied(tool, ti):
    out = lock.handle_pre_tool_use({"tool_name": tool, "tool_input": ti})
    assert decision(out) == "deny" and "never read" in reason(out)


def test_other_reads_pass():
    assert lock.handle_pre_tool_use({"tool_name": "Read", "tool_input": {"file_path": "/home/u/modal_app.py"}}) is None
    assert lock.handle_pre_tool_use({"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "src"}}) is None


def test_hooks_json_routes_token_file_reads():
    from pathlib import Path
    from fnmatch import fnmatchcase
    cfg = json.loads((Path(__file__).parents[1] / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    group = next(g for g in cfg["hooks"]["PreToolUse"] if g["matcher"] == "Read")
    assert [h["if"] for h in group["hooks"]] == ["Read(~/.modal.toml)"]  # narrow: other reads never start uv
    for tool in ("Bash", "PowerShell"):
        pats = [h["if"][len(tool) + 1:-1] for h in next(g for g in cfg["hooks"]["PreToolUse"]
                                                         if g["matcher"] == tool)["hooks"]]
        for cmd in MODAL_TOKEN_READS:
            assert any(fnmatchcase(cmd, p) for p in pats), (tool, cmd)


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", [
    "modal app list", "modal app stop my-app", "modal app logs my-app", "modal billing report --for 'last month'",
    "modal --help", "modal volume ls outputs", "modal volume get outputs /a.png .",
    "python my_job.py",  # imports modal inside the file: not seen (documented limit)
    "python -c \"import modal; print(modal.__version__)\"",
    "grep -r 'modal dialog' src", "npm run build -- --modal",
])
def test_modal_reads_and_stop_pass(cmd, tool):
    assert shell(cmd, tool=tool) is None


# ---- issue 14.2: only the text that runs is matched ----------------------------------------
# The dogfood #9 false positive: an issue comment whose here-string body mentioned the volume delete subcommand.
ISSUE_COMMENT_PS = ("gh issue comment 9 --body @'\nFindings:\n- `modal volume rm outputs /x` must stay locked\n"
                    "- `modal run job.py` asks; `modal token new` and `cat ~/.modal.toml` are denied\n"
                    "- inline `import modal; f.remote(1)` asks too\n'@")
MODAL_TEXT_ONLY = [
    ISSUE_COMMENT_PS,
    "gh issue comment 9 --body @\"\nmodal volume delete outputs, modal deploy app.py\n\"@",
    "git commit -m \"docs: explain that modal volume rm is denied and modal run asks\"",
    "git commit -m 'fix: modal token new is denied; rm ~/.modal.toml too'",
    "gh issue create --title \"Modal lock\" --body \"modal shell app.py and modal launch are asked\"",
    "gh issue comment 9 --body-file - <<'EOF'\nmodal volume rm outputs /x\nmodal run job.py\nEOF",
    "cat > notes.md <<EOF\nimport modal\nf.remote(1)\nmodal deploy app.py\nEOF",
    "Set-Content README.md @'\nRun `modal run job.py` yourself. Never `modal volume rm`.\n'@",
    "echo \"python -m modal run x.py is asked\" >> notes.txt",
    "gh pr create --title t --body \"see ~/.modal.toml handling: never cat ~/.modal.toml\"",
]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", MODAL_TEXT_ONLY)
def test_modal_words_in_quoted_text_pass(cmd, tool):
    assert shell(cmd, tool=tool) is None


MODAL_STILL_CAUGHT = [  # (command, decision): real commands next to, around or inside executed quotes
    (ISSUE_COMMENT_PS + "; modal volume rm outputs /x", "deny"),
    ("git commit -m 'modal run is asked' && modal run job.py", "ask"),
    ("gh issue comment 9 --body-file - <<'EOF'\nmodal run x\nEOF\nmodal deploy app.py", "ask"),
    ("bash -c \"modal volume rm outputs /x\"", "deny"),
    ("bash -lc 'cd proj && modal run job.py'", "ask"),
    ("pwsh -Command \"modal deploy app.py\"", "ask"),
    ("cmd /c \"modal run job.py\"", "ask"),
    ("ssh me@host \"modal run job.py\"", "ask"),
    ("python - <<'EOF'\nimport modal\nf.remote(1)\nEOF", "ask"),
    ("ssh me@host bash <<EOF\nmodal volume rm v /x\nEOF", "deny"),
    ("echo \"$(modal run job.py)\"", "ask"),
    ("Get-Content \"C:\\Users\\Some One\\.modal.toml\"", "deny"),
    ("cat \"$HOME/.modal.toml\"", "deny"),
    ("echo it's done; modal run job.py", "ask"),  # unbalanced apostrophe: rest kept as is
]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd,expected", MODAL_STILL_CAUGHT)
def test_real_modal_commands_still_caught(cmd, expected, tool):
    assert decision(shell(cmd, tool=tool)) == expected


def test_executed_text_blanks_only_inert_text():
    assert lock.executed_text("git commit -m \"modal run x\" && ls") == "git commit -m \"\" && ls"
    assert lock.executed_text(ISSUE_COMMENT_PS) == "gh issue comment 9 --body ''"
    assert lock.executed_text("python -c \"import modal\"") == "python -c \"import modal\""
    assert lock.executed_text("Test-Path \"$HOME\\.modal.toml\"") == "Test-Path \"$HOME\\.modal.toml\""


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", [  # the RunPod rules still see the raw command (no weaker than 0.2.0)
    "curl -X POST https://rest.runpod.io/v1/pods -d '{\"gpuTypeIds\": [\"NVIDIA A40\"]}'",
    "curl -X POST \"https://rest.runpod.io/v1/pods/abc/start\"",
    "bash -c \"runpodctl create pod --gpuType 'NVIDIA A40'\"",
    "git commit -m 'x' && runpodctl remove pod abc",
])
def test_runpod_rules_unchanged_by_quote_stripping(cmd, tool):
    assert decision(shell(cmd, tool=tool)) == "deny"


def test_modal_ask_and_moni_pod_spend_in_one_command():
    out = shell(f"{MONI} start --session sess-A --cpu cpu3c && modal run x.py")
    assert decision(out) == "deny"  # no token: the deny wins over the ask
    guard.mint("start", SESSION)
    out = shell(f"{MONI} start --session sess-A --cpu cpu3c && modal run x.py", explain=lambda *a: "PRICE")
    assert decision(out) == "ask" and "PRICE" in reason(out) and "agent-run Modal" in reason(out)


def test_hooks_json_routes_modal_commands_to_the_hook():
    """The `if` filters must cover every Modal pattern, for both shells, without a bare *modal* catch-all."""
    from pathlib import Path
    from fnmatch import fnmatchcase
    cfg = json.loads((Path(__file__).parents[1] / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    for tool in ("Bash", "PowerShell"):
        group = next(g for g in cfg["hooks"]["PreToolUse"] if g["matcher"] == tool)
        pats = [h["if"][len(tool) + 1:-1] for h in group["hooks"]]
        assert "*modal*" not in pats
        for cmd in MODAL_ASK[:-1] + ["modal volume rm v /x", "modal token new", "rm ~/.modal.toml"]:
            assert any(fnmatchcase(cmd, p) for p in pats), (tool, cmd)
        for cmd in ("modal app list", "grep -r 'modal dialog' src", "git status"):
            assert not any(fnmatchcase(cmd, p) for p in pats), (tool, cmd)


def test_session_start_always_points_to_gpu_list():
    from moni_pod import notify
    out = notify.session_start({"source": "startup"})
    assert "systemMessage" not in out  # nothing for the user to see when no pods
    assert "moni-pod:gpu-list" in out["hookSpecificOutput"]["additionalContext"]
