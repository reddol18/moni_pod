"""`moni-pod advise` (issue 21 B): RunPod vs Modal from a usage plan. Mocks and temp dirs only."""

import builtins
import json
import os
from pathlib import Path

import pytest

from moni_pod import advise, cli, estimate
from moni_pod import assumptions as A
from moni_pod.assumptions import assumed
from moni_pod.catalog import GpuOffer
from moni_pod.timings import Timing, Timings

L40S_MODAL_RATE = 0.000553 * 3600  # $/h, static table

WL = A.Workload(id="wl-test", title="test workload", unit="image", min_vram_gb=assumed(13, "test"),
                model="org/model", model_gb=assumed(10, "test listing"), startup_sec=None, dtype="fp16")


def items():
    return [
        Timing(phase="generate", seconds=1.0, gpu="NVIDIA L40S", workload="wl-test", warm=True),
        Timing(phase="startup", seconds=50, gpu="NVIDIA L40S", workload="wl-test"),
        Timing(phase="download", seconds=50, gpu="NVIDIA L40S", model="org/model", gb=10),
        Timing(phase="generate", seconds=1.0, gpu="Modal L40S", workload="wl-test", warm=True),
        Timing(phase="startup", seconds=20, gpu="Modal L40S", workload="wl-test"),
        Timing(phase="download", seconds=20, gpu="Modal L40S", model="org/model", gb=10),
    ]


def offers(rate=1.0):
    return [GpuOffer("NVIDIA L40S", 48, {"SECURE": rate, "COMMUNITY": None}, {"SECURE": "HIGH", "COMMUNITY": None})]


@pytest.fixture(autouse=True)
def only_l40s(monkeypatch):
    """Modal table reduced to L40S so every number can be checked by hand."""
    monkeypatch.setattr(A, "MODAL_GPUS", [g for g in A.MODAL_GPUS if g.name == "L40S"])


BOTH = advise.Usability(True, True)


def build(**kw):
    args = dict(count=8, usable=BOTH, offers=offers(), items=items())
    args.update(kw)
    return advise.build(WL, **args)


# ---- numbers ---------------------------------------------------------------------------------
def test_both_usable_hand_values_and_break_even_found():
    a = build()
    rp, md = a.sides["runpod"], a.sides["modal"]
    # RunPod: pod start 7 + download 50 + startup 50 + 8 x 1 = 115 s wall; + 300 s idle tail billed at $1/h
    assert rp.wall_sec(8) == pytest.approx(115)
    assert rp.cost(8) == pytest.approx(415 / 3600)
    # Modal: container start 7 + download 20 (same model, measured) + load 20 + 8 x 1 = 55 s; + 60 s scaledown
    assert md.wall_sec(8) == pytest.approx(55)
    assert md.cost(8) == pytest.approx(L40S_MODAL_RATE * 115 / 3600)
    assert a.compared and a.recommended is md
    # 407 + N = 1.9908 (107 + N) -> N = 195.8: RunPod cheaper from 196 on
    assert a.break_even["flips"] == [{"n": 196, "winner_from_here": "runpod"}]
    assert a.break_even["winner_at_1"] == "modal"
    assert any("break-even at N=196" in r for r in a.reasons)
    assert 2 <= len(a.reasons) <= 4
    assert "Break-even: N=196 -> RunPod cheaper" in advise.render(a)


def test_break_even_none_in_range():
    a = build(offers=offers(rate=5.0))  # RunPod dearer per second and with more fixed time: never wins
    assert a.break_even["flips"] == [] and a.break_even["winner_at_1"] == "modal"
    assert "none in range N=1-10000" in advise.render(a)
    assert any("none in 1-10000" in r for r in a.reasons)


def test_runpod_numbers_match_estimate():
    """Pod start and idle tail are labelled additions; the rest is exactly estimate's RunPod row."""
    e = estimate.build(WL, offers(), True, count=8, items=items(), backend="runpod")
    row = next(r for r in e.rows if r.gpu == "NVIDIA L40S")
    rp = build().sides["runpod"]
    assert rp.wall_sec(8) - advise.RUNPOD_POD_START_SEC.value == pytest.approx(row.total_sec.value)


def test_modal_download_uses_the_same_model_measured_on_modal():
    """#22 gap: the Modal row used the throughput pooled over every model; now the model's own Modal download."""
    its = items() + [Timing(phase="download", seconds=100, gpu="Modal A10", model="org/other", gb=5)]
    e = estimate.build(WL, [], True, count=1, items=its, backend="modal")
    assert e.download_sec.value == pytest.approx(20) and e.download_sec.tag == "measured"
    # RunPod rows keep the pooled RunPod figure (unchanged logic)
    e_rp = estimate.build(WL, offers(), True, count=1, items=its, backend="runpod")
    assert e_rp.download_sec.value == pytest.approx(50) and e_rp.download_sec.tag == "assumed"


