"""Issue 13: Modal benchmark for FLUX.2 [klein] 4B (dogfood/modal_klein4b) and Modal timings in estimate.
Pure Python only: modal, torch and diffusers are never imported, nothing is sent anywhere."""

import importlib.util
import json
import statistics
import sys
from pathlib import Path

import pytest

from moni_pod import assumptions as A
from moni_pod import catalog, cli, estimate, timings

DIR = Path(__file__).resolve().parent.parent / "dogfood" / "modal_klein4b"


def _load():
    spec = importlib.util.spec_from_file_location("klein_bench", DIR / "klein_bench.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


kb = _load()


# ---- the helper module stays importable without modal / torch ---------------------------------------------
def test_helpers_import_no_modal_or_torch():
    src = (DIR / "klein_bench.py").read_text(encoding="utf-8")
    for bad in ("import modal", "import torch", "from diffusers", "import diffusers"):
        assert bad not in src
    assert "torch" not in sys.modules  # loading kb above did not pull it in


def test_modal_app_compiles():
    src = (DIR / "modal_app.py").read_text(encoding="utf-8")
    compile(src, "modal_app.py", "exec")  # syntax only; importing it needs modal


# ---- settings match the repo and dogfood #10 -------------------------------------------------------------
def test_model_and_include_match_workload():
    w = A.BUILTIN[kb.WORKLOAD]
    assert w.model == kb.MODEL and tuple(w.model_include) == kb.MODEL_INCLUDE
    assert (kb.WIDTH, kb.HEIGHT, kb.STEPS, kb.GUIDANCE, kb.LORA_SCALE, kb.COUNT) == (1024, 1024, 4, 1.0, 1.0, 37)
    assert kb.SETTINGS_NOTE == "1024px 4 steps cfg 1.0 lora 1.0 bf16"  # gen.py's note, so notes line up


def test_version_pins():
    assert kb.TORCH == "torch==2.14.1+cu126" and kb.TORCH_INDEX.endswith("/cu126") and kb.PYTHON == "3.12"
    pins = set(kb.PIP_PINS)
    for p in ("transformers==5.27.0", "peft==0.22.0", "accelerate==1.16.0", "safetensors==0.8.0",
              "huggingface-hub==2.6.0", "hf-xet==1.8.2"):
        assert p in pins
    assert any(p.endswith("@7db8167bea15e9ee2db2dc23d0436ddfa6f719a8") and p.startswith("diffusers @ git+")
               for p in pins)


def test_gpu_table_mirrors_moni_pod_modal_table():
    ours = {g.gpu_arg: (g.name, g.usd_per_sec.value) for g in A.MODAL_GPUS}
    assert kb.MODAL_GPUS == ours
    assert kb.gpu_name("L40S") == "Modal L40S" and kb.gpu_name("A100-80GB") == "Modal A100 80GB"
    assert {r.gpu for r in estimate.build(A.BUILTIN[kb.WORKLOAD], [], True, count=1, items=[],
                                          backend="modal").rows} == {kb.gpu_name(g) for g in kb.MODAL_GPUS}
    with pytest.raises(ValueError):
        kb.gpu_name("RTX 4090")
    assert kb.DEFAULT_GPU == "L40S" and 2 <= kb.SCALEDOWN_SEC <= 3600 and kb.TIMEOUT_SEC <= 1800


# ---- dummy prompts ----------------------------------------------------------------------------------------
def test_dummy_jobs_unique_and_long_enough():
    jobs = kb.dummy_jobs()
    assert len(jobs) == 37
    assert len({j["id"] for j in jobs}) == 37 and len({j["seed"] for j in jobs}) == 37
    assert len({j["prompt"] for j in jobs}) == 37
    assert all(len(j["prompt"]) >= 40 and isinstance(j["seed"], int) for j in jobs)
    assert kb.dummy_jobs() == jobs  # deterministic: same seeds every run
    assert [j["id"] for j in kb.dummy_jobs(2)] == ["dummy_01", "dummy_02"]
    for bad in (0, 38):
        with pytest.raises(ValueError):
            kb.dummy_jobs(bad)


# ---- LoRA tensor filter (gen.py, dogfood #10) -------------------------------------------------------------
def test_lora_filter_keeps_attention_and_ff_only():
    keep = [f"transformer.transformer_blocks.{i}.attn.to_q.lora_A.weight" for i in range(80)] + \
           [f"transformer.single_transformer_blocks.{i}.ff.net.0.proj.lora_B.weight" for i in range(80)]
    drop = [f"transformer.{s}.lora_{ab}.weight" for s in kb.LORA_SKIP for ab in "AB"]  # 6 x 2 = 12
    state = {k: object() for k in keep + drop}
    assert len(state) == 172
    out = kb.filter_lora(state)
    assert len(out) == 160 and set(out) == set(keep)
    assert set(kb.LORA_SKIP) == {"modulation", "context_embedder", "x_embedder", "time_guidance", "norm_out",
                                 "proj_out"}
    assert not kb.lora_keep("transformer_blocks.0.norm1.modulation.lin.lora_A.weight")


# ---- timings JSONL ----------------------------------------------------------------------------------------
def fake_result(gpu_arg="L40S", downloads=True, n=5):
    imgs = [{"id": f"dummy_{i + 1:02d}", "seed": 130000 + 7 * i, "seconds": 3.0 if i == 0 else 1.0 + 0.1 * i,
             "warm": i > 0} for i in range(n)]
    dls = [{"repo": kb.MODEL, "seconds": 160.0, "bytes": 15_980_000_000},
           {"repo": kb.LORA, "seconds": 4.0, "bytes": 330_000_000}] if downloads else []
    return {"gpu_arg": gpu_arg, "device": "NVIDIA L40S", "downloads": dls, "startup": {"load_sec": 42.5},
            "images": imgs, "errors": [], "import_to_entry_sec": 0.5, "entry_wall": 1000.0, "function_sec": 220.0}


def test_timing_lines_import_cleanly_and_carry_no_prompt():
    res = fake_result()
    lines = kb.timing_lines(res)
    text = kb.to_jsonl(lines)
    got, errors = timings.parse_import(text)
    assert errors == []
    assert [t.phase for t in got] == ["download", "startup"] + ["generate"] * 5  # LoRA download left out
    assert all(t.gpu == "Modal L40S" for t in got)
    dl = got[0]
    assert dl.gb == pytest.approx(15.98) and dl.model == kb.MODEL and dl.seconds == 160.0
    st = got[1]
    assert st.workload == kb.WORKLOAD and st.seconds == 42.5 and "volume cold" in st.note
    gen = got[2:]
    assert [t.warm for t in gen] == [False, True, True, True, True]
    assert all(t.workload == kb.WORKLOAD and t.note == "1024px 4 steps cfg 1.0 lora 1.0 bf16, modal" for t in gen)
    prompts = [j["prompt"] for j in kb.dummy_jobs()]
    assert not any(p[:20] in text for p in prompts) and "dummy_" not in text  # no prompts, no ids
    warm = kb.timing_lines(fake_result(downloads=False))
    assert [x["phase"] for x in warm][0] == "startup" and "volume warm" in warm[0]["note"]


def test_summary_numbers():
    s = kb.summarize(fake_result(), call_wall=900.0, return_wall=1300.0)
    assert s["gpu"] == "Modal L40S" and s["first_image_sec"] == 3.0
    assert s["warm_median_sec"] == pytest.approx(statistics.median([1.1, 1.2, 1.3, 1.4]))
    assert s["call_to_entry_sec_approx"] == 100.0 and s["local_round_trip_sec"] == 400.0
    assert s["gpu_usd_function_time_lower_bound"] == pytest.approx(220 * 0.000553, abs=1e-4)
    assert s["volume"] == "cold" and s["downloads"][0]["gb"] == pytest.approx(15.98)


# ---- plain result across the Modal pickle boundary ---------------------------------------------------------
class FakeTorchVersion(str):  # stands in for torch.torch_version.TorchVersion (a str subclass)
    pass


class FakeFloat(float):
    pass


class FakeScalar:  # numpy / torch 0-d scalar: has .item()
    def item(self):
        return 2.5


def test_to_plain_strips_subclasses():
    import pickle
    raw = {"torch": FakeTorchVersion("2.14.1+cu126"), "sec": FakeFloat(1.5), "s": FakeScalar(), "ok": True,
           "n": 3, "none": None, "t": (1, FakeTorchVersion("x")), 7: "key", "obj": object}
    out = kb.to_plain(raw)
    assert type(out["torch"]) is str and out["torch"] == "2.14.1+cu126"
    assert type(out["sec"]) is float and out["s"] == 2.5 and out["ok"] is True and out["none"] is None
    assert out["t"] == [1, "x"] and type(out["t"][1]) is str and out["7"] == "key"
    assert isinstance(out["obj"], str)
    # no class from this test module survives: unpickling needs nothing beyond builtins
    assert b"FakeTorchVersion" not in pickle.dumps(out) and b"FakeFloat" not in pickle.dumps(out)
    assert json.loads(json.dumps(out)) == out


def test_result_line_round_trip_and_recover(tmp_path):
    res = fake_result()
    res["torch"] = FakeTorchVersion("2.14.1+cu126")
    line = kb.result_line(res)
    assert line.startswith("MONI_RESULT_JSON {") and "\n" not in line
    log = ("Building image...\n1/5 dummy_01 3.00 s\n"
           f"\x1b[32m{line}\x1b[0m\n"  # ANSI colour from the terminal is stripped
           "Stopping app - local entrypoint failed: DeserializationError\n")
    got = kb.parse_result_line(log)
    assert got["torch"] == "2.14.1+cu126" and got["images"] == fake_result()["images"]
    with pytest.raises(ValueError):
        kb.parse_result_line("no result here\n")

    log_file = tmp_path / "run.log"
    log_file.write_text(log, encoding="utf-8")
    out = tmp_path / "out"
    assert kb.main(["recover", str(log_file), str(out)]) == 0
    parsed, errors = timings.parse_import((out / "timings.jsonl").read_text(encoding="utf-8"))
    assert errors == [] and [t.phase for t in parsed] == ["download", "startup"] + ["generate"] * 5
    data = json.loads((out / "result.json").read_text(encoding="utf-8"))
    assert data["recovered_from_log"] is True and data["summary"]["first_image_sec"] == 3.0
    assert data["summary"]["call_to_entry_sec_approx"] is None and data["summary"]["local_round_trip_sec"] is None
    assert kb.main(["recover", str(log_file)]) == 2  # usage


def test_write_outputs_with_pngs(tmp_path):
    s = kb.write_outputs(fake_result(), tmp_path, 900.0, 1300.0, {"dummy_01": b"\x89PNG"})
    assert s["local_round_trip_sec"] == 400.0
    assert (tmp_path / "png" / "dummy_01.png").read_bytes() == b"\x89PNG"
    assert (tmp_path / "timings.jsonl").exists() and (tmp_path / "result.json").exists()


def test_modal_app_returns_json_string():
    src = (DIR / "modal_app.py").read_text(encoding="utf-8")
    assert '"result_json": json.dumps(res)' in src and "kb.to_plain(res)" in src and "kb.result_line(res)" in src
    assert 'json.loads(ret["result_json"])' in src
    assert '"torch": torch.__version__' not in src  # the TorchVersion that broke deserialization


# ---- estimate attributes Modal timings to Modal rows only (issue 13) --------------------------------------
L40S = "NVIDIA L40S"


def modal_items():
    got, errors = timings.parse_import(kb.to_jsonl(kb.timing_lines(fake_result())))
    assert errors == []
    return got


def test_for_backend_split():
    rp_startup = timings.Timing(phase="startup", seconds=300, gpu=L40S, workload=kb.WORKLOAD)
    rp_dl = timings.Timing(phase="download", seconds=100, gpu=L40S, gb=16)
    items = modal_items() + [rp_startup, rp_dl]
    rp = timings.for_backend(items, "runpod")
    assert rp_startup in rp and rp_dl in rp and not any(timings.is_modal(t.gpu) for t in rp)
    md = timings.for_backend(items, "modal")
    assert rp_startup not in md and rp_dl not in md  # Modal-measured cold start wins
    assert sum(t.phase == "generate" for t in md) == 5
    other = timings.Timing(phase="startup", seconds=99, gpu=L40S, workload="other-workload")
    assert other in timings.for_backend(items + [other], "modal")  # no Modal startup for that workload


def test_estimate_uses_modal_timings_for_modal_rows():
    w = A.BUILTIN[kb.WORKLOAD]
    rp_startup = timings.Timing(phase="startup", seconds=300, gpu=L40S, workload=kb.WORKLOAD)
    items = modal_items() + [rp_startup]
    off = [catalog.GpuOffer(L40S, 48, {"SECURE": 1.09, "COMMUNITY": None}, {"SECURE": "HIGH", "COMMUNITY": None})]
    e = estimate.build(w, off, True, count=37, items=items, backend="all", session_budget=2.0)
    m = next(r for r in e.rows if r.gpu == "Modal L40S")
    assert m.sec_per_result.tag == "measured" and m.sec_per_result.value == pytest.approx(1.25)  # warm median
    assert "Modal L40S" in m.sec_per_result.source
    dl_m = 15.98 / (15.98 / 160)  # measured Modal throughput
    assert m.total_sec.value == pytest.approx(dl_m + 42.5 + 37 * 1.25)
    # Issue 21 B: a Modal download of this very model at the same size is a measurement of its download time (M);
    # before 0.3.2 the listed 15.98 GB size kept it "A".
    assert m.total_sec.tag == "measured"
    rp = next(r for r in e.rows if r.gpu == L40S)
    assert rp.sec_per_result is None  # a Modal run never stands in for a RunPod L40S
    assert e.startup_sec.value == 300  # RunPod's cold start ignores the Modal startup
    assert e.download_sec.tag == "assumed"  # ... and the Modal download
    assert any("MODAL rows use the cold start measured on Modal" in n for n in e.notes)
    l4 = next(r for r in e.rows if r.gpu == "Modal L4")
    assert l4.sec_per_result is None  # not scaled from a Modal measurement (no RunPod reference for klein)
    e2 = estimate.build(w, [], True, count=37, items=items, backend="modal", session_budget=2.0)
    assert e2.startup_sec.value == 42.5 and e2.download_sec.value == pytest.approx(160)


# ---- issue 13 text: payment method, usage limit, credit setting --------------------------------------------
def test_list_modal_states_payment_method_and_usage_limit(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_client", lambda: (_ for _ in ()).throw(AssertionError("no key needed")))
    assert cli.main(["list", "--backend", "modal"]) == 0
    out = capsys.readouterr().out
    assert "only with a payment method on file" in out and "$1/month" in out
    assert "$42.50" in out and "lower it to $30" in out and "raises it automatically" in out
    assert "h on $30" in out and "11.2h" in out


def test_modal_credit_setting_changes_hours_column(isolated_home, capsys):
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "config.json").write_text(json.dumps({"modal_monthly_credit_usd": 1}), encoding="utf-8")
    assert cli.main(["list", "--backend", "modal"]) == 0
    out = capsys.readouterr().out
    assert "h on $1" in out and "your monthly Modal credit of $1" in out
    assert "0.4h" in out  # A100 80GB: $1 / $2.69/h
    assert cli.main(["list", "--backend", "modal", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["monthly_credit_usd"] == 1.0
    assert next(g for g in data["gpus"] if g["name"] == "A100 80GB")["starter_credit_hours"] == 0.4


def test_estimate_all_notes_payment_method():
    e = estimate.build(A.BUILTIN[kb.WORKLOAD], [], True, count=37, items=[], backend="all", session_budget=2.0)
    assert A.MODAL_CREDIT_NOTE in e.notes
    assert "Note: Modal's $30/month Starter credit applies only with a payment method" in estimate.render(e)
    e_rp = estimate.build(A.BUILTIN[kb.WORKLOAD], [], True, count=37, items=[], backend="runpod")
    assert A.MODAL_CREDIT_NOTE not in e_rp.notes
