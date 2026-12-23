"""Pure helpers for the Modal FLUX.2 [klein] 4B benchmark (issue 13). No modal / torch / diffusers import here, so
the unit tests (tests/test_modal_klein4b.py) and the local entrypoint can use it without a GPU or a Modal account.
The container gets this file next to modal_app.py (Image.add_local_file -> /root/klein_bench.py).

Settings match the dogfood #10 RunPod sessions (gen.py in the dogfood project) so the timings compare:
1024x1024, 4 steps, guidance 1.0, bf16, batch 1, sequential, fixed seed per image, everything on cuda.
"""

from __future__ import annotations

import json

# ---- what is benchmarked --------------------------------------------------------------------------------------
WORKLOAD = "image-flux2-klein-4b-1024"  # moni-pod workload id (assumptions.BUILTIN)
MODEL = "black-forest-labs/FLUX.2-klein-4B"
# Same allow patterns as the moni-pod workload (diffusers layout, 15.98 GB; skips the single-file checkpoint).
MODEL_INCLUDE = ("model_index.json", "scheduler/*", "text_encoder/*", "tokenizer/*", "transformer/*", "vae/*")
LORA = "Limbicnation/pixel-art-lora"
LORA_FILE = "pytorch_lora_weights.safetensors"

WIDTH = HEIGHT = 1024
STEPS = 4
GUIDANCE = 1.0
LORA_SCALE = 1.0
COUNT = 37  # images per run, as in dogfood #10 (37 PNGs per GPU)
# gen.py's note plus where it ran; numbers and settings only, never a prompt (timing import allows 120 chars).
SETTINGS_NOTE = f"{WIDTH}px {STEPS} steps cfg {GUIDANCE} lora {LORA_SCALE} bf16"

# Versions from the #10 pod (setup_freeze.txt, `pip freeze` on the RunPod pod, 2026-12-10).
TORCH = "torch==2.14.1+cu126"
TORCH_INDEX = "https://download.pytorch.org/whl/cu126"
DIFFUSERS_SHA = "7db8167bea15e9ee2db2dc23d0436ddfa6f719a8"
PIP_PINS = (
    f"diffusers @ git+https://github.com/huggingface/diffusers.git@{DIFFUSERS_SHA}",
    "transformers==5.27.0",
    "peft==0.22.0",
    "accelerate==1.16.0",
    "safetensors==0.8.0",
    "huggingface-hub==2.6.0",
    "hf-xet==1.8.2",
)
PYTHON = "3.12"

# ---- Modal side -----------------------------------------------------------------------------------------------
# gpu= value -> (name used in moni-pod's Modal rows, $/s GPU only). Mirrors assumptions.MODAL_GPUS (modal.com/pricing,
# checked 2026-12-23); tests/test_modal_klein4b.py fails if the two drift apart.
MODAL_GPUS = {
    "A10": ("A10", 0.000275),
    "L4": ("L4", 0.000206),
    "L40S": ("L40S", 0.000553),
    "A100-40GB": ("A100 40GB", 0.000608),
    "A100-80GB": ("A100 80GB", 0.000747),
    "H100": ("H100", 0.001192),
    "H200": ("H200", 0.001386),
    "B200": ("B200", 0.002081),
    "B300": ("B300", 0.002497),
    "RTX-PRO-6000": ("RTX PRO 6000", 0.000942),
    "T4": ("T4", 0.000150),
}
DEFAULT_GPU = "L40S"  # dogfood #10-B ran on a RunPod L40S
# Below 13 GB VRAM (model card) the model does not fit without offload; every listed GPU fits, but T4 (Turing) has no
# bf16 - do not pick it for this bf16 model.

VOLUME = "moni-pod-klein4b-cache"
CACHE = "/cache"  # Volume mount point in the container
# Modal's Hugging Face template default name; created by the user in Modal (key HF_TOKEN). The model is not gated,
# the token avoids rate limits.
SECRET = "huggingface-secret"
TIMEOUT_SEC = 1200  # hard cap per call: 20 min (L40S: <= $0.67 GPU only); download ~16 GB + load + 37 images
SCALEDOWN_SEC = 2  # Modal's minimum: no warm tail after the single call


