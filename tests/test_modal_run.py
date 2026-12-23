"""Issue 21 A / issue 20: Modal runs through moni-pod - approval token tied to one run, shared session budget, ledger,
status, reconcile from `modal billing report --json`, lock hook. Mocks only: nothing runs `modal`, nothing reads
~/.modal.toml, the ledger lives in the test's MONI_POD_HOME."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.conftest import make_record
from moni_pod import cli, guard, lock, modal_run, status
from moni_pod.ledger import Ledger, ModalRun, Run, to_iso
from moni_pod.settings import Settings
from moni_pod.start import session_committed
from moni_pod.timings import Timing

SESSION = "sess-M"
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
FAKE_WS = "acme-private-ws"
APP = "ap-AbC123xyz"
SCRIPT_SRC = '''import modal
app = modal.App("demo")
@app.function(gpu="L40S", timeout=600, scaledown_window=2)
def f(): ...
'''


def fake_output(app_id: str = APP) -> list[str]:
    return ["✓ Initialized. View run at", f"https://modal.com/apps/{FAKE_WS}/main/{app_id}",
            "✓ Created objects.", "result 1", "✓ App completed. View run at "
            f"https://modal.com/apps/{FAKE_WS}/main/{app_id}"]


def make_runner(lines=None, code=0, exc=None):
    calls = []

    def runner(argv, on_line):
        calls.append(argv)
        for ln in (fake_output() if lines is None else lines):
            on_line(ln)
        if exc is not None:
            raise exc
        return code
    runner.calls = calls
    return runner


@pytest.fixture
def script(tmp_path) -> str:
    p = tmp_path / "app.py"
    p.write_text(SCRIPT_SRC, encoding="utf-8")
    return str(p)


def mkplan(script, args=None, **kw):
    kw.setdefault("minutes", 5)
    kw.setdefault("session_id", SESSION)
    kw.setdefault("settings", Settings())
    kw.setdefault("now", NOW)
    kw.setdefault("items", [])
    return modal_run.plan(script, args, cli=lambda: "modal", configured=lambda: True, **kw)


def approve(p, now=NOW):
    guard.mint("modal", SESSION, now=now)
    return modal_run.bind_approval(p, SESSION, now=now)


# ---- plan / approval summary --------------------------------------------------------------------------
def test_plan_reads_gpu_from_script_and_prices_minutes(script):
    p = mkplan(script)
    assert p.ok and p.gpu == "L40S" and p.gpu_source == "script"
    assert p.est_sec == 5 * 60 + 2  # minutes + the script's own scaledown_window=2 (issue 22)
    assert p.est_usd == pytest.approx(0.000553 * 302, abs=1e-4) and p.est_tag == "A"
    assert "scaledown 2 s (script)" in p.est_detail
    text = modal_run.render(p)
    assert "Modal L40S (from the script)" in text and "OK to run" in text
    assert "Hard cap:   $0.332 per function call" in text and "timeout 600 s" in text
    assert not any("timeout" in w for w in p.warnings)  # timeout= present


def test_plan_measured_workload_is_tagged_m(script):
    items = [Timing("generate", 13.0, "Modal L40S", workload="image-flux2-klein-4b-1024", results=10, warm=True),
             Timing("startup", 20.0, "Modal L40S", workload="image-flux2-klein-4b-1024"),
             Timing("download", 10.0, "Modal L40S", gb=16.0)]
    p = mkplan(script, minutes=None, workload="image-flux2-klein-4b-1024", count=10, items=items)
    assert p.ok and "10 x 1.3 s (M)" in p.est_detail
    assert p.est_sec == pytest.approx(10 + 20 + 13 + 2, abs=0.2)


def test_plan_needs_gpu_and_estimate_input(tmp_path):
    s = tmp_path / "nogpu.py"
    s.write_text("import modal\n", encoding="utf-8")
    p = mkplan(str(s), minutes=None)
    assert not p.ok
    assert any("pass --gpu" in x for x in p.problems)
    p2 = mkplan(str(s), minutes=None, gpu="A100-80GB")
    assert p2.gpu == "A100 80GB" and any("--minutes" in x for x in p2.problems)
    assert any("no timeout=" in w for w in p2.warnings)


def test_plan_gpu_count_and_scaledown_warning(tmp_path):
    s = tmp_path / "big.py"
    s.write_text('@app.function(gpu="H100:2", scaledown_window=600)\n', encoding="utf-8")
    p = mkplan(str(s))
    assert p.gpu == "H100" and p.gpu_count == 2 and p.rate_per_hr == pytest.approx(0.001192 * 3600 * 2, rel=1e-4)
    assert any("scaledown_window=600" in w for w in p.warnings)


def test_plan_refuses_without_cli_or_config(script):
    p = modal_run.plan(script, minutes=1, session_id=SESSION, settings=Settings(), items=[], cli=lambda: None,
                       configured=lambda: False)
    assert any("not on PATH" in x for x in p.problems) and any("not configured" in x for x in p.problems)


def test_modal_configured_checks_existence_only(tmp_path, monkeypatch):
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert modal_run.modal_configured() is False
    tok = tmp_path / ".modal.toml"
    tok.write_text("x", encoding="utf-8")
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda *a, **k: opened.append(a[0]) or real_open(*a, **k))
    assert modal_run.modal_configured() is True
    assert not any(".modal.toml" in str(x) for x in opened)


# ---- token flow ---------------------------------------------------------------------------------------
def test_token_issue_use_once_refuse_reuse(script):
    p = mkplan(script)
    tok = approve(p)
    assert tok is not None and tok.bound == p.fingerprint
    run = modal_run.execute(p, session_id=SESSION, now=NOW, runner=make_runner(), echo=lambda s: None,
                            clock=lambda: NOW)
    assert run.status == "DONE" and run.token_id == tok.id
    with pytest.raises(guard.TokenError):
        modal_run.execute(p, session_id=SESSION, now=NOW, runner=make_runner(), echo=lambda s: None)
    assert len(Ledger().load_modal()) == 1  # the refused second run left no entry


def test_execute_without_approval_runs_nothing(script):
    r = make_runner()
    with pytest.raises(guard.TokenError):
        modal_run.execute(mkplan(script), session_id=SESSION, now=NOW, runner=r, echo=lambda s: None)
    assert r.calls == [] and Ledger().load_modal() == []


def test_unbound_approval_is_refused(script):
    guard.mint("modal", SESSION, now=NOW)  # typed, but no approval summary shown
    with pytest.raises(guard.TokenError, match="--dry-run"):
        modal_run.execute(mkplan(script), session_id=SESSION, now=NOW, runner=make_runner(), echo=lambda s: None)


@pytest.mark.parametrize("change", ["args", "gpu", "content", "script"])
def test_token_refuses_a_mismatched_run(script, tmp_path, change):
    approve(mkplan(script, ["--n", "3"]))
    if change == "args":
        p2 = mkplan(script, ["--n", "300"])
    elif change == "gpu":
        p2 = mkplan(script, ["--n", "3"], gpu="H100")
    elif change == "content":
        Path(script).write_text(SCRIPT_SRC + "\n# edited after approval\n", encoding="utf-8")
        p2 = mkplan(script, ["--n", "3"])
    else:
        other = tmp_path / "other.py"
        other.write_text(SCRIPT_SRC, encoding="utf-8")
        p2 = mkplan(str(other), ["--n", "3"])
    r = make_runner()
    with pytest.raises(guard.TokenError, match="different run"):
        modal_run.execute(p2, session_id=SESSION, now=NOW, runner=r, echo=lambda s: None)
    assert r.calls == []
    with pytest.raises(guard.TokenError, match="different run"):  # and the approval cannot be re-tied to it
        modal_run.bind_approval(p2, SESSION, now=NOW)


def test_token_from_another_session_does_not_count(script):
    guard.mint("modal", "sess-other", now=NOW)
    assert modal_run.bind_approval(mkplan(script), SESSION, now=NOW) is None


def test_user_prompt_expansion_mints_modal_token():
    out = guard.handle_user_prompt_expansion({"expansion_type": "slash_command", "command_source": "plugin",
                                              "command_name": "moni-pod:modal-run", "session_id": SESSION,
                                              "command_args": "app.py"}, now=NOW)
    assert "/moni-pod:modal-run" in out["hookSpecificOutput"]["additionalContext"]
    assert guard.find_valid("modal", SESSION, now=NOW) is not None


def test_hooks_json_routes_modal_run_command():
    import re
    hooks = json.loads((Path(__file__).resolve().parent.parent / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    m = hooks["hooks"]["UserPromptExpansion"][0]["matcher"]
    for name in ("moni-pod:modal-run", "moni-pod:gpu-start", "moni-pod:gpu-stop", "moni-pod:gpu-extend"):
        assert re.search(m, name)
    assert not re.search(m, "moni-pod:gpu-status")


# ---- budget -------------------------------------------------------------------------------------------
def test_budget_refusal_counts_runpod_and_modal(script):
    led = Ledger()
    led.upsert(make_record(session_id=SESSION, cost_per_hr=1.0, volume_gb=0, status="EXITED",
                           runs=[Run(start="2026-12-23T08:00:00Z", stop="2026-12-23T09:00:00Z")]))  # ~$1
    led.add_modal(ModalRun("mr-1", SESSION, "x.py", [], "L4", 1, 0.74, to_iso(NOW), est_usd=0.5,
                           status="DONE", billed_usd=0.8))  # billed wins over the estimate
    assert session_committed(led.load(), SESSION, NOW, led.load_modal()) == pytest.approx(1.8, abs=0.01)
    p = mkplan(script, minutes=30)  # L40S 30 min ~ $1.0
    assert not p.ok and any("exceeds the session budget $2.00" in x for x in p.problems)
    assert mkplan(script, minutes=30, budget=5).ok  # same override flag as RunPod
    assert approve(p) is None  # a refused summary ties nothing


def test_modal_spend_reaches_runpod_quote_budget():
    led = Ledger()
    led.add_modal(ModalRun("mr-1", SESSION, "x.py", [], "L4", 1, 0.74, to_iso(NOW), est_usd=1.5, status="DONE"))
    led.add_modal(ModalRun("mr-2", "sess-other", "x.py", [], "L4", 1, 0.74, to_iso(NOW), est_usd=9, status="DONE"))
    assert session_committed(led.load(), SESSION, NOW, led.load_modal()) == pytest.approx(1.5)
    assert lock.session_budget_left(SESSION) == pytest.approx(0.5)


# ---- ledger, app id, interrupted ----------------------------------------------------------------------
def test_ledger_entry_and_app_id_without_workspace(script):
    p = mkplan(script, ["--hf-token", "hf_SECRETVALUE", "--n", "2", "API_KEY=abc"])
    approve(p)
    shown: list[str] = []
    run = modal_run.execute(p, session_id=SESSION, now=NOW, runner=make_runner(), echo=shown.append,
                            clock=lambda: NOW + timedelta(seconds=95))
    assert run.app_id == APP and run.status == "DONE" and run.exit_code == 0
    assert run.gpu == "L40S" and run.est_usd == p.est_usd and run.ended_at == "2026-12-23T10:01:35Z"
    assert run.args == ["--hf-token", "<redacted>", "--n", "2", "API_KEY=<redacted>"]
    raw = (Path(Ledger().path)).read_text(encoding="utf-8")
    assert FAKE_WS not in raw and "hf_SECRETVALUE" not in raw and "abc" not in raw
    assert all(FAKE_WS not in s for s in shown) and any("<workspace>" in s for s in shown)
    assert modal_run.parse_app_id(f"View run at https://modal.com/apps/{FAKE_WS}/main/{APP}") == APP


def test_ledger_entry_written_before_the_run_and_pods_kept(script):
    Ledger().upsert(make_record(session_id=SESSION))
    p = mkplan(script)
    approve(p)
    seen = {}

    def runner(argv, on_line):
        seen["during"] = [r.status for r in Ledger().load_modal()]
        seen["argv"] = argv
        return 0
    modal_run.execute(p, session_id=SESSION, now=NOW, runner=runner, echo=lambda s: None)
    assert seen["during"] == ["RUNNING"]
    assert seen["argv"] == ["modal", "run", script]
    assert "pod-test-1" in Ledger().load()  # pod records survive Modal writes
    Ledger().update("pod-test-1", retrieved=True)
    assert len(Ledger().load_modal()) == 1  # and Modal runs survive pod writes


@pytest.mark.parametrize("exc,code,status_", [
    (modal_run.Interrupted(130), None, "INTERRUPTED"),
    (KeyboardInterrupt(), None, "INTERRUPTED"),
    (None, 1, "FAILED"),
])
def test_interrupted_or_failed_run(script, exc, code, status_):
    p = mkplan(script)
    approve(p)
    run = modal_run.execute(p, session_id=SESSION, now=NOW, runner=make_runner(code=code or 0, exc=exc),
                            echo=lambda s: None)
    assert run.status == status_ and run.ended_at and run.app_id == APP
    assert Ledger().load_modal()[0].status == status_


def test_cli_exit_codes_and_parse_args(script, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    monkeypatch.setattr(modal_run, "modal_cli", lambda: "modal")
    monkeypatch.setattr(modal_run, "modal_configured", lambda: True)
    a = cli.parse_args(["modal-run", script, "--minutes", "5", "--", "--dry-run", "x"])
    assert a.script_args == ["--dry-run", "x"] and a.dry_run is False
    assert cli.main(["modal-run", script, "--minutes", "5"]) == 2  # no approval: refused, nothing ran
    assert "NOT RUN" in capsys.readouterr().out
    guard.mint("modal", SESSION)
    assert cli.main(["modal-run", script, "--minutes", "5", "--dry-run"]) == 0
    assert "now tied to exactly this run" in capsys.readouterr().out
    args = cli.parse_args(["modal-run", script, "--minutes", "5"])
    assert cli.cmd_modal_run(args, runner=make_runner(exc=modal_run.Interrupted(1))) == 130
    out = capsys.readouterr().out
    assert "MODAL RUN INTERRUPTED" in out and FAKE_WS not in out


# ---- status -------------------------------------------------------------------------------------------
def test_status_shows_modal_runs():
    runs = [ModalRun("mr-1", SESSION, "app.py", [], "L40S", 1, 1.99, "2026-12-23T09:00:00Z", est_usd=0.1,
                     app_id=APP, ended_at="2026-12-23T09:02:00Z", status="DONE", billed_usd=0.0627),
            ModalRun("mr-2", "sess-old", "old.py", [], "A10", 1, 0.99, "2026-12-20T09:00:00Z", est_usd=0.05,
                     app_id="ap-old", ended_at="2026-12-20T09:01:00Z", status="INTERRUPTED"),
            ModalRun("mr-3", "sess-old", "ancient.py", [], "A10", 1, 0.99, "2026-11-01T09:00:00Z", est_usd=0.05,
                     status="DONE")]
    rows = status.modal_rows(NOW, runs, SESSION)
    assert [r.run_id for r in rows] == ["mr-1", "mr-2"]  # this session + recent; a month-old run is left out
    assert rows[0].this_session and rows[0].duration_sec == 120
    assert any("reconcile" in n for n in rows[1].notes)
    rep = status.build(NOW, {}, None, session_id=SESSION)
    rep.modal = rows
    rep.session_budget_usd, rep.session_committed_usd = 2.0, 0.06
    text = status.render_text(rep)
    assert "Modal runs" in text and APP in text and "0.0627 prov." in text and "INTERRUPTED" in text
    assert "Session budget: $0.06 of $2.00" in text
    assert "modal" in json.dumps(rep.to_dict())


def test_cmd_status_offline_includes_modal(monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    Ledger().add_modal(ModalRun("mr-1", SESSION, "app.py", [], "L4", 1, 0.74, to_iso(datetime.now(timezone.utc)),
                                est_usd=0.2, status="RUNNING"))
    assert cli.main(["status", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "Modal runs" in out and "Session budget: $0.20 of $2.00" in out


# ---- reconcile ----------------------------------------------------------------------------------------
def _billing(*pairs):
    return [{"object_id": oid, "description": "app name", "environment": "main", "interval_start": day,
             "cost": cost} for oid, day, cost in pairs]


def test_reconcile_provisional_then_final():
    led = Ledger()
    led.add_modal(ModalRun("mr-1", SESSION, "a.py", [], "L40S", 1, 1.99, "2026-12-23T09:00:00Z", est_usd=0.1,
                           app_id=APP, ended_at="2026-12-23T09:05:00Z", status="DONE"))
    led.add_modal(ModalRun("mr-2", SESSION, "b.py", [], "A10", 1, 0.99, "2026-12-22T23:50:00Z", est_usd=0.05,
                           app_id="ap-midnight", ended_at="2026-12-23T00:10:00Z", status="INTERRUPTED"))
    led.add_modal(ModalRun("mr-3", SESSION, "c.py", [], "A10", 1, 0.99, "2026-12-23T09:00:00Z", est_usd=0.05,
                           ended_at="2026-12-23T09:01:00Z", status="FAILED"))  # no app id
    calls = []

    def report(start, end):
        calls.append((start, end))
        return report.data
    report.data = _billing((APP, "2026-12-23T00:00:00", "0.0640"), ("ap-midnight", "2026-12-22T00:00:00", "0.01"),
                           ("ap-midnight", "2026-12-23T00:00:00", "0.02"), ("ap-unrelated", "2026-12-23T00:00:00", "9"))
    t1 = datetime(2026, 12, 23, 9, 20, tzinfo=timezone.utc)
    out = {s.run_id: s for s in modal_run.reconcile(now=t1, report=report)}
    assert calls == [("2026-12-22", "2026-12-24")]  # UTC days, end exclusive, one call for all
    assert out["mr-1"].billed_usd == pytest.approx(0.064) and not out["mr-1"].final
    assert out["mr-2"].billed_usd == pytest.approx(0.03)  # both UTC days summed
    assert out["mr-3"].billed_usd is None and "no app id" in out["mr-3"].note
    assert "provisional" in modal_run.render_settlement(out["mr-1"])
    # Modal's figure grows a little: still provisional
    report.data = _billing((APP, "2026-12-23T00:00:00", "0.0667"))
    out = {s.run_id: s for s in modal_run.reconcile(now=t1 + timedelta(minutes=30), report=report)}
    assert out["mr-1"].billed_usd == pytest.approx(0.0667) and not out["mr-1"].final
    # same value seen again more than an hour after the run: final
    out = {s.run_id: s for s in modal_run.reconcile(now=t1 + timedelta(hours=2), report=report)}
    assert out["mr-1"].final
    rec = {r.run_id: r for r in Ledger().load_modal()}
    assert rec["mr-1"].billed_final and rec["mr-1"].billed_usd == pytest.approx(0.0667)
    assert rec["mr-1"].spend_usd == pytest.approx(0.0667)  # the budget now uses the billed figure
    assert "app name" not in Ledger().path.read_text(encoding="utf-8")  # only ids and amounts kept
    # a final run is not read again
    out = {s.run_id: s for s in modal_run.reconcile(now=t1 + timedelta(hours=3), report=report)}
    assert "mr-1" not in out


def test_reconcile_final_after_24h_and_not_yet_in_report():
    led = Ledger()
    led.add_modal(ModalRun("mr-1", SESSION, "a.py", [], "L4", 1, 0.74, "2026-12-20T09:00:00Z", est_usd=0.1,
                           app_id="ap-old", ended_at="2026-12-20T09:05:00Z", status="DONE"))
    led.add_modal(ModalRun("mr-2", SESSION, "a.py", [], "L4", 1, 0.74, "2026-12-23T09:58:00Z", est_usd=0.1,
                           app_id="ap-new", ended_at="2026-12-23T09:59:00Z", status="DONE"))
    out = {s.run_id: s for s in modal_run.reconcile(
        now=NOW, report=lambda s, e: _billing(("ap-old", "2026-12-20T00:00:00", "0.05")))}
    assert out["mr-1"].final and out["mr-1"].billed_usd == pytest.approx(0.05)
    assert out["mr-2"].billed_usd is None and "not in the billing report yet" in out["mr-2"].note


def test_parse_billing_live_shape():
    text = json.dumps(_billing(("ap-BNS8wEAnYG1B5gEkrZAliL", "2026-12-22T00:00:00", "0.05504048")))
    assert modal_run.cost_by_app(modal_run.parse_billing(text)) == {"ap-BNS8wEAnYG1B5gEkrZAliL": 0.05504048}


def test_cmd_reconcile_without_runpod_key_still_reads_modal(capsys):
    Ledger().add_modal(ModalRun("mr-1", SESSION, "a.py", [], "L4", 1, 0.74, "2026-12-23T09:00:00Z", est_usd=0.1,
                                app_id=APP, ended_at="2026-12-23T09:05:00Z", status="DONE"))
    args = cli.parse_args(["reconcile"])
    assert cli.cmd_reconcile(args, modal_report=lambda s, e: _billing((APP, "2026-12-23T00:00:00", "0.02"))) == 0
    out = capsys.readouterr().out
    assert "RunPod: skipped" in out and "Modal billed $0.0200 (provisional)" in out


# ---- lock hook ----------------------------------------------------------------------------------------
GATED = 'uv run --quiet --project "E:/p/moni_pod" moni-pod modal-run dogfood/modal_klein4b/modal_app.py --gpu L40S'


def hook(cmd, tool="PowerShell", explain=None):
    return lock.handle_pre_tool_use({"tool_name": tool, "tool_input": {"command": cmd}, "session_id": SESSION},
                                    explain=explain)


def decision(out):
    return None if out is None else out["hookSpecificOutput"].get("permissionDecision")


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_raw_modal_run_still_asks(tool):
    assert decision(hook("modal run app.py", tool)) == "ask"
    assert decision(hook("uv run modal run dogfood/modal_klein4b/modal_app.py", tool)) == "ask"


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_gated_modal_run_needs_token_then_asks(tool):
    out = hook(GATED, tool)
    assert decision(out) == "deny" and "/moni-pod:modal-run" in out["hookSpecificOutput"]["permissionDecisionReason"]
    guard.mint("modal", SESSION)
    out = hook(GATED, tool, explain=lambda sub, args, sid: f"{sub}:{' '.join(args)}")
    assert decision(out) == "ask"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason.startswith("moni_pod: modal-run:") and "ALSO" not in reason  # not mistaken for a raw `modal run`


def test_gated_dry_run_passes_but_script_dry_run_arg_does_not():
    assert hook(GATED + " --dry-run") is None
    assert decision(hook(GATED + " -- --dry-run")) == "deny"  # the script's own flag is not moni-pod's
    assert decision(hook(GATED + " --session other-session -- x")) == "deny"


def test_gated_explain_text_from_cli(script, monkeypatch):
    monkeypatch.setattr(modal_run, "modal_cli", lambda: "modal")
    monkeypatch.setattr(modal_run, "modal_configured", lambda: True)
    p = modal_run.plan(script, [], minutes=5, session_id=SESSION, settings=Settings())
    approve(p, now=None)
    text = cli.explain_spend("modal-run", [script, "--minutes", "5"], SESSION)
    assert "MODAL RUN `modal run" in text and "Modal L40S" in text and "matches the approved summary" in text
    text2 = cli.explain_spend("modal-run", [script, "--minutes", "6"], SESSION)
    assert "does NOT match" in text2


def test_token_file_rules_unchanged():
    assert decision(lock.handle_pre_tool_use({"tool_name": "Read",
                                              "tool_input": {"file_path": r"C:\Users\u\.modal.toml"}})) == "deny"
    assert decision(hook("Get-Content ~/.modal.toml")) == "deny"
    assert hook("Test-Path ~/.modal.toml") is None
    assert decision(hook("modal token new")) == "deny"
    assert decision(hook("modal volume rm vol /x")) == "deny"
    assert hook("modal billing report --json --start 2026-12-22 --end 2026-12-24") is None
    assert hook("modal app list") is None
