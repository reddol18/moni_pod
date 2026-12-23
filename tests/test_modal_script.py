"""Issue 22: the Modal estimate uses the script's own scaledown_window and timeout (text scan, never imported), and
`--input` files are hashed into the approval. Mocks and temp dirs only: nothing runs `modal`."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from moni_pod import assumptions as A
from moni_pod import cli, estimate, guard, modal_run, modal_script
from moni_pod.ledger import Ledger
from moni_pod.settings import Settings
from moni_pod.timings import Timing

SESSION = "sess-M22"
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
L40S = 0.000553
REPO = Path(__file__).resolve().parent.parent


def write(tmp_path: Path, name: str, src: str) -> str:
    p = tmp_path / name
    p.write_text(src, encoding="utf-8")
    return str(p)


def settings_of(tmp_path, src, name="app.py"):
    return modal_script.read_settings(write(tmp_path, name, src))


# ---- parsing --------------------------------------------------------------------------------------------
def test_literal_values(tmp_path):
    s = settings_of(tmp_path, 'import modal\napp = modal.App()\n'
                              '@app.function(gpu="L40S", scaledown_window=2, timeout=600)\ndef f(): ...\n')
    assert (s.scaledown.value, s.scaledown.source) == (2, "script")
    assert (s.timeout.value, s.timeout.source) == (600, "script")
    assert s.scaledown.describe() == "scaledown_window=2 s (from the script)"


def test_module_constant_and_arithmetic(tmp_path):
    s = settings_of(tmp_path, 'import modal\nSD = 5\nTO: int = 20 * 60\napp = modal.App()\n'
                              '@app.cls(gpu="L4", scaledown_window=SD, timeout=TO)\nclass C: ...\n')
    assert s.scaledown.value == 5 and s.scaledown.from_script and "SD = 5 s in app.py" in s.scaledown.detail
    assert s.timeout.value == 1200 and s.timeout.from_script


def test_sibling_module_constant(tmp_path):
    write(tmp_path, "kb.py", "SCALEDOWN_SEC = 2  # Modal's minimum\nTIMEOUT_SEC = 1200\n")
    s = settings_of(tmp_path, 'import modal\nimport kb\napp = modal.App()\n'
                              '@app.function(gpu="L40S", scaledown_window=kb.SCALEDOWN_SEC, timeout=kb.TIMEOUT_SEC)\n'
                              'def f(): ...\n')
    assert s.scaledown.value == 2 and s.timeout.value == 1200
    assert "kb.SCALEDOWN_SEC = 2 s in kb.py" in s.scaledown.detail
    s2 = settings_of(tmp_path, 'import modal\nimport kb as k\nfrom kb import TIMEOUT_SEC as T\napp = modal.App()\n'
                               '@app.function(scaledown_window=k.SCALEDOWN_SEC, timeout=T)\ndef f(): ...\n', "b.py")
    assert s2.scaledown.value == 2 and s2.timeout.value == 1200


def test_dogfood_klein_app_reads_kb_constants():
    s = modal_script.read_settings(REPO / "dogfood" / "modal_klein4b" / "modal_app.py")
    assert s.scaledown.value == 2 and s.scaledown.from_script and "klein_bench.py" in s.scaledown.detail
    assert s.timeout.value == 1200 and s.timeout.from_script


@pytest.mark.parametrize("expr", ['int(os.environ["SD"])', "os.SD", "missing.SD", "UNKNOWN", "cfg()"])
def test_unreadable_falls_back_to_60(tmp_path, expr):
    s = settings_of(tmp_path, f'import modal, os\napp = modal.App()\n'
                              f'@app.function(scaledown_window={expr}, timeout=cfg())\ndef f(): ...\n')
    assert s.scaledown.value == 60 and s.scaledown.source == "fallback"
    assert "fell back to Modal's default 60 s" in s.scaledown.describe()
    assert s.timeout.value is None and s.timeout.source == "fallback" and "unknown" in s.timeout.describe()


def test_not_set_uses_modal_defaults(tmp_path):
    s = settings_of(tmp_path, 'import modal\napp = modal.App()\n@app.function(gpu="L4")\ndef f(): ...\n'
                              'subprocess.run(["x"], timeout=5)\n')  # a non-Modal timeout= does not count
    assert (s.scaledown.value, s.scaledown.source) == (60, "default")
    assert (s.timeout.value, s.timeout.source) == (300, "default")


def test_several_functions_take_the_largest(tmp_path):
    s = settings_of(tmp_path, 'import modal\napp = modal.App()\n'
                              '@app.function(scaledown_window=2, timeout=60)\ndef a(): ...\n'
                              '@app.function(scaledown_window=30, timeout=900)\ndef b(): ...\n'
                              'c = a.with_options(timeout=1800)\n')
    assert s.scaledown.value == 30 and s.timeout.value == 1800 and "largest of 3" in s.timeout.detail


def test_fragment_that_does_not_parse_uses_literals(tmp_path):
    s = settings_of(tmp_path, '@app.function(gpu="H100:2", scaledown_window=600)\n')
    assert s.scaledown.value == 600 and s.scaledown.from_script and s.timeout.source == "default"


def test_scan_never_executes_the_script_or_sibling(tmp_path):
    marker = tmp_path / "PWNED"
    side = f"open({str(marker)!r}, 'w').write('x')\n"
    write(tmp_path, "kb.py", side + "SD = 2\n")
    s = settings_of(tmp_path, side + "import kb\nraise SystemExit(3)\n@app.function(scaledown_window=kb.SD)\n"
                                     "def f(): ...\n")
    assert s.scaledown.value == 2 and not marker.exists()


# ---- modal-run summary --------------------------------------------------------------------------------
def mkplan(script, args=None, **kw):
    kw.setdefault("minutes", 5)
    kw.setdefault("session_id", SESSION)
    kw.setdefault("settings", Settings(session_budget_usd=50))
    kw.setdefault("now", NOW)
    kw.setdefault("items", [])
    return modal_run.plan(script, args, cli=lambda: "modal", configured=lambda: True, **kw)


def test_timeout_cap_includes_gpu_count(tmp_path):
    p = mkplan(write(tmp_path, "a.py", 'import modal\napp = modal.App()\n'
                                       '@app.function(gpu="H100:2", timeout=100, scaledown_window=2)\ndef f(): ...\n'))
    assert p.cap_usd == pytest.approx(0.001192 * 2 * 100, abs=1e-4)
    text = modal_run.render(p)
    assert "x 2 GPUs x timeout 100 s" in text and f"${0.001192 * 200:.3f} per function call" in text
    assert any("longer than timeout=100 s" in w for w in p.warnings)  # 5 min expected > 100 s timeout


def test_unreadable_values_are_said_in_the_summary(tmp_path):
    p = mkplan(write(tmp_path, "a.py", 'import modal, os\napp = modal.App()\n'
                                       '@app.function(gpu="L40S", scaledown_window=int(os.environ["S"]), '
                                       'timeout=int(os.environ["T"]))\ndef f(): ...\n'))
    assert p.ok and p.scaledown_sec == 60 and p.est_sec == 5 * 60 + 60 and p.cap_usd is None
    assert "scaledown 60 s (A, Modal default)" in p.est_detail
    text = modal_run.render(p)
    assert "fell back to Modal's default 60 s" in text and "Hard cap:   unknown" in text
    assert any("hard cap per call is not known" in w for w in p.warnings)


def test_klein_numbers_with_script_scaledown(tmp_path):
    """8 images on L40S, the shape of the first gated run (#21/#22): the tail drops from 60 s to the script's 2 s."""
    items = [Timing("generate", 1.3, "Modal L40S", workload="image-flux2-klein-4b-1024", results=1, warm=True),
             Timing("startup", 23.0, "Modal L40S", workload="image-flux2-klein-4b-1024")]
    write(tmp_path, "kb.py", "SCALEDOWN_SEC = 2\nTIMEOUT_SEC = 1200\n")
    s = write(tmp_path, "app.py", 'import modal\nimport kb\napp = modal.App()\n'
                                  '@app.function(gpu="L40S", timeout=kb.TIMEOUT_SEC, scaledown_window=kb.SCALEDOWN_SEC)\n'
                                  'def f(): ...\n')
    p = mkplan(s, minutes=None, workload="image-flux2-klein-4b-1024", count=8, items=items)
    old = mkplan(write(tmp_path, "old.py", '@app.function(gpu="L40S")\n'), minutes=None,
                 workload="image-flux2-klein-4b-1024", count=8, items=items)
    assert p.est_sec == pytest.approx(old.est_sec - 58, abs=0.2)
    assert p.est_usd == pytest.approx(old.est_usd - L40S * 58, abs=2e-4)
    assert p.cap_usd == pytest.approx(L40S * 1200, abs=1e-4)


# ---- estimate --script --------------------------------------------------------------------------------
def _w():
    return A.load_workloads()["image-flux2-klein-4b-1024"]


def test_estimate_build_uses_given_scaledown():
    items = [Timing("generate", 1.3, "Modal L40S", workload="image-flux2-klein-4b-1024", results=1, warm=True)]
    base = estimate.build(_w(), [], True, count=8, items=items, backend="modal")
    sd = modal_script.Setting("scaledown_window", 2.0, "script", "scaledown_window=2 s").figure()
    new = estimate.build(_w(), [], True, count=8, items=items, backend="modal", modal_scaledown=sd,
                         modal_timeout_sec=1200)
    b = {r.gpu: r for r in base.rows}
    n = {r.gpu: r for r in new.rows}
    assert n["Modal L40S"].total_usd == pytest.approx(b["Modal L40S"].total_usd - L40S * 58, abs=1e-6)
    assert any("scaledown_window 2 s (scaledown_window=2 s (from the script))" in x for x in new.notes)
    assert any("timeout=1200 s is the hard cap per Modal function call" in x for x in new.notes)
    assert any("scaledown_window 60 s (A)" in x for x in base.notes)


def test_cmd_estimate_script_modal_backend(tmp_path, capsys):
    s = write(tmp_path, "app.py", 'import modal\napp = modal.App()\n'
                                  '@app.function(gpu="L40S", scaledown_window=2, timeout=1200)\ndef f(): ...\n')
    assert cli.main(["estimate", "--workload", "image-flux2-klein-4b-1024", "--count", "8", "--backend", "modal",
                     "--script", s]) == 0
    out = capsys.readouterr().out
    assert "scaledown_window=2 s (from the script)" in out and "timeout=1200 s is the hard cap" in out
    assert cli.main(["estimate", "--workload", "image-flux2-klein-4b-1024", "--backend", "modal",
                     "--script", str(tmp_path / "nope.py")]) == 2


# ---- --input -----------------------------------------------------------------------------------------
SRC = 'import modal\napp = modal.App()\n@app.function(gpu="L40S", timeout=600, scaledown_window=2)\ndef f(): ...\n'
CONTENT = "SECRET-JOB-CONTENT do not show\n"


def runner(argv, on_line):
    return 0


def test_input_change_after_dry_run_voids_the_approval(tmp_path):
    s = write(tmp_path, "app.py", SRC)
    jobs = write(tmp_path, "jobs.json", CONTENT)
    p = mkplan(s, ["--jobs", jobs], inputs=[jobs])
    guard.mint("modal", SESSION, now=NOW)
    assert modal_run.bind_approval(p, SESSION, now=NOW) is not None
    Path(jobs).write_text(CONTENT + "one more job\n", encoding="utf-8")  # edited after the summary
    p2 = mkplan(s, ["--jobs", jobs], inputs=[jobs])
    assert p2.fingerprint != p.fingerprint
    with pytest.raises(guard.TokenError, match="different run"):
        modal_run.execute(p2, session_id=SESSION, now=NOW, runner=runner, echo=lambda x: None)
    Path(jobs).write_text(CONTENT, encoding="utf-8")  # back to the approved bytes: same run again
    p3 = mkplan(s, ["--jobs", jobs], inputs=[jobs])
    assert p3.fingerprint == p.fingerprint
    assert modal_run.execute(p3, session_id=SESSION, now=NOW, runner=runner, echo=lambda x: None).status == "DONE"


def test_input_is_part_of_the_fingerprint_and_order_free(tmp_path):
    s = write(tmp_path, "app.py", SRC)
    a, b = write(tmp_path, "a.txt", "a"), write(tmp_path, "b.txt", "b")
    assert mkplan(s).fingerprint != mkplan(s, inputs=[a]).fingerprint
    assert mkplan(s, inputs=[a, b]).fingerprint == mkplan(s, inputs=[b, a]).fingerprint
    bad = mkplan(s, inputs=[str(tmp_path / "missing.json")])
    assert not bad.ok and any("missing.json: not a file" in x for x in bad.problems)


def test_summary_shows_name_and_size_never_contents(tmp_path, monkeypatch, capsys):
    s = write(tmp_path, "app.py", SRC)
    jobs = write(tmp_path, "jobs.json", CONTENT)
    p = mkplan(s, inputs=[jobs])
    text = modal_run.render(p)
    assert f"Inputs:     {jobs} ({Path(jobs).stat().st_size} B)" in text and "voids it" in text
    blob = text + json.dumps(p.to_dict()) + "\n".join(p.warnings)
    assert "SECRET-JOB-CONTENT" not in blob
    guard.mint("modal", SESSION, now=NOW)
    modal_run.bind_approval(p, SESSION, now=NOW)
    modal_run.execute(p, session_id=SESSION, now=NOW, runner=runner, echo=lambda x: None)
    assert "SECRET-JOB-CONTENT" not in Ledger().path.read_text(encoding="utf-8")
    # CLI --dry-run (json and text) and the hook's ask text
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    monkeypatch.setattr(modal_run, "modal_cli", lambda: "modal")
    monkeypatch.setattr(modal_run, "modal_configured", lambda: True)
    assert cli.main(["modal-run", s, "--minutes", "5", "--input", jobs, "--dry-run"]) == 0
    assert cli.main(["modal-run", s, "--minutes", "5", "--input", jobs, "--dry-run", "--json"]) == 0
    out = capsys.readouterr().out
    assert "jobs.json" in out and "SECRET-JOB-CONTENT" not in out
    assert "SECRET-JOB-CONTENT" not in cli.explain_spend("modal-run", [s, "--minutes", "5", "--input", jobs], SESSION)


def test_explain_spend_matches_only_with_the_same_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(modal_run, "modal_cli", lambda: "modal")
    monkeypatch.setattr(modal_run, "modal_configured", lambda: True)
    s = write(tmp_path, "app.py", SRC)
    jobs = write(tmp_path, "jobs.json", CONTENT)
    p = modal_run.plan(s, [], minutes=5, session_id=SESSION, settings=Settings(), inputs=[jobs])
    guard.mint("modal", SESSION)
    modal_run.bind_approval(p, SESSION)
    assert "matches the approved summary" in cli.explain_spend("modal-run", [s, "--minutes", "5", "--input", jobs],
                                                               SESSION)
    assert "does NOT match" in cli.explain_spend("modal-run", [s, "--minutes", "5"], SESSION)


def test_parse_repeatable_input():
    a = cli.parse_args(["modal-run", "app.py", "--input", "a.json", "--input", "b.csv", "--minutes", "1", "--", "x"])
    assert a.inputs == ["a.json", "b.csv"] and a.script_args == ["x"]
    assert cli.parse_args(["modal-run", "app.py"]).inputs == []


def test_warns_about_script_arg_files_not_passed_with_input(tmp_path):
    s = write(tmp_path, "app.py", SRC)
    jobs = write(tmp_path, "jobs.json", CONTENT)
    p = mkplan(s, ["--jobs", jobs, f"--out={jobs}", "--hf-token", jobs])
    w = [x for x in p.warnings if "not passed with --input" in x]
    assert len(w) == 1 and jobs in w[0] and "SECRET-JOB-CONTENT" not in w[0]
    assert not any("not passed with --input" in x for x in mkplan(s, ["--jobs", jobs], inputs=[jobs]).warnings)