def gpu_name(gpu_arg: str) -> str:
    """'L40S' -> 'Modal L40S': the GPU name moni-pod's estimate looks up for its Modal rows."""
    if gpu_arg not in MODAL_GPUS:
        raise ValueError(f"unknown gpu {gpu_arg!r}; one of {', '.join(MODAL_GPUS)}")
    return "Modal " + MODAL_GPUS[gpu_arg][0]


def usd_per_sec(gpu_arg: str) -> float:
    gpu_name(gpu_arg)  # validates
    return MODAL_GPUS[gpu_arg][1]


def model_dir(repo: str) -> str:
    return f"{CACHE}/models/{repo}"


# ---- dummy prompts --------------------------------------------------------------------------------------------
# Neutral, generic game-asset descriptions written for this benchmark (no project prompts). Similar length to a
# typical asset prompt; the content does not matter for the timing (same token budget, fixed steps).
_SUBJECTS = (
    "a small wooden treasure chest with brass corners",
    "a green healing potion in a round glass bottle",
    "a stone well with a wooden roof and a bucket",
    "a red mushroom with white spots on a mossy rock",
    "a blue crystal cluster glowing softly",
    "a stack of three wooden barrels",
    "a lantern hanging from an iron hook",
    "a round shield with a simple star emblem",
    "a fishing boat with a single square sail",
    "a lighthouse on a rocky cliff at dusk",
    "a windmill with four canvas blades",
    "a market stall with a striped awning",
    "a sleeping orange cat on a cushion",
    "a small blacksmith anvil and hammer",
    "a wooden signpost with two arrows",
    "a pine tree covered in fresh snow",
    "a campfire with a cooking pot",
    "a golden key with an ornate handle",
    "a scroll tied with a red ribbon",
    "a friendly slime monster bouncing",
    "a bridge of planks over a narrow stream",
    "a castle tower with a pointed roof",
    "a cart loaded with apples and pears",
    "a bookshelf full of colorful books",
    "a hot air balloon with a wicker basket",
    "a seashell and a starfish on sand",
    "a garden gate covered with ivy",
    "a compass with a brass case",
    "an hourglass with blue sand",
    "a cozy cottage with a smoking chimney",
    "a beehive hanging from a branch",
    "a pair of leather boots",
    "a wooden rowing boat on calm water",
    "a cactus in a clay pot",
    "a waterfall falling into a small pond",
    "a lucky four-leaf clover",
    "a snowman with a carrot nose and scarf",
)
_VIEWS = ("front view", "three-quarter view", "side view", "top-down view")


def dummy_jobs(count: int = COUNT, seed_base: int = 130_000) -> list[dict]:
    """`count` jobs with distinct ids, distinct fixed seeds and distinct prompts (40+ characters)."""
    if not 1 <= count <= len(_SUBJECTS):
        raise ValueError(f"count must be 1..{len(_SUBJECTS)}")
    jobs = []
    for i in range(count):
        prompt = (f"pixel art game asset, {_SUBJECTS[i]}, {_VIEWS[i % len(_VIEWS)]}, limited palette, "
                  "crisp outlines, plain light background")
        jobs.append({"id": f"dummy_{i + 1:02d}", "seed": seed_base + 7 * i, "prompt": prompt})
    return jobs


# ---- LoRA tensor filter (copied from gen.py, dogfood #10) -----------------------------------------------------
# The full LoRA (incl. modulation / embedder / proj_out layers) turned every image into dark noise on FLUX.2-klein-4B
# with diffusers 0.44.0.dev0 (measured on the pod 2026-12-10). Only the attention / feed-forward tensors are loaded
# (160 of 172 tensors); that keeps the pixel-art style and a clean image.
LORA_SKIP = ("modulation", "context_embedder", "x_embedder", "time_guidance", "norm_out", "proj_out")


