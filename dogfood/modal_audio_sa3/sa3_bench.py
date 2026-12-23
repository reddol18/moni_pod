"""Pure helpers for the Modal Stable Audio 3 benchmark (issue 13, reproducing the dogfood #9 RunPod A40 runs).
No modal / torch / stable_audio_3 import here, so the unit tests (tests/test_modal_audio_sa3.py) and the local
entrypoint can use it without a GPU or a Modal account. The container gets this file and klein_bench.py next to
modal_app.py (Image.add_local_file -> /root).

Settings match the #9 sessions (gen.py in the sea-game project) so the timings compare: stable-audio-3 0.1.0 with
its generate() defaults (8 steps, cfg_scale 1.0, duration_padding_sec 6.0, library sampler/sigmas), model_half=True
(from_pretrained default, fp16), batch 1, sequential, fixed seed per item, 44.1 kHz stereo, no offload/compile.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

try:  # container: /root/klein_bench.py; locally: the sibling benchmark folder
    import klein_bench as _kb
except ImportError:  # pragma: no cover - depends on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "modal_klein4b"))
    import klein_bench as _kb

# Shared with the image benchmark: GPU table, pickle-safe result, the MONI_RESULT_JSON log line, JSONL writer.
MODAL_GPUS = _kb.MODAL_GPUS
gpu_name = _kb.gpu_name
usd_per_sec = _kb.usd_per_sec
to_plain = _kb.to_plain
result_line = _kb.result_line
parse_result_line = _kb.parse_result_line
RESULT_MARKER = _kb.RESULT_MARKER
to_jsonl = _kb.to_jsonl
NOTE_MAX = _kb.NOTE_MAX

# ---- what is benchmarked --------------------------------------------------------------------------------------
WORKLOAD_SFX = "sfx-stable-audio-3-small"  # moni-pod workload ids (assumptions.BUILTIN); 1 result = 1 clip
WORKLOAD_MUSIC = "music-stable-audio-3-medium"  # 1 result = 1 track (#9 tracks were 120 s)
# stable-audio-3 model name (stable_audio_3.model_configs.models) -> Hugging Face repo. Both are gated.
MODELS = {
    "small-sfx": "stabilityai/stable-audio-3-small-sfx",  # 3.49 GB
    "medium": "stabilityai/stable-audio-3-medium",  # 10.45 GB
}
# Same include filter as the moni-pod workloads (assumptions._SA3_INCLUDE): the files from_pretrained needs
# (model_config.json, model.safetensors, the T5Gemma encoder folder) plus the licence files.
MODEL_INCLUDE = ("model.safetensors", "model_config.json", "t5gemma-b-b-ul2/*", "LICENSE.md", "LICENSE_GEMMA.md",
                 "NOTICE")
T5_SUBFOLDER = "t5gemma-b-b-ul2"

# #9 installed stable-audio-3 from git main without pinning a commit. This is main on 2026-12-23
# (`git ls-remote https://github.com/Stability-AI/stable-audio-3 HEAD`, commit dated 2026-11-25).
SA3_SHA = "4007b6f2987bcb760626c2b4ae3e3541753984e9"
SA3_PIN = f"stable-audio-3 @ git+https://github.com/Stability-AI/stable-audio-3.git@{SA3_SHA}"
# #9 ran Python 3.10.20 (the repo's .python-version; pyproject: requires-python >=3.10). Modal refuses 3.10 images:
# the modal client >= 1.7 rejects Python 3.10, and the workspace Image builder 2026.10 supports 3.11+ only. 3.11 is the
# lowest version both the library and Modal accept, so it is the closest to #9.
PYTHON = "3.11"
PYTHON_9 = "3.10.20"
TORCH_PINS = ("torch==2.7.1+cu126", "torchaudio==2.7.1+cu126")  # pyproject pins 2.7.1 from the cu126 index (cp311 too)
TORCH_INDEX = "https://download.pytorch.org/whl/cu126"
# Versions from the repo's uv.lock at SA3_SHA (what #9's `uv sync` installed on 3.10), so pip does not pick newer ones.
# numpy: the lock has 2.2.6 for Python < 3.11 and 2.4.3 for >= 3.11; 2.2.6 (what #9 ran, cp311 wheels exist) is kept.
PIP_PINS = (
    "transformers==5.8.0",
    "huggingface-hub==1.7.1",
    "hf-xet==1.4.2",
    "tokenizers==0.22.2",
    "safetensors==0.7.0",
    "numpy==2.2.6",
    "einops==0.8.2",
    "einops-exts==0.0.4",
    "soundfile==0.13.1",
    "tqdm==4.67.3",
    "packaging==26.0",
)
# Flash Attention 2: the medium model needs it (README: without it the output can be static; the library falls back
# to SDPA silently, so modal_app.py stops instead). #9's run.sh and the stable-audio-3 README use mjun0812's
# prebuilt flash-attn 2.6.3 (CUDA 12.6, torch 2.7) for cp310; the same release v0.7.16 has the cp311 build of the same
# version. Those wheels are built against the PyTorch-index torch, which since 2.7 uses CXX11_ABI=1 (manylinux_2_28),
# the same torch 2.7.1+cu126 installed here. Dao-AILab's own releases have no 2.6.3 build for torch 2.7 (the first
# torch 2.7 cp311 build is 2.7.4.post1, and it would need the cxx11abiTRUE variant).
FLASH_ATTN_VERSION = "2.6.3"
FLASH_ATTN_WHEEL = ("https://github.com/mjun0812/flash-attention-prebuild-wheels/releases/download/v0.7.16/"
                    "flash_attn-2.6.3+cu126torch2.7-cp311-cp311-linux_x86_64.whl")
FLASH_ATTN_WHEEL_9 = "flash_attn-2.6.3+cu126torch2.7-cp310-cp310-linux_x86_64.whl"  # same release, #9's Python
FLASH_ATTN_PIN = f"flash-attn @ {FLASH_ATTN_WHEEL}"

# generate() defaults in stable-audio-3 0.1.0 (model.py at SA3_SHA). gen.py passed none of them; the container reads
# the real defaults with inspect and records them, and fails if they differ from these.
GENERATE_DEFAULTS = {"steps": 8, "cfg_scale": 1.0, "duration_padding_sec": 6.0, "batch_size": 1}
MODEL_HALF = True  # StableAudioModel.from_pretrained default (model.to(torch.float16)), as gen.py
SAMPLE_RATE = 44100
CHANNELS = 2

# ---- job sets (durations as in #9; prompts are dummies written here) ------------------------------------------
SETS = {
    # sfx.json in #9: 11 clips, 2 s x 6 + 3 s x 5, small-sfx. #9 A40: cold 1.37 s, warm 0.33-0.41 s.
    "sfx": {"model": "small-sfx", "workload": WORKLOAD_SFX, "durations": (2,) * 6 + (3,) * 5},
    # music.json in #9: 6 tracks x 120 s, text only, medium. #9 A40: cold ~2.5 s, warm 1.71 s.
    "music": {"model": "medium", "workload": WORKLOAD_MUSIC, "durations": (120,) * 6},
    # #9 audio-to-audio: 6 x 120 s, init_noise_level 0.7 x 3 then 0.85 x 3. #9 A40: warm 2.50-2.54 s.
    "a2a": {"model": "medium", "workload": WORKLOAD_MUSIC, "durations": (120,) * 6,
            "noise": (0.7,) * 3 + (0.85,) * 3},
}
DEFAULT_SETS = ("sfx", "music")
RUN_ORDER = ("sfx", "music", "a2a")  # small model first, then medium (text-to-music, then audio-to-audio)
A2A_INIT_SEC = 120  # dummy init audio: 120 s, 44.1 kHz, stereo, 16-bit PCM, made in the container
# #9 RunPod A40 numbers, for the summary only (from the #9 session; not used in any calculation).
REF_9_A40 = {"sfx": {"cold_sec": 1.37, "warm_sec": [0.33, 0.41]},
             "music": {"cold_sec": 2.5, "warm_sec": [1.71, 1.71]},
             "a2a": {"cold_sec": None, "warm_sec": [2.50, 2.54]}}

_SFX = ("a wooden door creaking open slowly", "a single coin dropping on a stone floor",
        "a short metallic click of a switch", "a soft whoosh of air passing by", "a small bell ringing once",
        "footsteps on dry gravel", "a cork popping from a bottle", "paper being crumpled into a ball",
        "a heavy book closing on a table", "water dripping into a bucket", "a short electronic beep sequence")
_MUSIC = ("calm acoustic guitar melody with light percussion", "slow ambient synth pads with a soft pulse",
          "upbeat chiptune melody with a steady bass line", "gentle piano piece with strings in the background",
          "relaxed lo-fi beat with warm keys", "orchestral theme with brass and timpani, moderate tempo")
_A2A = ("the same piece rearranged for solo piano", "the same piece with a brighter electronic mix",
        "the same piece as a soft string quartet", "the same piece with heavier drums",
        "the same piece played on marimba", "the same piece as a slow ambient version")


def parse_sets(text: str) -> tuple[str, ...]:
    """'sfx,music' -> ('sfx', 'music') in RUN_ORDER; unknown or empty -> ValueError."""
    names = [s.strip() for s in (text or "").split(",") if s.strip()]
    bad = [n for n in names if n not in SETS]
    if bad or not names:
        raise ValueError(f"--sets takes a comma list of {', '.join(SETS)} (got {text!r})")
    return tuple(n for n in RUN_ORDER if n in names)


def job_sets(sets=DEFAULT_SETS, smoke: bool = False, seed_base: int = 90_000) -> list[dict]:
    """Jobs in run order. Each: set, model, workload, id, seed, prompt, duration (s), noise (a2a only, else None).
    smoke: only the first item of each set (durations unchanged, so the one cold timing is still comparable)."""
    if isinstance(sets, str):
        sets = parse_sets(sets)
    prompts = {"sfx": _SFX, "music": _MUSIC, "a2a": _A2A}
    jobs = []
    for si, name in enumerate(RUN_ORDER):
        if name not in sets:
            continue
        spec = SETS[name]
        durs = spec["durations"][:1] if smoke else spec["durations"]
        for i, dur in enumerate(durs):
            noise = spec.get("noise")
            jobs.append({"set": name, "model": spec["model"], "workload": spec["workload"],
                         "id": f"{name}_{i + 1:02d}", "seed": seed_base + 1000 * si + 7 * i,
                         "prompt": f"{prompts[name][i]}, clean recording, no vocals", "duration": dur,
                         "noise": None if noise is None else noise[i]})
    return jobs


def models_for(jobs: list[dict]) -> list[str]:
    """Model names in first-use order (each is loaded once, the previous one freed first)."""
    out: list[str] = []
    for j in jobs:
        if j["model"] not in out:
            out.append(j["model"])
    return out


def workload_for_model(model: str) -> str:
    return WORKLOAD_SFX if model == "small-sfx" else WORKLOAD_MUSIC


def model_dir(cache: str, repo: str) -> str:
    return f"{cache}/models/{repo}"


def wav_bytes(seconds: float, sr: int = SAMPLE_RATE, channels: int = CHANNELS) -> int:
    """Size of a 16-bit PCM WAV with the plain 44-byte header (120 s stereo 44.1 kHz = 21,168,044 B = 20.2 MiB)."""
    return 44 + int(round(seconds * sr)) * channels * 2


# ---- Modal side -----------------------------------------------------------------------------------------------
# #9 ran on a RunPod A40 (GA102, 48 GB). Modal has no A40; the A10 is the same GA102 Ampere chip family (sm_86) with
# fewer SMs, lower clocks and 24 GB, so it is the closest, not the same. L40S is the alternative (Ada, 48 GB).
DEFAULT_GPU = "A10"
# Peak allocated VRAM (stable-audio-3 README, H200, unchunked decode): medium 120 s 6.49 GB, small 30 s 1.89 GB. One
# model is in memory at a time, so 24 GB is ample on paper (not measured on an A10).
VOLUME = "moni-pod-sa3-cache"
CACHE = "/cache"
SECRET = "huggingface-secret"  # user-created in Modal, key HF_TOKEN; both models are gated
TIMEOUT_SEC = 1200  # hard cap per call: 20 min (A10: <= $0.33 GPU only); ~13.9 GB download + 2 loads + 17-23 items
SCALEDOWN_SEC = 2  # Modal's minimum: no warm tail after the single call


def gated_message(repo: str) -> str:
    return (f"Hugging Face refused {repo} (gated). Accept the licence at https://huggingface.co/{repo} with the account "
            f"whose token is in the Modal secret '{SECRET}' (key HF_TOKEN), then run again.")


def looks_gated(stderr: str) -> bool:
    s = stderr or ""
    return any(k in s for k in ("GatedRepoError", "401", "403", "Access to model", "awaiting a review"))


# ---- timings JSONL for `moni-pod timing import` --------------------------------------------------------------
def _note(s: str) -> str:
    return s[:NOTE_MAX]


def settings_note(duration) -> str:
    return f"{duration:g} s audio {GENERATE_DEFAULTS['steps']} steps cfg {GENERATE_DEFAULTS['cfg_scale']:g} fp16"


def timing_lines(result: dict) -> list[dict]:
    """The remote function's result -> lines for `moni-pod timing import` (numbers and ids only, no prompts, no
    item ids). Only the fields `timings.IMPORT_FIELDS` allows. Audio-to-audio items stay in result.json: no moni-pod
    workload describes them, and in music-stable-audio-3-medium they would raise the text-to-music median."""
    gpu = gpu_name(result["gpu_arg"])
    out: list[dict] = []
    for d in result.get("downloads") or []:
        out.append({"phase": "download", "seconds": round(d["seconds"], 2), "gb": round(d["bytes"] / 1e9, 3),
                    "model": d["repo"], "gpu": gpu, "note": _note("modal volume, hf_xet high performance")})
    vol = "cold" if result.get("downloads") else "warm"
    imp = result["startup"]["import_sec"]
    for model, load in result["startup"]["load_sec"].items():
        sec = imp + load
        out.append({"phase": "startup", "seconds": round(sec, 2), "results": 1, "warm": False,
                    "workload": workload_for_model(model), "gpu": gpu,
                    "note": _note(f"modal: import {imp:.0f} s + load {load:.0f} s, volume {vol}, no install, "
                                  f"{model} fp16")})
    for it in result["items"]:
        if it["set"] == "a2a":
            continue
        out.append({"phase": "generate", "seconds": round(it["seconds"], 2), "results": 1, "warm": it["warm"],
                    "workload": it["workload"], "gpu": gpu, "note": _note(f"{settings_note(it['duration'])}, modal")})
    return out


# ---- summary (local side) -------------------------------------------------------------------------------------
def _median(xs: list[float]):
    if not xs:
        return None
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def summarize(result: dict, call_wall: float | None, return_wall: float | None) -> dict:
    """Numbers per set for the README / issue comment; call_wall / return_wall None when recovered from a log."""
    sets = {}
    for name in RUN_ORDER:
        its = [i for i in result["items"] if i["set"] == name]
        errs = [e for e in result.get("errors") or [] if e.get("set") == name]
        if not its and not errs:
            continue
        cold = [i["seconds"] for i in its if not i["warm"]]
        warm = [i["seconds"] for i in its if i["warm"]]
        med = _median(warm)
        sets[name] = {"ok": len(its), "failed": len(errs), "first_sec": round(cold[0], 3) if cold else None,
                      "warm_median_sec": None if med is None else round(med, 3),
                      "warm_min_sec": round(min(warm), 3) if warm else None,
                      "warm_max_sec": round(max(warm), 3) if warm else None,
                      "generate_total_sec": round(sum(i["seconds"] for i in its), 2),
                      "ref_9_a40": REF_9_A40[name]}
    rate = usd_per_sec(result["gpu_arg"])
    fn_sec = result["function_sec"]
    st = result["startup"]
    return {
        "gpu": gpu_name(result["gpu_arg"]),
        "device": result.get("device"),
        "sets": sets,
        "startup_import_sec": round(st["import_sec"], 2),
        "startup_load_sec": {k: round(v, 2) for k, v in st["load_sec"].items()},
        "downloads": [{"repo": d["repo"], "seconds": round(d["seconds"], 2), "gb": round(d["bytes"] / 1e9, 3)}
                      for d in result.get("downloads") or []],
        "volume": "cold" if result.get("downloads") else "warm",
        "import_to_entry_sec": result.get("import_to_entry_sec"),
        "call_to_entry_sec_approx": None if call_wall is None else round(result["entry_wall"] - call_wall, 2),
        "function_sec": round(fn_sec, 2),
        "local_round_trip_sec": None if call_wall is None or return_wall is None
        else round(return_wall - call_wall, 2),
        "gpu_usd_function_time_lower_bound": round(fn_sec * rate, 4),
        "usd_per_sec": rate,
    }


def write_outputs(result: dict, out_dir, call_wall: float | None, return_wall: float | None,
                  wavs: dict | None = None) -> dict:
    """Write timings.jsonl, result.json and (if any) wav/<id>.wav into out_dir. Returns the summary."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if wavs:
        (out_dir / "wav").mkdir(exist_ok=True)
        for jid, data in wavs.items():
            (out_dir / "wav" / f"{jid}.wav").write_bytes(data)
    summary = summarize(result, call_wall, return_wall)
    (out_dir / "timings.jsonl").write_text(to_jsonl(timing_lines(result)), encoding="utf-8")
    (out_dir / "result.json").write_text(json.dumps({"summary": summary, **result}, indent=2), encoding="utf-8")
    return summary


def recover(log_path, out_dir) -> dict:
    """Rebuild timings.jsonl / result.json from a saved `modal run` log (when the local side failed)."""
    res = parse_result_line(Path(log_path).read_text(encoding="utf-8", errors="replace"))
    res["recovered_from_log"] = True
    return write_outputs(res, out_dir, None, None)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3 or args[0] != "recover":
        print("usage: python dogfood/modal_audio_sa3/sa3_bench.py recover <modal-run-log> <out_dir>", file=sys.stderr)
        return 2
    summary = recover(args[1], args[2])
    print(json.dumps(summary, indent=2))
    print(f"\nwrote {args[2]}/timings.jsonl and result.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
