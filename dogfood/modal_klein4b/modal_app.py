"""FLUX.2 [klein] 4B + pixel-art LoRA on Modal, same settings as the dogfood #10 RunPod runs (issue 13).

Spends money on Modal: run it only after the user approved the command (README.md in this folder).

    modal run dogfood/modal_klein4b/modal_app.py                 # L40S, 37 images (compare with #10-B)
    modal run dogfood/modal_klein4b/modal_app.py --gpu L4
    modal run dogfood/modal_klein4b/modal_app.py --count 2       # smoke test
    modal run dogfood/modal_klein4b/modal_app.py --save-images   # also copy the PNGs into out/ (gitignored)
    modal run dogfood/modal_klein4b/modal_app.py --require-cached  # refuse to download (warm Volume only)

Writes out/<time>-<gpu>/timings.jsonl (for `moni-pod timing import`) and result.json (versions, GPU name, numbers).
Pure helpers live in klein_bench.py (no modal / torch import there).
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

import klein_bench as kb  # noqa: E402  (modal run puts this folder on sys.path; the image mounts it at /root)

image = (
    modal.Image.debian_slim(python_version=kb.PYTHON)
    .apt_install("git")  # diffusers is pinned to a git commit
    .uv_pip_install(kb.TORCH, index_url=kb.TORCH_INDEX)  # CUDA 12.6 wheel and its deps, as on the #10 pod
    .uv_pip_install(*kb.PIP_PINS)
    .env({"HF_XET_HIGH_PERFORMANCE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"})
    .add_local_file(Path(__file__).with_name("klein_bench.py"), "/root/klein_bench.py")
)
volume = modal.Volume.from_name(kb.VOLUME, create_if_missing=True, version=2)
app = modal.App("moni-pod-klein4b-bench")

_DOWNLOAD = """
import json, sys
from huggingface_hub import snapshot_download
a = json.loads(sys.argv[1])
snapshot_download(repo_id=a["repo"], allow_patterns=a["include"], local_dir=a["dest"])
"""
_MARKER = ".moni_complete.json"


def _dir_bytes(dest: Path) -> int:
    return sum(p.stat().st_size for p in dest.rglob("*")
               if p.is_file() and ".cache" not in p.relative_to(dest).parts and p.name != _MARKER)


def _ensure(repo: str, include: list[str], require_cached: bool) -> dict | None:
    """Download repo into the Volume unless it is already complete there. Returns the download timing or None.
    Runs in a subprocess so huggingface_hub is not imported in this process before HF_HUB_OFFLINE is set."""
    dest = Path(kb.model_dir(repo))
    if (dest / _MARKER).exists():
        return None
    if require_cached:
        raise RuntimeError(f"{repo} is not on the Volume and --require-cached was given")
    dest.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    subprocess.run([sys.executable, "-c", _DOWNLOAD, json.dumps({"repo": repo, "include": include,
                                                                  "dest": str(dest)})], check=True)
    sec = time.perf_counter() - t0
    size = _dir_bytes(dest)
    (dest / _MARKER).write_text(json.dumps({"bytes": size, "seconds": sec}))
    volume.commit()
    return {"repo": repo, "seconds": sec, "bytes": size}


def _versions() -> list[str]:
    from importlib import metadata
    return sorted({f"{d.metadata['Name']}=={d.version}" for d in metadata.distributions() if d.metadata["Name"]},
                  key=str.lower)


@app.function(image=image, gpu=kb.DEFAULT_GPU, volumes={kb.CACHE: volume},
              secrets=[modal.Secret.from_name(kb.SECRET, required_keys=["HF_TOKEN"])],
              timeout=kb.TIMEOUT_SEC, scaledown_window=kb.SCALEDOWN_SEC, max_containers=1)
def bench(gpu_arg: str, count: int, save_images: bool, require_cached: bool) -> dict:
    entry_wall, entry_perf = time.time(), time.perf_counter()
    jobs = kb.dummy_jobs(count)

    downloads = [d for d in (_ensure(kb.MODEL, list(kb.MODEL_INCLUDE), require_cached),
                             _ensure(kb.LORA, [kb.LORA_FILE], require_cached)) if d]

    os.environ["HF_HUB_OFFLINE"] = "1"  # as gen.py: a hidden download fails loudly
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    # --- startup: imports + pipeline load + LoRA + move to GPU (gen.py's startup, without the pip install)
    t0 = time.perf_counter()
    import safetensors.torch as st
    import torch
    from diffusers import Flux2KleinPipeline

    pipe = Flux2KleinPipeline.from_pretrained(kb.model_dir(kb.MODEL), torch_dtype=torch.bfloat16)
    raw = st.load_file(os.path.join(kb.model_dir(kb.LORA), kb.LORA_FILE))
    lora = kb.filter_lora(raw)
    pipe.load_lora_weights(lora, adapter_name="pixel")
    pipe.set_adapters(["pixel"], adapter_weights=[kb.LORA_SCALE])
    pipe.to("cuda")
    torch.cuda.synchronize()
    load_sec = time.perf_counter() - t0

    images, errors, pngs = [], [], {}
    done = 0  # the first successful image is the cold one
    for j in jobs:
        try:
            g = torch.Generator(device="cuda").manual_seed(j["seed"])
            t = time.perf_counter()
            img = pipe(prompt=j["prompt"], height=kb.HEIGHT, width=kb.WIDTH, num_inference_steps=kb.STEPS,
                       guidance_scale=kb.GUIDANCE, generator=g).images[0]
            torch.cuda.synchronize()
            sec = time.perf_counter() - t  # PNG encoding below is not timed
            images.append({"id": j["id"], "seed": j["seed"], "seconds": sec, "warm": done > 0})
            done += 1
            if save_images:
                import io
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                pngs[j["id"]] = buf.getvalue()
            print(f"{done}/{len(jobs)} {j['id']} {sec:.2f} s", flush=True)
        except Exception as e:  # one bad image must not lose the run; no prompt text in the record
            errors.append({"id": j["id"], "error": type(e).__name__})
            print(f"FAILED {j['id']}: {type(e).__name__}", flush=True)

    import diffusers
    props = torch.cuda.get_device_properties(0)
    # Only builtin types may cross the pickle boundary: torch.__version__ is a TorchVersion (str subclass) and the
    # local PC has no torch, so unpickling it failed after all 37 images were made. Cast here, and kb.to_plain below.
    res = {
        "gpu_arg": str(gpu_arg),
        "device": str(torch.cuda.get_device_name(0)),
        "device_mem_gb": round(float(props.total_memory) / 1e9, 1),
        "torch": str(torch.__version__), "torch_cuda": str(torch.version.cuda),
        "diffusers": str(diffusers.__version__),
        "versions": _versions(),
        "settings": {"width": kb.WIDTH, "height": kb.HEIGHT, "steps": kb.STEPS, "guidance": kb.GUIDANCE,
                     "lora": kb.LORA, "lora_scale": kb.LORA_SCALE, "lora_fused": False,
                     "lora_tensors_kept": len(lora), "lora_tensors_total": len(raw), "dtype": "bf16",
                     "batch": 1, "offload": False, "compile": False, "vae_tiling": False},
        "downloads": downloads,
        "startup": {"load_sec": load_sec},
        "images": images,
        "errors": errors,
        "import_to_entry_sec": round(entry_perf - _IMPORT_PERF, 3),
        "entry_wall": entry_wall,
        "function_sec": time.perf_counter() - entry_perf,
    }
    res = kb.to_plain(res)
    print(kb.result_line(res), flush=True)  # one line: `klein_bench.py recover <log> <out>` if the local side fails
    # JSON string + plain {str: bytes}: no third-party type reaches the local unpickler.
    return {"result_json": json.dumps(res), "pngs": {str(k): bytes(v) for k, v in pngs.items()}}


@app.local_entrypoint()
def main(gpu: str = kb.DEFAULT_GPU, count: int = kb.COUNT, save_images: bool = False,
         require_cached: bool = False, out: str = ""):
    kb.gpu_name(gpu)  # unknown GPU -> error before the function is called
    kb.dummy_jobs(count)  # count out of range -> error before the function is called
    fn = bench if gpu == kb.DEFAULT_GPU else bench.with_options(gpu=gpu)
    call_wall = time.time()
    ret = fn.remote(gpu, count, save_images, require_cached)
    return_wall = time.time()

    res = json.loads(ret["result_json"])
    pngs = ret.get("pngs") or {}
    out_dir = Path(out) if out else Path(__file__).parent / "out" / f"{time.strftime('%Y%m%d-%H%M%S')}-{gpu}"
    summary = kb.write_outputs(res, out_dir, call_wall, return_wall, pngs)
    print(json.dumps(summary, indent=2))
    print(f"\nwrote {out_dir / 'timings.jsonl'}"
          + (f" and {len(pngs)} PNGs in {out_dir / 'png'}" if pngs else ""))
    print(f"import: uv run moni-pod timing import \"{out_dir / 'timings.jsonl'}\"")
