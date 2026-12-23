"""Issue 13: Modal benchmark for Stable Audio 3 (dogfood/modal_audio_sa3), reproducing the #9 RunPod A40 runs.
Pure Python only: modal, torch and stable_audio_3 are never imported, nothing is sent anywhere."""

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from moni_pod import assumptions as A
from moni_pod import timings

DIR = Path(__file__).resolve().parent.parent / "dogfood" / "modal_audio_sa3"


def _load():
    spec = importlib.util.spec_from_file_location("sa3_bench", DIR / "sa3_bench.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sb = _load()


# ---- the helper module stays importable without modal / torch ---------------------------------------------
def test_helpers_import_no_modal_or_torch():
    src = (DIR / "sa3_bench.py").read_text(encoding="utf-8")
    for bad in ("import modal", "import torch", "import stable_audio_3", "from stable_audio_3"):
        assert bad not in src
    assert "torch" not in sys.modules and "stable_audio_3" not in sys.modules


def test_modal_app_compiles_and_keeps_the_lessons():
    src = (DIR / "modal_app.py").read_text(encoding="utf-8")
    compile(src, "modal_app.py", "exec")  # syntax only; importing it needs modal
    assert '"result_json": json.dumps(res)' in src and "sb.to_plain(res)" in src and "sb.result_line(res)" in src
    assert 'json.loads(ret["result_json"])' in src
    assert '"torch": torch.__version__' not in src
    # offline before the library (and huggingface_hub) is imported in the generating process
    assert src.index('os.environ["HF_HUB_OFFLINE"] = "1"') < src.index("import stable_audio_3")
    assert "return sr, w" in src  # generate() takes (sample_rate, waveform), not torchaudio.load's order
    assert "max_containers=1" in src and "required_keys=[\"HF_TOKEN\"]" in src
    assert "mc.ModelConfig.resolve = _local" in src and "C.T5GemmaConditioner.__init__ = _init" in src
    assert "python_version=sb.PYTHON" in src and "uv_pip_install(sb.FLASH_ATTN_PIN)" in src
    assert '"flash_attn_wheel": sb.FLASH_ATTN_WHEEL' in src and '"python_9": sb.PYTHON_9' in src


# ---- settings match the repo and dogfood #9 --------------------------------------------------------------
def test_models_and_include_match_workloads():
    sfx, music = A.BUILTIN[sb.WORKLOAD_SFX], A.BUILTIN[sb.WORKLOAD_MUSIC]
    assert sfx.model == sb.MODELS["small-sfx"] and music.model == sb.MODELS["medium"]
    assert tuple(sfx.model_include) == sb.MODEL_INCLUDE == tuple(music.model_include)
    assert {"model.safetensors", "model_config.json", "t5gemma-b-b-ul2/*"} <= set(sb.MODEL_INCLUDE)
    assert sb.workload_for_model("small-sfx") == sb.WORKLOAD_SFX and sb.workload_for_model("medium") == sb.WORKLOAD_MUSIC


def test_version_pins():
    assert re.fullmatch(r"[0-9a-f]{40}", sb.SA3_SHA) and sb.SA3_PIN.endswith("@" + sb.SA3_SHA)
    assert sb.SA3_PIN.startswith("stable-audio-3 @ git+https://github.com/Stability-AI/stable-audio-3")
    # Modal (client >= 1.7, Image builder 2026.10) refuses 3.10 images; 3.11 is the lowest both sides accept
    assert sb.PYTHON == "3.11" and sb.PYTHON_9 == "3.10.20" and sb.TORCH_INDEX.endswith("/cu126")
    assert sb.TORCH_PINS == ("torch==2.7.1+cu126", "torchaudio==2.7.1+cu126")
    base, wheel = sb.FLASH_ATTN_WHEEL.rsplit("/", 1)
    assert wheel == "flash_attn-2.6.3+cu126torch2.7-cp311-cp311-linux_x86_64.whl"  # #9's wheel, cp311 build
    assert base.endswith("/flash-attention-prebuild-wheels/releases/download/v0.7.16")  # same release as #9
    assert sb.FLASH_ATTN_WHEEL_9 == wheel.replace("cp311", "cp310")  # only the Python tag differs from #9
    py_tag = "cp" + sb.PYTHON.replace(".", "")
    assert f"-{py_tag}-{py_tag}-" in wheel and sb.FLASH_ATTN_VERSION == wheel.split("-")[1].split("+")[0]
    assert sb.FLASH_ATTN_PIN.startswith("flash-attn @ https://") and sb.FLASH_ATTN_PIN.endswith(wheel)
    assert "numpy==2.2.6" in sb.PIP_PINS  # #9's numpy, kept on 3.11
    assert "transformers==5.8.0" in sb.PIP_PINS and "huggingface-hub==1.7.1" in sb.PIP_PINS
    assert sb.GENERATE_DEFAULTS == {"steps": 8, "cfg_scale": 1.0, "duration_padding_sec": 6.0, "batch_size": 1}
    assert sb.MODEL_HALF is True


def test_gpu_and_limits():
    assert sb.DEFAULT_GPU == "A10" and sb.gpu_name("A10") == "Modal A10" and sb.gpu_name("L40S") == "Modal L40S"
    assert sb.MODAL_GPUS == {g.gpu_arg: (g.name, g.usd_per_sec.value) for g in A.MODAL_GPUS}
    with pytest.raises(ValueError):
        sb.gpu_name("A40")  # Modal has no A40 (the #9 GPU)
    assert sb.TIMEOUT_SEC <= 1800 and 2 <= sb.SCALEDOWN_SEC <= 3600
    assert sb.SECRET == "huggingface-secret" and sb.VOLUME != "moni-pod-klein4b-cache"


# ---- job sets ----------------------------------------------------------------------------------------------
def test_default_job_sets_match_9():
    jobs = sb.job_sets()
    sfx = [j for j in jobs if j["set"] == "sfx"]
    music = [j for j in jobs if j["set"] == "music"]
    assert len(jobs) == 17 and [j["set"] for j in jobs] == ["sfx"] * 11 + ["music"] * 6  # small first
    assert [j["duration"] for j in sfx] == [2] * 6 + [3] * 5
    assert [j["duration"] for j in music] == [120] * 6
    assert all(j["model"] == "small-sfx" and j["workload"] == sb.WORKLOAD_SFX for j in sfx)
    assert all(j["model"] == "medium" and j["workload"] == sb.WORKLOAD_MUSIC for j in music)
    assert all(j["noise"] is None for j in jobs)
    assert sb.models_for(jobs) == ["small-sfx", "medium"]
    assert sb.job_sets() == jobs  # deterministic: same seeds every run


def test_all_sets_unique_ids_seeds_prompts():
    jobs = sb.job_sets("a2a,sfx,music")
    assert [j["set"] for j in jobs] == ["sfx"] * 11 + ["music"] * 6 + ["a2a"] * 6  # RUN_ORDER, not input order
    for key in ("id", "seed", "prompt"):
        assert len({j[key] for j in jobs}) == 23
    assert all(isinstance(j["seed"], int) and len(j["prompt"]) >= 30 for j in jobs)
    assert sb.models_for(jobs) == ["small-sfx", "medium"]


def test_a2a_noise_split():
    a2a = sb.job_sets(("a2a",))
    assert [j["noise"] for j in a2a] == [0.7, 0.7, 0.7, 0.85, 0.85, 0.85]
    assert [j["duration"] for j in a2a] == [120] * 6 and all(j["model"] == "medium" for j in a2a)
    assert sb.A2A_INIT_SEC == 120


def test_smoke_and_parse_sets():
    smoke = sb.job_sets(("sfx", "music", "a2a"), smoke=True)
    assert [(j["set"], j["duration"]) for j in smoke] == [("sfx", 2), ("music", 120), ("a2a", 120)]
    assert sb.parse_sets(" music , sfx ") == ("sfx", "music")
    for bad in ("", "sfx,video", ","):
        with pytest.raises(ValueError):
            sb.parse_sets(bad)


def test_wav_size_and_gated_message():
    assert sb.wav_bytes(120) == 21_168_044 and round(sb.wav_bytes(120) / 2**20, 1) == 20.2
    assert sb.looks_gated("huggingface_hub.errors.GatedRepoError: 401 Client Error")
    assert not sb.looks_gated("ConnectionError: timed out")
    msg = sb.gated_message(sb.MODELS["medium"])
    assert "https://huggingface.co/stabilityai/stable-audio-3-medium" in msg and "huggingface-secret" in msg


# ---- timings JSONL ----------------------------------------------------------------------------------------
def fake_result(gpu_arg="A10", downloads=True, a2a=True):
    items = []
    for set_, n, dur, cold, warm in (("sfx", 11, None, 1.4, 0.4), ("music", 6, 120, 2.6, 1.8),
                                     ("a2a", 6 if a2a else 0, 120, None, 2.6)):
        for i in range(n):
            d = dur if dur else (2 if i < 6 else 3)
            is_warm = set_ == "a2a" or i > 0
            items.append({"set": set_, "workload": sb.WORKLOAD_SFX if set_ == "sfx" else sb.WORKLOAD_MUSIC,
                          "model": "small-sfx" if set_ == "sfx" else "medium", "id": f"{set_}_{i + 1:02d}",
                          "seed": 90000 + i, "duration": d, "noise": (0.7 if i < 3 else 0.85) if set_ == "a2a" else None,
                          "seconds": warm + 0.01 * i if is_warm else cold, "warm": is_warm})
    dls = [{"repo": sb.MODELS["small-sfx"], "seconds": 20.0, "bytes": 3_490_000_000},
           {"repo": sb.MODELS["medium"], "seconds": 60.0, "bytes": 10_450_000_000}] if downloads else []
    return {"gpu_arg": gpu_arg, "device": "NVIDIA A10", "downloads": dls,
            "startup": {"import_sec": 8.0, "load_sec": {"small-sfx": 6.0, "medium": 14.0}},
            "items": items, "errors": [], "import_to_entry_sec": 0.5, "entry_wall": 1000.0, "function_sec": 300.0}


def test_timing_lines_import_cleanly_and_carry_no_prompt():
    text = sb.to_jsonl(sb.timing_lines(fake_result()))
    got, errors = timings.parse_import(text)
    assert errors == []
    assert [t.phase for t in got] == ["download"] * 2 + ["startup"] * 2 + ["generate"] * 17  # a2a left out
    assert all(t.gpu == "Modal A10" for t in got)
    assert [t.gb for t in got[:2]] == [pytest.approx(3.49), pytest.approx(10.45)]
    st = {t.workload: t for t in got if t.phase == "startup"}
    assert st[sb.WORKLOAD_SFX].seconds == 14.0 and st[sb.WORKLOAD_MUSIC].seconds == 22.0  # import + load
    assert "volume cold" in st[sb.WORKLOAD_MUSIC].note
    gen = [t for t in got if t.phase == "generate"]
    assert [t.warm for t in gen[:11]] == [False] + [True] * 10 and [t.warm for t in gen[11:]] == [False] + [True] * 5
    assert gen[0].note == "2 s audio 8 steps cfg 1 fp16, modal" and gen[11].note == "120 s audio 8 steps cfg 1 fp16, modal"
    assert {t.workload for t in gen} == {sb.WORKLOAD_SFX, sb.WORKLOAD_MUSIC}
    prompts = [j["prompt"] for j in sb.job_sets("sfx,music,a2a")]
    assert not any(p[:20] in text for p in prompts) and "sfx_" not in text and "music_" not in text
    warm = sb.timing_lines(fake_result(downloads=False))
    assert warm[0]["phase"] == "startup" and "volume warm" in warm[0]["note"]


def test_summary_numbers():
    s = sb.summarize(fake_result(), call_wall=900.0, return_wall=1350.0)
    assert s["gpu"] == "Modal A10" and set(s["sets"]) == {"sfx", "music", "a2a"}
    assert s["sets"]["sfx"]["first_sec"] == 1.4 and s["sets"]["sfx"]["ok"] == 11
    assert s["sets"]["music"]["warm_median_sec"] == pytest.approx(1.83)
    assert s["sets"]["a2a"]["first_sec"] is None and s["sets"]["a2a"]["ref_9_a40"]["warm_sec"] == [2.50, 2.54]
    assert s["call_to_entry_sec_approx"] == 100.0 and s["local_round_trip_sec"] == 450.0
    assert s["gpu_usd_function_time_lower_bound"] == pytest.approx(300 * 0.000275, abs=1e-4)
    assert s["startup_load_sec"] == {"small-sfx": 6.0, "medium": 14.0} and s["volume"] == "cold"
    assert "a2a" not in sb.summarize(fake_result(a2a=False), None, None)["sets"]


def test_result_line_round_trip_and_recover(tmp_path):
    res = fake_result()
    line = sb.result_line(res)
    assert line.startswith("MONI_RESULT_JSON {") and "\n" not in line
    log = ("Building image...\nsfx 1/11 sfx_01 2 s audio: 1.40 s\n"
           f"\x1b[32m{line}\x1b[0m\n"
           "Stopping app - local entrypoint failed: DeserializationError\n")
    log_file = tmp_path / "run.log"
    log_file.write_text(log, encoding="utf-8")
    out = tmp_path / "out"
    assert sb.main(["recover", str(log_file), str(out)]) == 0
    parsed, errors = timings.parse_import((out / "timings.jsonl").read_text(encoding="utf-8"))
    assert errors == [] and len(parsed) == 21
    data = json.loads((out / "result.json").read_text(encoding="utf-8-sig"))
    assert data["recovered_from_log"] is True and data["summary"]["sets"]["music"]["first_sec"] == 2.6
    assert data["summary"]["local_round_trip_sec"] is None
    assert sb.main(["recover", str(log_file)]) == 2  # usage


def test_write_outputs_with_wavs(tmp_path):
    s = sb.write_outputs(fake_result(), tmp_path, 900.0, 1300.0, {"music_01": b"RIFF"})
    assert s["local_round_trip_sec"] == 400.0
    assert (tmp_path / "wav" / "music_01.wav").read_bytes() == b"RIFF"
    assert (tmp_path / "timings.jsonl").exists() and (tmp_path / "result.json").exists()