def test_modal_download_other_size_scales_by_own_throughput():
    its = [t for t in items() if not (t.phase == "download" and t.gpu == "Modal L40S")]
    its.append(Timing(phase="download", seconds=10, gpu="Modal L40S", model="org/model", gb=4))  # 0.4 GB/s
    e = estimate.build(WL, [], True, count=1, items=its, backend="modal")
    assert e.download_sec.value == pytest.approx(25) and e.download_sec.tag == "assumed"  # size assumed


# ---- usability ---------------------------------------------------------------------------------
def test_only_runpod_usable():
    a = build(usable=advise.Usability(True, False, [], ["no modal CLI"]))
    assert a.sides["modal"] is None and a.recommended is a.sides["runpod"]
    assert not a.compared and a.break_even is None
    assert any("no cross-backend comparison" in r and "no modal CLI" in r for r in a.reasons)
    assert "(no cross-backend comparison)" in advise.render(a)


def test_only_modal_usable():
    a = build(usable=advise.Usability(False, True, ["RUNPOD_API_KEY not found"], []), offers=[])
    assert a.sides["runpod"] is None and a.recommended.backend == "modal"
    assert any("only Modal is usable" in r for r in a.reasons)


def test_neither_usable():
    a = build(usable=advise.Usability(False, False, ["key missing"], ["cli missing", "not configured"]))
    assert a.recommended is None and a.sides == {"runpod": None, "modal": None}
    text = advise.render(a)
    assert "Neither RunPod nor Modal is usable" in text
    assert "RunPod: key missing" in text and "Modal: cli missing" in text and "Modal: not configured" in text


def test_runpod_error_falls_back_to_modal_only():
    a = build(runpod_error="could not read RunPod prices and stock: boom")
    assert a.sides["runpod"] is None and a.recommended.backend == "modal"
    assert any("boom" in e for e in a.errors)


# ---- filters -----------------------------------------------------------------------------------
def test_deadline_drops_slow_options():
    a = build(deadline_min=1.5)  # RunPod wall 115 s > 90 s; Modal 55 s fits
    assert a.sides["runpod"] is None
    assert a.recommended.backend == "modal"
    assert any("every runpod option was dropped" in d and "--deadline-min 1.5" in d for d in a.dropped["runpod"])
    assert "--deadline-min 1.5" in advise.render(a)


def test_deadline_drops_everything():
    a = build(deadline_min=0.5)
    assert a.recommended is None
    assert a.dropped["runpod"] and a.dropped["modal"]


def test_modal_timeout_from_script_drops(tmp_path):
    a = build(modal_timeout_sec=30, script="app.py")  # one call needs 48 s > 30 s
    assert a.sides["modal"] is None
    assert any("timeout=30" in d for d in a.dropped["modal"])


def test_model_cached_effect_and_hint():
    base = build()
    c = build(model_cached="modal")
    assert base.sides["modal"].wall_sec(8) - c.sides["modal"].wall_sec(8) == pytest.approx(20)
    assert base.sides["runpod"].cost(8) == pytest.approx(c.sides["runpod"].cost(8))  # RunPod untouched
    assert base.hint and "--model-cached modal" in base.hint
    assert c.hint is None
    r = build(model_cached="runpod")
    assert base.sides["runpod"].wall_sec(8) - r.sides["runpod"].wall_sec(8) == pytest.approx(50)
    both = build(model_cached="both")
    assert both.sides["runpod"].cached and both.sides["modal"].cached
    # with less Modal overhead, the break-even moves out: 407 + N = 1.9908 (87 + N) -> N = 236
    assert c.break_even["flips"][0]["n"] == 236
    assert "model cached (Modal Volume, no download)" in advise.render(c)


def test_bad_model_cached_value():
    with pytest.raises(estimate.EstimateError):
        build(model_cached="yes")