def lora_keep(key: str) -> bool:
    return not any(s in key for s in LORA_SKIP)


def filter_lora(state: dict) -> dict:
    return {k: v for k, v in state.items() if lora_keep(k)}


# ---- timings JSONL for `moni-pod timing import` --------------------------------------------------------------
NOTE_MAX = 120  # timings.NOTE_MAX


def _note(s: str) -> str:
    return s[:NOTE_MAX]


def timing_lines(result: dict) -> list[dict]:
    """The remote function's result -> lines for `moni-pod timing import` (numbers and ids only, no prompts, no
    file names). Only the fields `timings.IMPORT_FIELDS` allows."""
    gpu = gpu_name(result["gpu_arg"])
    out: list[dict] = []
    # Download: only when the Volume did not have the files yet (cold Volume), and only the model - the 0.33 GB LoRA
    # stays in result.json (a small file would skew the pooled GB/s that estimate uses).
    for d in result.get("downloads") or []:
        if d["repo"] != MODEL:
            continue
        out.append({"phase": "download", "seconds": round(d["seconds"], 2), "gb": round(d["bytes"] / 1e9, 3),
                    "model": d["repo"], "gpu": gpu, "note": _note("modal volume, hf_xet high performance")})
    s = result["startup"]
    vol = "cold" if result.get("downloads") else "warm"
    out.append({"phase": "startup", "seconds": round(s["load_sec"], 2), "results": 1, "warm": False,
                "workload": WORKLOAD, "gpu": gpu,
                "note": _note(f"modal: import+load+lora+cuda {s['load_sec']:.0f} s, volume {vol}, no install, "
                              f"{SETTINGS_NOTE}")})
    for img in result["images"]:
        out.append({"phase": "generate", "seconds": round(img["seconds"], 2), "results": 1, "warm": img["warm"],
                    "workload": WORKLOAD, "gpu": gpu, "note": _note(f"{SETTINGS_NOTE}, modal")})
    return out


def to_jsonl(lines: list[dict]) -> str:
    return "".join(json.dumps(x) + "\n" for x in lines)


# ---- summary (local side) -------------------------------------------------------------------------------------
def summarize(result: dict, call_wall: float | None, return_wall: float | None) -> dict:
    """Numbers for the README / issue comment. call_wall / return_wall: local time.time() around .remote(), or None
    when recovered from a log (then call->entry and the round trip are null).
    Container-side wall clocks may be skewed against this PC: call->entry is approximate."""
    imgs = result["images"]
    cold = [i["seconds"] for i in imgs if not i["warm"]]
    warm = sorted(i["seconds"] for i in imgs if i["warm"])
    med = None
    if warm:
        n = len(warm)
        med = warm[n // 2] if n % 2 else (warm[n // 2 - 1] + warm[n // 2]) / 2
    rate = usd_per_sec(result["gpu_arg"])
    fn_sec = result["function_sec"]
    return {
        "gpu": gpu_name(result["gpu_arg"]),
        "device": result.get("device"),
        "images_ok": len(imgs),
        "images_failed": len(result.get("errors") or []),
        "first_image_sec": cold[0] if cold else None,
        "warm_median_sec": None if med is None else round(med, 3),
        "warm_mean_sec": round(sum(warm) / len(warm), 3) if warm else None,
        "generate_total_sec": round(sum(i["seconds"] for i in imgs), 2),
        "startup_load_sec": round(result["startup"]["load_sec"], 2),
        "downloads": [{"repo": d["repo"], "seconds": round(d["seconds"], 2), "gb": round(d["bytes"] / 1e9, 3)}
                      for d in result.get("downloads") or []],
        "volume": "cold" if result.get("downloads") else "warm",
        "import_to_entry_sec": result.get("import_to_entry_sec"),
        "call_to_entry_sec_approx": None if call_wall is None else round(result["entry_wall"] - call_wall, 2),
        "function_sec": round(fn_sec, 2),
        "local_round_trip_sec": None if call_wall is None or return_wall is None
        else round(return_wall - call_wall, 2),
        # GPU $/s x function time: a lower bound - Modal bills the container (boot, imports, CPU, memory) too.
        "gpu_usd_function_time_lower_bound": round(fn_sec * rate, 4),
        "usd_per_sec": rate,
    }


# ---- crossing the Modal pickle boundary -----------------------------------------------------------------------
# Modal pickles the return value. torch.__version__ is a torch.torch_version.TorchVersion (a str subclass), so a dict
# holding it cannot be unpickled on a PC without torch (DeserializationError after all images were made). The
# function therefore returns {"result_json": <json str>, "pngs": {id: bytes}}: only builtin types cross over.
RESULT_MARKER = "MONI_RESULT_JSON"


def to_plain(x):
    """Recursively turn x into builtin JSON types: str/int/float subclasses (TorchVersion, numpy scalars) become
    str/int/float, tuples/sets become lists, dict keys become str; anything else becomes str(x)."""
    if x is None or type(x) in (bool, int, float, str):
        return x
    if isinstance(x, bool):
        return bool(x)
    if isinstance(x, str):
        return str(x)
    if isinstance(x, int):
        return int(x)
    if isinstance(x, float):
        return float(x)
    if isinstance(x, dict):
        return {str(k): to_plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, set, frozenset)):
        return [to_plain(v) for v in x]
    if hasattr(x, "item") and callable(x.item):  # numpy / torch 0-d scalars
        try:
            return to_plain(x.item())
        except Exception:
            pass
    return str(x)


