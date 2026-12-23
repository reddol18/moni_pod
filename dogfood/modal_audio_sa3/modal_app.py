"""Stable Audio 3 (small-sfx, medium) on Modal, same settings as the dogfood #9 RunPod A40 runs (issue 13).

Spends money on Modal: run it only after the user approved the command (README.md in this folder).

    modal run dogfood/modal_audio_sa3/modal_app.py                       # A10: sfx (11 clips) + music (6 x 120 s)
    modal run dogfood/modal_audio_sa3/modal_app.py --smoke               # 1 item per set
    modal run dogfood/modal_audio_sa3/modal_app.py --sets sfx,music,a2a  # also audio-to-audio (6 x 120 s)
    modal run dogfood/modal_audio_sa3/modal_app.py --gpu L40S
    modal run dogfood/modal_audio_sa3/modal_app.py --require-cached      # refuse to download (warm Volume only)
    modal run dogfood/modal_audio_sa3/modal_app.py --save-audio          # also copy the WAVs into out/ (gitignored)

Writes out/<time>-<gpu>-<sets>/timings.jsonl (for `moni-pod timing import`) and result.json.
Pure helpers live in sa3_bench.py (no modal / torch import there); it reuses klein_bench.py's shared helpers.
"""

import time

_IMPORT_WALL = time.time()  # container: module import = container start (+ ~1 s boot); locally: unused
_IMPORT_PERF = time.perf_counter()

import json  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

import modal  # noqa: E402

import sa3_bench as sb  # noqa: E402  (modal run puts this folder on sys.path; the image has it at /root)

_HERE = Path(__file__).resolve().parent
_KLEIN = _HERE.parent / "modal_klein4b" / "klein_bench.py"  # locally; in the container both helpers sit in /root
if not _KLEIN.exists():
    _KLEIN = _HERE / "klein_bench.py"
image = (
    modal.Image.debian_slim(python_version=sb.PYTHON)
    .apt_install("git")  # stable-audio-3 is installed from a pinned git commit
    .uv_pip_install(*sb.TORCH_PINS, index_url=sb.TORCH_INDEX)  # torch/torchaudio 2.7.1 CUDA 12.6, as on the #9 pod
    .uv_pip_install(sb.SA3_PIN, *sb.PIP_PINS)  # the library + its uv.lock versions
    .uv_pip_install(sb.FLASH_ATTN_PIN)  # prebuilt flash-attn 2.6.3 (cu126, torch 2.7): #9's wheel, cp311 build
    .env({"HF_XET_HIGH_PERFORMANCE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"})
    .add_local_file(_HERE / "sa3_bench.py", "/root/sa3_bench.py")
    .add_local_file(_KLEIN, "/root/klein_bench.py")
)
volume = modal.Volume.from_name(sb.VOLUME, create_if_missing=True, version=2)
app = modal.App("moni-pod-sa3-bench")

_DOWNLOAD = """
import json, sys
from huggingface_hub import snapshot_download
a = json.loads(sys.argv[1])
snapshot_download(repo_id=a["repo"], allow_patterns=a["include"], local_dir=a["dest"])
"""
_MARKER = ".moni_complete.json"
_INIT_WAV = "/tmp/a2a_init.wav"


def _dir_bytes(dest: Path) -> int:
    return sum(p.stat().st_size for p in dest.rglob("*")
               if p.is_file() and ".cache" not in p.relative_to(dest).parts and p.name != _MARKER)


