# Modal benchmark: FLUX.2 [klein] 4B, same settings as dogfood #10 (issue 13)

Reproduces the image runs of https://github.com/reddol18/moni_pod/issues/10 (RunPod A40 and L40S) on Modal with
identical generation settings, so the seconds per image, model load and download compare directly
(https://github.com/reddol18/moni_pod/issues/13).

- `modal_app.py` - the Modal app (image, Volume, function, local entrypoint). **Spends money when run.**
- `klein_bench.py` - pure helpers (settings, dummy prompts, LoRA filter, timings lines, summary); no `modal` or
  `torch` import, tested in `tests/test_modal_klein4b.py`.
- `out/` - results of each run (gitignored).

## What it measures

| Number | How |
|---|---|
| Download (cold Volume only) | `snapshot_download` of the model into the Modal Volume `moni-pod-klein4b-cache`, seconds and bytes on disk; same include filter as moni-pod's workload `image-flux2-klein-4b-1024` (`model_index.json`, `scheduler/*`, `text_encoder/*`, `tokenizer/*`, `transformer/*`, `vae/*`; 15.98 GB). The LoRA download (0.33 GB) is in `result.json` only. With `HF_XET_HIGH_PERFORMANCE=1`, as moni-pod's RunPod prefetch. |
| Startup | from just before `import torch` to the pipeline on cuda: imports + `from_pretrained` + LoRA + `.to("cuda")` + `synchronize`. No pip install (the image has the libraries); the #10 RunPod startup included the install, so compare against its "load" seconds in the note. |
| Per image | `pipe()` call to `torch.cuda.synchronize()`; PNG encoding excluded. The first successful image is `warm: false` (cold), the rest `warm: true`. |
| Container start → function entry | `import_to_entry_sec` (module import in the container to function entry) and `call_to_entry_sec_approx` (local `.remote()` call to function entry; includes scheduling and boot; container and PC clocks may differ). |
| Function time | function entry to return; × GPU $/s = `gpu_usd_function_time_lower_bound` (Modal also bills the container's boot/imports and CPU/memory). |
| Versions, GPU | every installed `name==version`, `torch.version.cuda`, `torch.cuda.get_device_name(0)` and its memory - in `result.json`. |

## Exact settings (from the #10 sessions, `gen.py` there)

- Model `black-forest-labs/FLUX.2-klein-4B`, `Flux2KleinPipeline`, `torch_dtype=torch.bfloat16`.
- LoRA `Limbicnation/pixel-art-lora` (`pytorch_lora_weights.safetensors`), adapter weight 1.0, **not fused**, with
  gen.py's tensor filter: drop keys containing `modulation`, `context_embedder`, `x_embedder`, `time_guidance`,
  `norm_out` or `proj_out` (keeps 160 of 172 tensors; the full LoRA gave dark noise on #10). `result.json` records the
  kept/total counts.
- 1024 x 1024, `num_inference_steps=4`, `guidance_scale=1.0`, batch 1, sequential, one fixed seed per image via
  `torch.Generator(device="cuda").manual_seed(seed)`; everything on cuda, no offload, no `torch.compile`, no VAE tiling.
- 37 images, **dummy prompts** generated in `klein_bench.py` (neutral pixel-art game-asset descriptions, 40+
  characters, distinct ids and seeds). The #10 project prompts are not used or needed: steps and resolution fix the
  work per image.
- Image: Debian slim, Python 3.12, `torch==2.14.1+cu126` (PyTorch cu126 index), diffusers at git
  `7db8167bea15e9ee2db2dc23d0436ddfa6f719a8`, transformers 5.27.0, peft 0.22.0, accelerate 1.16.0, safetensors 0.8.0,
  huggingface-hub 2.6.0, hf-xet 1.8.2 - the versions in #10's `setup_freeze.txt`. Other dependencies are resolved
  at build time; compare `versions` in `result.json` with that file.
- GPU `L40S` by default (to compare with #10-B on a RunPod L40S); `--gpu` takes any `gpu=` value in moni-pod's Modal
  table: `A10`, `L4`, `L40S`, `A100-40GB`, `A100-80GB`, `H100`, `H200`, `B200`, and since 2026-12-23 `B300`,
  `RTX-PRO-6000`, `T4` - but do not pick those three here: T4 has no bf16, and B300 (CUDA 13.1+) / RTX PRO 6000
  are not covered by this image's cu126 torch build (not tested).
- `timeout=1200` s per call (hard cap: 20 min, L40S <= $0.67 GPU only), `scaledown_window=2` s (Modal's minimum),
  `max_containers=1`.

## Prerequisites (the user, once)

See "Modal first-time setup" in [`docs/dogfood-guide.md`](../../docs/dogfood-guide.md). In short, all by the user:

1. Modal account; `uv tool install modal`; **the user** runs `modal token new` (agents never touch `~/.modal.toml`).
2. Payment method added (else the credit is $1/month and the limit is fixed at $1), then the workspace usage limit
   lowered from the default $42.50 to $30.
3. Modal secret `huggingface-secret` (the Hugging Face template's default name) with key `HF_TOKEN` (a Hugging Face read token), created by the user in the dashboard.
   The model is not gated; the function refuses to start without the secret (`required_keys=["HF_TOKEN"]`).

## Commands for the user to approve

Run from the repo root. Each `modal run` builds/starts a GPU container and spends money; moni-pod's lock raises the
permission prompt for it every time.

```
# Run 1 - cold: image build (first time only) + 15.98 GB download into the Volume + 37 images on L40S
modal run dogfood/modal_klein4b/modal_app.py

# Run 2 - warm Volume: no download (refuses to download if the files are missing)
modal run dogfood/modal_klein4b/modal_app.py --require-cached
```

Options: `--gpu L4` (or another GPU above), `--count 2` (smoke test), `--save-images` (also returns the PNGs and
writes them to `out/<time>-<gpu>/png/`, gitignored; off by default - the images are not needed for timing),
`--out <dir>`.

Nothing else is created: the Volume `moni-pod-klein4b-cache` is created on first use and kept (storage billing for
Modal Volumes was not verified, ADR-0012). The app is ephemeral (`modal run`): it stops when the command returns.

## Expected cost

`moni-pod estimate --workload image-flux2-klein-4b-1024 --count 37 --backend all` (with the #10 timings recorded)
shows **Modal L40S ~$0.12, GPU only, assumed** for 37 images. Add for run 1: the image build (CPU, first time
only) and the 15.98 GB download into the Volume (a few minutes at L40S $1.99/h while the GPU container waits on
the network). Modal also bills CPU and memory per second. Worst case per run is the timeout: 20 min x $1.99/h =
$0.66 GPU only on L40S. Run 1 + run 2 should stay well under $2 (the moni-pod session budget) and inside the $30
credit.

## After a run: import the timings

```
uv run moni-pod timing import "dogfood/modal_klein4b/out/<time>-L40S/timings.jsonl"
uv run moni-pod estimate --workload image-flux2-klein-4b-1024 --count 37 --backend all
```

Each line names the GPU as `Modal L40S` (`Modal <name>` as in estimate's Modal rows) and the workload
`image-flux2-klein-4b-1024`; notes hold settings only (`1024px 4 steps cfg 1.0 lora 1.0 bf16, modal`), never prompts
or ids. Since 0.2.4 estimate uses them for Modal rows only: seconds per image measured on `Modal L40S` for the
`Modal L40S` row; download and startup measured on Modal for every Modal row (RunPod rows keep their own, which
include the pip install). A Modal measurement is not scaled to other Modal GPUs; those keep the RunPod-based
figure. Import run 2's file too: its startup is the warm-Volume load, and it has no download line.

### If `timings.jsonl` is missing (local side failed after the run)

The function returns `{"result_json": <JSON string>, "pngs": {id: PNG bytes}}` - only builtin types, so the local
side needs no `torch` to unpickle it (a `torch.__version__` in the old return value raised `DeserializationError`
after all 37 images were made). PNGs stay raw bytes in a separate plain dict rather than base64 in the JSON (no
33% overhead). As a safety net the function also prints the result (without PNGs) as one line
`MONI_RESULT_JSON {...}` before returning. If the local entrypoint still fails, save the `modal run` output (or copy
it from the app's logs in the Modal dashboard) and rebuild the files from that line:

```
python dogfood/modal_klein4b/klein_bench.py recover run.log dogfood/modal_klein4b/out/<time>-L40S
```

It writes `timings.jsonl` and `result.json` (marked `recovered_from_log`; the local call->entry and round-trip
numbers are null because the local clock readings are lost). Runs made before this fix do not print that line.

`result.json` holds the summary (first image, warm median/mean, startup, downloads, call→entry, function time),
the versions and the per-image seconds with dummy ids and seeds.