def result_line(result: dict) -> str:
    """One stdout line with the result (no PNGs) so the numbers survive in the `modal run` log."""
    return f"{RESULT_MARKER} {json.dumps(to_plain(result), separators=(',', ':'))}"


def parse_result_line(log_text: str) -> dict:
    """The last `MONI_RESULT_JSON {...}` line in a saved `modal run` log -> the result dict."""
    import re
    ansi = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
    found = None
    for line in log_text.splitlines():
        line = ansi.sub("", line)
        i = line.find(RESULT_MARKER + " ")
        if i >= 0:
            found = line[i + len(RESULT_MARKER) + 1:].strip()
    if found is None:
        raise ValueError(f"no {RESULT_MARKER} line in the log")
    return json.loads(found)


def write_outputs(result: dict, out_dir, call_wall: float | None, return_wall: float | None,
                  pngs: dict | None = None) -> dict:
    """Write timings.jsonl, result.json and (if any) png/<id>.png into out_dir. Returns the summary."""
    from pathlib import Path
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if pngs:
        (out_dir / "png").mkdir(exist_ok=True)
        for jid, data in pngs.items():
            (out_dir / "png" / f"{jid}.png").write_bytes(data)
    summary = summarize(result, call_wall, return_wall)
    (out_dir / "timings.jsonl").write_text(to_jsonl(timing_lines(result)), encoding="utf-8")
    (out_dir / "result.json").write_text(json.dumps({"summary": summary, **result}, indent=2), encoding="utf-8")
    return summary


def recover(log_path, out_dir) -> dict:
    """Rebuild timings.jsonl / result.json from a saved `modal run` log (when the local side failed)."""
    from pathlib import Path
    res = parse_result_line(Path(log_path).read_text(encoding="utf-8", errors="replace"))
    res["recovered_from_log"] = True
    return write_outputs(res, out_dir, None, None)


def main(argv: list[str] | None = None) -> int:
    import sys
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3 or args[0] != "recover":
        print("usage: python dogfood/modal_klein4b/klein_bench.py recover <modal-run-log> <out_dir>",
              file=sys.stderr)
        return 2
    summary = recover(args[1], args[2])
    print(json.dumps(summary, indent=2))
    print(f"\nwrote {args[2]}/timings.jsonl and result.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