def _ensure(repo: str, require_cached: bool) -> dict | None:
    """Download repo into the Volume unless it is already complete there. Returns the download timing or None.
    Runs in a subprocess so huggingface_hub is not imported in this process before HF_HUB_OFFLINE is set.
    Both repos are gated: a refused download stops the run with a clear message (the token is never printed)."""
    dest = Path(sb.model_dir(sb.CACHE, repo))
    if (dest / _MARKER).exists():
        return None
    if require_cached:
        raise RuntimeError(f"{repo} is not on the Volume and --require-cached was given")
    dest.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    proc = subprocess.run([sys.executable, "-c", _DOWNLOAD,
                           json.dumps({"repo": repo, "include": list(sb.MODEL_INCLUDE), "dest": str(dest)})],
                          capture_output=True, text=True)
    sec = time.perf_counter() - t0
    if proc.returncode != 0:
        tail = (proc.stderr or "")[-3000:]
        print(tail, flush=True)
        if sb.looks_gated(tail):
            raise RuntimeError(sb.gated_message(repo))
        raise RuntimeError(f"download of {repo} failed (exit {proc.returncode}); see the log above")
    size = _dir_bytes(dest)
    if not (dest / "model.safetensors").exists() or not (dest / sb.T5_SUBFOLDER).is_dir():
        raise RuntimeError(f"{repo}: model.safetensors or {sb.T5_SUBFOLDER}/ missing after download")
    (dest / _MARKER).write_text(json.dumps({"bytes": size, "seconds": sec}))
    volume.commit()
    return {"repo": repo, "seconds": sec, "bytes": size}


def _versions() -> list[str]:
    from importlib import metadata
    return sorted({f"{d.metadata['Name']}=={d.version}" for d in metadata.distributions() if d.metadata["Name"]},
                  key=str.lower)