def test_runs_per_month_storage():
    a = build(runs_per_month=10, modal_credit=30)
    m = a.monthly
    rp = m["runpod"]
    assert rp["redownload_usd"] == pytest.approx(10 * 415 / 3600, abs=1e-4)
    assert rp["network_volume_usd_per_month"] == pytest.approx(0.7)  # 10 GB x $0.07
    assert rp["with_network_volume_usd"] == pytest.approx(10 * 365 / 3600 + 0.7, abs=1e-4)
    assert rp["cheaper"] == "re-download"
    md = m["modal"]
    first, later = L40S_MODAL_RATE * 115 / 3600, L40S_MODAL_RATE * 95 / 3600
    assert md["total_usd"] == pytest.approx(first + 9 * later, abs=1e-4)
    assert md["volume_usd_per_month"] == 0 and md["beyond_credit_usd"] == 0
    assert m["cheaper"] in ("runpod", "modal")
    text = advise.render(a)
    assert "Monthly (10 runs x 8 image(s))" in text and "cannot read what is left" in text
    assert any("cannot read how much of it is left" in n for n in a.notes)


def test_runs_per_month_volume_wins_with_many_runs():
    a = build(runs_per_month=2000, offers=offers(rate=3.0))
    assert a.monthly["runpod"]["cheaper"] == "network volume"


def test_over_session_budget_is_a_reason():
    a = build(count=5000, session_budget=0.5)
    assert any("over the session budget" in r for r in a.reasons)


# ---- tags and JSON -----------------------------------------------------------------------------
def test_every_number_is_tagged():
    a = build()
    d = a.to_dict()
    md = d["sides"]["modal"]
    tags = {p["name"]: p["tag"] for p in md["parts"]}
    assert tags == {"container start": "A", "model download": "M", "model load": "M"}
    assert md["sec_per_result"]["tag"] == "M" and md["tail"]["tag"] == "A"  # default scaledown is assumed
    assert md["wall_sec"]["tag"] == "A" and md["total_usd"]["tag"] == "A"
    rp = d["sides"]["runpod"]
    assert {p["name"]: p["tag"] for p in rp["parts"]} == {"pod start": "A", "model download": "A",
                                                          "dependency install + model load": "M"}
    text = advise.render(a)
    assert "model download 20s M" in text and "pod start 7s A" in text and "M = measured" in text


def test_script_scaledown_is_tagged_measured():
    a = build(modal_scaledown=A.Figure(2, "measured", "scaledown_window=2 (from the script)"), script="app.py")
    assert a.sides["modal"].tail[1].value == 2
    assert a.to_dict()["sides"]["modal"]["tail"]["tag"] == "M"


def test_json_shape():
    d = build(runs_per_month=4).to_dict()
    assert set(d) >= {"workload", "count", "runs_per_month", "deadline_min", "model_cached", "usable", "compared",
                      "sides", "dropped", "recommended", "break_even", "reasons", "notes", "monthly", "hint",
                      "read_only", "measured_alternative"}
    assert d["usable"] == {"runpod": {"usable": True, "missing": []}, "modal": {"usable": True, "missing": []}}
    assert d["recommended"]["backend"] == "modal" and d["recommended"]["start_with"] == "/moni-pod:modal-run"
    assert d["read_only"] is True
    json.dumps(d)  # serialisable


def test_measured_alternative_when_cheapest_is_assumed():
    rp_offers = offers() + [GpuOffer("NVIDIA L4", 24, {"SECURE": 0.1, "COMMUNITY": None},
                                     {"SECURE": "HIGH", "COMMUNITY": None})]
    a = build(offers=rp_offers)
    rp = a.sides["runpod"]
    assert rp.gpu == "NVIDIA L4" and rp.spr.tag == "assumed"  # scaled by TFLOPS from the L40S measurement
    alt = a.measured_alt["runpod"]
    assert alt.gpu == "NVIDIA L40S"
    assert "cheapest with a measured s/image: NVIDIA L40S SECURE" in advise.render(a)
    assert a.to_dict()["measured_alternative"]["runpod"]["gpu"] == "NVIDIA L40S"


# ---- detection: existence only, the token file is never opened ----------------------------------
def _guard_token_reads(monkeypatch):
    real_open = builtins.open

    def guarded(file, *a, **kw):
        assert ".modal.toml" not in str(file), "the Modal token file must never be opened"
        return real_open(file, *a, **kw)
    monkeypatch.setattr(builtins, "open", guarded)
    for name in ("open", "read_text", "read_bytes"):
        real = getattr(Path, name)

        def make(real=real):
            def g(self, *a, **kw):
                assert ".modal.toml" not in str(self), "the Modal token file must never be read"
                return real(self, *a, **kw)
            return g
        monkeypatch.setattr(Path, name, make())