def _write_dummy_wav(path: str, seconds: int) -> int:
    """A synthetic 44.1 kHz stereo 16-bit WAV (two chords + a little noise): the init audio for audio-to-audio.
    Content does not matter for the timing (the length does). Made in the container, never shipped."""
    import wave

    import numpy as np
    sr = sb.SAMPLE_RATE
    t = np.arange(int(seconds * sr), dtype=np.float64) / sr
    rng = np.random.default_rng(9)
    left = 0.25 * np.sin(2 * np.pi * 220.0 * t) + 0.12 * np.sin(2 * np.pi * 330.0 * t)
    right = 0.25 * np.sin(2 * np.pi * 277.2 * t) + 0.12 * np.sin(2 * np.pi * 415.3 * t)
    stereo = np.stack([left, right], axis=1) + 0.02 * rng.standard_normal((t.size, 2))
    pcm = (np.clip(stereo, -1, 1) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(sb.CHANNELS)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return os.path.getsize(path)


def _wav16(audio, sr: int) -> bytes:
    """generate() output [batch, channels, samples] float in [-1, 1] -> 16-bit PCM WAV bytes (not timed)."""
    import io
    import wave

    import numpy as np
    a = audio[0] if audio.dim() == 3 else audio
    pcm = (a.float().cpu().clamp(-1, 1).numpy().T * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(int(pcm.shape[1]))
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.ascontiguousarray(pcm).tobytes())
    return buf.getvalue()


@app.function(image=image, gpu=sb.DEFAULT_GPU, volumes={sb.CACHE: volume},
              secrets=[modal.Secret.from_name(sb.SECRET, required_keys=["HF_TOKEN"])],
              timeout=sb.TIMEOUT_SEC, scaledown_window=sb.SCALEDOWN_SEC, max_containers=1)
def bench(gpu_arg: str, sets: str, smoke: bool, save_audio: bool, require_cached: bool) -> dict:
    entry_wall, entry_perf = time.time(), time.perf_counter()
    jobs = sb.job_sets(sets, smoke)
    models = sb.models_for(jobs)

    downloads = [d for d in (_ensure(sb.MODELS[m], require_cached) for m in models) if d]

    os.environ["HF_HUB_OFFLINE"] = "1"  # as gen.py: a hidden download fails loudly
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    # --- imports (paid once here; each #9 gen.py process paid them, so they are added to each model's startup line)
    t0 = time.perf_counter()
    import gc
    import inspect

    import torch
    import torchaudio
    import stable_audio_3.model_configs as mc
    import stable_audio_3.models.transformer as sa3_transformer
    from stable_audio_3 import StableAudioModel
    from stable_audio_3.models import conditioners as C
    import_sec = time.perf_counter() - t0

    # --- gen.py's local-load workaround: from_pretrained insists on the Hub, so point it at the Volume copies
    root = sb.model_dir(sb.CACHE, "")

    def _local(self):
        d = root + self.repo_id
        return d + "/" + self.config_path, d + "/" + self.ckpt_path
    mc.ModelConfig.resolve = _local

    _orig = C.T5GemmaConditioner.__init__

    def _init(self, *a, **k):
        rid, sub = k.get("repo_id"), k.get("subfolder")
        if rid and sub and os.path.isdir(root + rid + "/" + sub):
            k["model_path"] = root + rid + "/" + sub
            k["repo_id"] = None
            k["subfolder"] = None
        _orig(self, *a, **k)
    C.T5GemmaConditioner.__init__ = _init

    params = inspect.signature(StableAudioModel.generate).parameters
    defaults = {k: params[k].default for k in sb.GENERATE_DEFAULTS}
    if defaults != sb.GENERATE_DEFAULTS:  # gen.py relied on the defaults: a changed library is not comparable
        raise RuntimeError(f"stable-audio-3 generate() defaults changed: {defaults} != {sb.GENERATE_DEFAULTS}")
    flash = sa3_transformer.flash_attn_func is not None
    if "medium" in models and not flash:
        raise RuntimeError("flash_attn is not importable; the medium model needs it (README: static output)")

    init_bytes, init_reader = None, None
    if any(j["noise"] is not None for j in jobs):
        init_bytes = _write_dummy_wav(_INIT_WAV, sb.A2A_INIT_SEC)
        try:  # gen.py read the init audio with torchaudio.load; fall back to soundfile if no backend works
            torchaudio.load(_INIT_WAV)
            init_reader = "torchaudio.load"
        except Exception as e:
            print(f"torchaudio.load failed ({type(e).__name__}); reading the init audio with soundfile", flush=True)
            init_reader = "soundfile.read"

    def _read_init():
        if init_reader == "torchaudio.load":
            w, sr = torchaudio.load(_INIT_WAV)
        else:
            import soundfile as sf
            x, sr = sf.read(_INIT_WAV, dtype="float32", always_2d=True)
            w = torch.from_numpy(x.T.copy())
        return sr, w  # generate() takes (sample_rate, waveform), the reverse of torchaudio.load's order

    load_sec, peak_gb, model_sr = {}, {}, {}
    items, errors, wavs = [], [], {}
    for m in models:
        torch.cuda.reset_peak_memory_stats()
        t = time.perf_counter()
        model = StableAudioModel.from_pretrained(m, model_half=sb.MODEL_HALF)
        torch.cuda.synchronize()
        load_sec[m] = time.perf_counter() - t
        sr_out = int(getattr(model.model, "sample_rate", sb.SAMPLE_RATE))
        model_sr[m] = sr_out
        print(f"loaded {m} in {load_sec[m]:.1f} s (imports {import_sec:.1f} s)", flush=True)
        done = 0  # the first successful item on this model is the cold one
        mine = [j for j in jobs if j["model"] == m]
        for j in mine:
            try:
                kw = {"seed": j["seed"]}
                t = time.perf_counter()
                if j["noise"] is not None:  # timed, as in gen.py: reading + passing the init audio
                    kw["init_audio"] = _read_init()
                    kw["init_noise_level"] = j["noise"]
                audio = model.generate(prompt=j["prompt"], duration=j["duration"], **kw)
                torch.cuda.synchronize()
                sec = time.perf_counter() - t  # CPU copy and WAV encoding below are not timed
                items.append({"set": j["set"], "workload": j["workload"], "model": m, "id": j["id"],
                              "seed": j["seed"], "duration": j["duration"], "noise": j["noise"],
                              "seconds": sec, "warm": done > 0})
                done += 1
                if save_audio:
                    a = audio[0] if isinstance(audio, (tuple, list)) else audio
                    wavs[j["id"]] = _wav16(a, sr_out)
                print(f"{j['set']} {done}/{len(mine)} {j['id']} {j['duration']} s audio: {sec:.2f} s", flush=True)
            except Exception as e:  # one bad item must not lose the run; no prompt text in the record
                errors.append({"set": j["set"], "id": j["id"], "error": type(e).__name__})
                print(f"FAILED {j['id']}: {type(e).__name__}", flush=True)
        peak_gb[m] = round(float(torch.cuda.max_memory_allocated()) / 1e9, 2)
        del model
        gc.collect()
        torch.cuda.empty_cache()

    from importlib import metadata
    try:
        import flash_attn
        fa_version = str(flash_attn.__version__)
    except Exception as e:
        fa_version = f"not importable ({type(e).__name__})"
    props = torch.cuda.get_device_properties(0)
    # Only builtin types may cross the pickle boundary (torch.__version__ is a TorchVersion): cast, then sb.to_plain.
    res = {
        "gpu_arg": str(gpu_arg),
        "device": str(torch.cuda.get_device_name(0)),
        "device_mem_gb": round(float(props.total_memory) / 1e9, 1),
        "torch": str(torch.__version__), "torch_cuda": str(torch.version.cuda),
        "torchaudio": str(torchaudio.__version__),
        "stable_audio_3": str(metadata.version("stable-audio-3")), "stable_audio_3_commit": sb.SA3_SHA,
        "flash_attn": fa_version, "flash_attn_used_by_library": bool(flash),
        "flash_attn_wheel": sb.FLASH_ATTN_WHEEL,
        "python": sys.version.split()[0], "python_9": sb.PYTHON_9,  # Modal refuses 3.10 images (README)
        "versions": _versions(),
        "settings": {"sets": list(sb.parse_sets(sets)), "smoke": bool(smoke),
                     "generate_defaults": defaults, "model_half": sb.MODEL_HALF, "dtype": "fp16",
                     "kwargs_passed": ["prompt", "duration", "seed", "init_audio", "init_noise_level"],
                     "sample_rate_out": model_sr, "batch": 1, "offload": False, "compile": False,
                     "a2a_init": None if init_bytes is None else
                     {"seconds": sb.A2A_INIT_SEC, "bytes": init_bytes, "reader": init_reader,
                      "kind": "synthetic tones + noise, 44.1 kHz stereo 16-bit"}},
        "downloads": downloads,
        "startup": {"import_sec": import_sec, "load_sec": load_sec},
        "peak_vram_gb": peak_gb,
        "items": items,
        "errors": errors,
        "import_to_entry_sec": round(entry_perf - _IMPORT_PERF, 3),
        "entry_wall": entry_wall,
        "function_sec": time.perf_counter() - entry_perf,
    }
    res = sb.to_plain(res)
    print(sb.result_line(res), flush=True)  # one line: `sa3_bench.py recover <log> <out>` if the local side fails
    # JSON string + plain {str: bytes}: no third-party type reaches the local unpickler.
    return {"result_json": json.dumps(res), "wavs": {str(k): bytes(v) for k, v in wavs.items()}}


@app.local_entrypoint()
def main(gpu: str = sb.DEFAULT_GPU, sets: str = ",".join(sb.DEFAULT_SETS), smoke: bool = False,
         save_audio: bool = False, require_cached: bool = False, out: str = ""):
    sb.gpu_name(gpu)  # unknown GPU -> error before the function is called
    chosen = sb.parse_sets(sets)  # unknown set -> error before the function is called
    fn = bench if gpu == sb.DEFAULT_GPU else bench.with_options(gpu=gpu)
    call_wall = time.time()
    ret = fn.remote(gpu, ",".join(chosen), smoke, save_audio, require_cached)
    return_wall = time.time()

    res = json.loads(ret["result_json"])
    wavs = ret.get("wavs") or {}
    tag = "-".join(chosen) + ("-smoke" if smoke else "")
    out_dir = Path(out) if out else _HERE / "out" / f"{time.strftime('%Y%m%d-%H%M%S')}-{gpu}-{tag}"
    summary = sb.write_outputs(res, out_dir, call_wall, return_wall, wavs)
    print(json.dumps(summary, indent=2))
    print(f"\nwrote {out_dir / 'timings.jsonl'}" + (f" and {len(wavs)} WAVs in {out_dir / 'wav'}" if wavs else ""))
    print(f"import: uv run moni-pod timing import \"{out_dir / 'timings.jsonl'}\"")