def test_detect_never_reads_the_token_file(tmp_path, monkeypatch):
    home = tmp_path / "userhome"
    home.mkdir()
    (home / ".modal.toml").write_text("SECRET-DO-NOT-READ", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.setattr(advise.shutil, "which", lambda name: str(tmp_path / "modal.exe"))
    _guard_token_reads(monkeypatch)
    u = advise.detect()
    assert u.modal and not u.runpod  # conftest: no key anywhere
    assert any("RUNPOD_API_KEY" in m for m in u.runpod_missing)


def test_cli_advise_never_reads_the_token_file(tmp_path, monkeypatch, capsys):
    home = tmp_path / "userhome"
    home.mkdir()
    (home / ".modal.toml").write_text("SECRET-DO-NOT-READ", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(advise.shutil, "which", lambda name: str(tmp_path / "modal.exe"))
    Timings().add_many(items())
    wl_file = Path(os.environ["MONI_POD_HOME"]) / "workloads.json"
    wl_file.write_text(json.dumps({"workloads": [{"id": "wl-test", "unit": "image", "min_vram_gb": 13,
                                                  "model": "org/model", "model_gb": 10, "dtype": "fp16"}]}),
                       encoding="utf-8")
    _guard_token_reads(monkeypatch)
    rc = cli.main(["advise", "--workload", "wl-test", "--count", "8"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "SECRET" not in out
    assert "Usable: RunPod no" in out and "Modal yes" in out
    assert "no cross-backend comparison" in out


def test_detect_modal_missing_parts(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "nohome"))
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    u = advise.detect(key_present=lambda: True, cli=lambda: None)
    assert u.runpod and not u.modal
    assert len(u.modal_missing) == 2
    monkeypatch.setenv("MODAL_TOKEN_ID", "x")
    assert advise.detect(key_present=lambda: True, cli=lambda: "modal").modal


def test_find_modal_cli_in_uv_tool_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(advise.shutil, "which", lambda name: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "h"))
    monkeypatch.delenv("UV_TOOL_BIN_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert advise.find_modal_cli() is None
    td = tmp_path / "tools"
    sub = "Scripts" if os.name == "nt" else "bin"
    exe = td / "modal" / sub / ("modal.exe" if os.name == "nt" else "modal")
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setenv("UV_TOOL_DIR", str(td))
    assert advise.find_modal_cli() == str(exe)


# ---- CLI ---------------------------------------------------------------------------------------
class FakeClient:
    def list_gpu_types(self, cloud=None, count=1):
        return [{"id": "NVIDIA L40S", "memory": 48, "secure": True, "community": False,
                 "price": {"secure": 1.0, "community": 0}, "availability": "HIGH"}]


def _workload_file():
    Timings().add_many(items())
    (Path(os.environ["MONI_POD_HOME"]) / "workloads.json").write_text(json.dumps({"workloads": [
        {"id": "wl-test", "unit": "image", "min_vram_gb": 13, "model": "org/model", "model_gb": 10,
         "dtype": "fp16"}]}), encoding="utf-8")


def test_cli_json(capsys):
    _workload_file()
    args = cli.parse_args(["advise", "--workload", "wl-test", "--count", "8", "--runs-per-month", "3",
                           "--model-cached", "modal", "--json"])
    rc = cli.cmd_advise(args, client=FakeClient(), usable=BOTH)
    d = json.loads(capsys.readouterr().out)
    assert rc == 0 and d["compared"] and d["model_cached"] == "modal"
    assert d["sides"]["runpod"]["gpu"] == "NVIDIA L40S" and d["sides"]["modal"]["model_cached"] is True
    assert d["monthly"]["runs_per_month"] == 3


def test_cli_script_scaledown(tmp_path, capsys):
    _workload_file()
    app = tmp_path / "app.py"
    app.write_text("import modal\napp = modal.App()\n@app.function(gpu='L40S', scaledown_window=2, timeout=600)\n"
                   "def f():\n    pass\n", encoding="utf-8")
    args = cli.parse_args(["advise", "--workload", "wl-test", "--count", "8", "--script", str(app), "--json"])
    assert cli.cmd_advise(args, client=FakeClient(), usable=BOTH) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["sides"]["modal"]["tail"]["value"] == 2 and d["sides"]["modal"]["tail"]["tag"] == "M"


def test_cli_unknown_workload_and_missing_script(capsys):
    assert cli.main(["advise", "--workload", "nope"]) == 2
    assert "unknown workload" in capsys.readouterr().out
    _workload_file()
    args = cli.parse_args(["advise", "--workload", "wl-test", "--script", "missing.py"])
    assert cli.cmd_advise(args, client=FakeClient(), usable=BOTH) == 2
    assert "not a file" in capsys.readouterr().out
