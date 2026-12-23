# Modal benchmark: Stable Audio 3, same settings as dogfood #9 (issue 13)

Reproduces the audio runs of https://github.com/reddol18/moni_pod/issues/9 (RunPod A40) on Modal with the same
library, models and generation settings, so seconds per clip/track, model load and download compare as closely as
Modal allows (https://github.com/reddol18/moni_pod/issues/13). Built like [`../modal_klein4b`](../modal_klein4b)
(the image benchmark that already ran) and keeps its lessons.

- `modal_app.py` - the Modal app (image, Volume, function, local entrypoint). **Spends money when run.**
- `sa3_bench.py` - pure helpers (settings, pins, job sets with dummy prompts, timings lines, summary, `recover`); no
  `modal` / `torch` import, tested in `tests/test_modal_audio_sa3.py`. Reuses the shared helpers of
  `../modal_klein4b/klein_bench.py` (Modal GPU table, `to_plain`, `MONI_RESULT_JSON` line); the image ships both.
- `out/` - results of each run (gitignored).

## What differs from #9

| | #9 (RunPod) | here (Modal) |
|---|---|---|
| GPU | A40 (GA102, 48 GB) | **A10** by default (same GA102 Ampere family, sm_86, but fewer SMs, lower clocks, 24 GB): the closest Modal has, **not the same GPU**. Modal has no A40. `--gpu L40S` is the alternative (Ada, 48 GB). |
| stable-audio-3 | git main, commit not recorded | pinned to `4007b6f2987bcb760626c2b4ae3e3541753984e9` (main on 2026-12-23, commit dated 2026-11-25; probably the same code #9 got) |
| install | `uv sync` from the repo lock + flash-attn wheel; pip install time counted in startup | image built once: torch/torchaudio `2.7.1+cu126`, the library from git at the pinned commit, the main dependencies at the repo `uv.lock` versions (transformers 5.8.0, huggingface-hub 1.7.1, hf-xet 1.4.2, tokenizers 0.22.2, safetensors 0.7.0, numpy 2.2.6, einops 0.8.2, einops-exts 0.0.4, soundfile 0.13.1, tqdm 4.67.3, packaging 26.0); startup has **no install** |
| flash-attn | 2.6.3 prebuilt wheel `flash_attn-2.6.3+cu126torch2.7-cp310-cp310-linux_x86_64.whl` (mjun0812/flash-attention-prebuild-wheels v0.7.16) | the **same version from the same release, cp311 build**: `https://github.com/mjun0812/flash-attention-prebuild-wheels/releases/download/v0.7.16/flash_attn-2.6.3+cu126torch2.7-cp311-cp311-linux_x86_64.whl`, always installed (the medium model needs it; the run stops if the library cannot import it). `result.json` records the URL (`flash_attn_wheel`) and the imported version. |
| Python | 3.10.20 | **3.11** (Modal debian_slim). Modal refuses 3.10 images: the modal client >= 1.7 rejects Python 3.10, and the workspace Image builder 2026.10 supports 3.11+ only. 3.11 is the lowest version both Modal and the library (`requires-python >=3.10`) accept. `result.json` records both (`python`, `python_9`). |
| numpy | 2.2.6 (repo `uv.lock` for Python < 3.11) | 2.2.6 kept (the lock would pick 2.4.3 for Python >= 3.11; #9's version has cp311 wheels) |
| model storage | pod disk | Modal Volume `moni-pod-sa3-cache` |
| processes | one `gen.py` process per model | one container call; models loaded one after the other (the first freed before the second loads) |

## Exact settings (from #9's `gen.py`)

- `StableAudioModel.from_pretrained(name)` with its default `model_half=True` (weights in fp16), then
  `model.generate(prompt=..., duration=..., seed=...)` - nothing else is passed, exactly as gen.py. So the library
  defaults apply: `steps=8`, `cfg_scale=1.0`, `duration_padding_sec=6.0`, `batch_size=1`, default sampler and
  sigmas. The container reads these defaults with `inspect` and stops if they differ (then the run would not compare).
- gen.py's local-load workaround: `ModelConfig.resolve` and `T5GemmaConditioner.__init__` are patched to read from
  the Volume (`/cache/models/<repo>/`), because `from_pretrained` insists on the Hub. `HF_HUB_OFFLINE=1` is set
  before the library is imported; the download runs earlier in a subprocess.
- Download include filter = the moni-pod workloads' (`model.safetensors`, `model_config.json`, `t5gemma-b-b-ul2/*`,
  licence files): `stabilityai/stable-audio-3-small-sfx` 3.49 GB, `stabilityai/stable-audio-3-medium` 10.45 GB.
- Batch 1, sequential, one fixed seed per item, 44.1 kHz stereo, everything on cuda, no offload, no compile.
- Timing per item: `model.generate()` to `torch.cuda.synchronize()`; the CPU copy and WAV encoding are not timed.
  The first successful item on each model is `warm: false` (cold), the rest `warm: true`.
- Startup per model: the library imports (once per container, added to each model's line because each #9 process
  paid them) + `from_pretrained` + `synchronize`. `result.json` keeps imports and loads apart.
- Job sets (dummy prompts written in `sa3_bench.py`, neutral generic sound/music descriptions; the #9 prompts are
  not used or needed - durations and steps fix the work):

| set | model | items | #9 A40 |
|---|---|---|---|
| `sfx` | small-sfx | 11: 2 s x 6, then 3 s x 5 | cold 1.37 s, warm 0.33-0.41 s |
| `music` | medium | 6 x 120 s, text only | cold ~2.5 s, warm 1.71 s |
| `a2a` (only with `--sets ...,a2a`) | medium | 6 x 120 s audio-to-audio, `init_noise_level` 0.7 x 3 then 0.85 x 3 | warm 2.50-2.54 s |

  For `a2a` the init audio is a **dummy** 120 s 44.1 kHz stereo 16-bit WAV (tones + a little noise, ~20.2 MiB)
  written inside the container. As in gen.py the timed span includes reading it (`torchaudio.load`, soundfile if no
  torchaudio backend works) and passing `init_audio=(sample_rate, waveform)` - generate() takes that order, the
  reverse of what `torchaudio.load` returns.
- VRAM: the stable-audio-3 README states peak allocated VRAM on H200 (unchunked decode): medium 120 s 6.49 GB,
  small 30 s 1.89 GB. One model is in memory at a time, so the A10's 24 GB should be ample; not measured on an A10
  yet - `result.json` records `peak_vram_gb` per model. If medium fails on A10, run `--gpu L40S`.
- `timeout=1200` s per call (A10: <= $0.33 GPU only), `scaledown_window=2` s, `max_containers=1`.

## Prerequisites (the user, once)

As for the image benchmark ("Modal first-time setup" in [`docs/dogfood-guide.md`](../../docs/dogfood-guide.md)):
Modal account and `modal token new` (by the user), payment method + usage limit lowered to $30, and the Modal secret
`huggingface-secret` with key `HF_TOKEN`. **Both models are gated**: the token's Hugging Face account must have
accepted the licences of `stabilityai/stable-audio-3-small-sfx` and `stabilityai/stable-audio-3-medium` (the account
that downloaded them for #9 has). A refused download stops the run before any model loads, with a message naming the
repo to accept.

## Commands for the user to approve

Run from the repo root. Each `modal run` builds/starts a GPU container and spends money.

```
# Optional smoke test (first time also builds the image and downloads both models, ~13.9 GB): 1 sfx clip + 1 track
modal run dogfood/modal_audio_sa3/modal_app.py --smoke

# Run 1 - #9 reproduction on A10: sfx (11 clips) + music (6 x 120 s); downloads if the Volume is empty
modal run dogfood/modal_audio_sa3/modal_app.py

# Run 2 - warm Volume (refuses to download), with audio-to-audio as well
modal run dogfood/modal_audio_sa3/modal_app.py --require-cached --sets sfx,music,a2a

# Alternative GPU
modal run dogfood/modal_audio_sa3/modal_app.py --require-cached --gpu L40S
```

Options: `--gpu` (`A10` default, or `L4`, `L40S`, `A100-40GB`, `A100-80GB`, `H100`, `H200`, `B200`; the table also
has `B300`, `RTX-PRO-6000`, `T4` since 2026-12-23, untested with this image),
`--sets sfx,music[,a2a]`, `--smoke` (first item of each set only, same durations), `--require-cached`,
`--save-audio` (also returns the WAVs and writes them to `out/<run>/wav/`, gitignored; off by default - about 20 MiB
per 120 s track), `--out <dir>`.

Nothing else is created: the Volume `moni-pod-sa3-cache` is created on first use and kept. The app is ephemeral.

## Expected cost

`uv run moni-pod estimate --workload sfx-stable-audio-3-small --count 11 --backend all` and
`... --workload music-stable-audio-3-medium --count 6 --backend all` (2026-12-23, with the user's recorded timings):

| workload, count | row | s/result | total time | total $ |
|---|---|---|---|---|
| sfx-stable-audio-3-small, 11 | Modal L40S | 0.2 A | 49 s A | 0.06 |
| | Modal A10 | no data | - | - |
| | NVIDIA A40 (RunPod, #9) | 0.4 M | 83 s A | 0.01 |
| music-stable-audio-3-medium, 6 | Modal L40S | 0.4 A | 51 s A | 0.06 |
| | Modal A10 | no data | - | - |
| | NVIDIA A40 (RunPod, #9) | 0.9 M | 7.1 m A (incl. copying WAVs off the pod) | 0.07 |

Modal A10 has no estimate (no measured or scalable seconds for it): this run is what fills it in. By hand: at A10
$0.99/h, a warm-Volume run (imports + 2 loads + 17 items, a few minutes) is roughly $0.05 GPU only. The first run adds
the image build (CPU, first time only; torch + flash-attn wheels) and the ~13.9 GB download into the Volume while the
GPU container waits. Modal also bills CPU and memory per second. Worst case per run is the timeout: 20 min x $0.99/h
= $0.33 GPU only (L40S: $0.66). Smoke + run 1 + run 2 should stay well under $2.

## After a run: import the timings

```
uv run moni-pod timing import "dogfood/modal_audio_sa3/out/<run>/timings.jsonl"
uv run moni-pod estimate --workload music-stable-audio-3-medium --count 6 --backend all
```

Lines name the GPU `Modal A10` (or `Modal L40S`), the workloads `sfx-stable-audio-3-small` and
`music-stable-audio-3-medium`, and carry notes with settings only (`120 s audio 8 steps cfg 1 fp16, modal`), never
prompts or ids. One download line per model (cold Volume only), one startup line per model, one generate line per
sfx clip and music track. **Audio-to-audio items are not in `timings.jsonl`** (no moni-pod workload describes them,
and they would raise the text-to-music median); they are in `result.json`. Do not import a `--smoke` run (one cold
item per set only).

If the local side fails after the run, rebuild the files from the `MONI_RESULT_JSON {...}` line of the saved log:

```
python dogfood/modal_audio_sa3/sa3_bench.py recover run.log dogfood/modal_audio_sa3/out/<run>
```

### Why this flash-attn wheel (Python 3.11)

- torch: `torch-2.7.1+cu126-cp311-cp311-manylinux_2_28_x86_64.whl` and the matching torchaudio are on
  `https://download.pytorch.org/whl/cu126` (checked 2026-12-23), so torch stays exactly as in #9.
- ABI: PyTorch 2.7 Linux wheels are built with `CXX11_ABI=1` on manylinux_2_28 (PyTorch 2.7.0 release notes). The
  mjun0812 wheels carry no ABI flag in their name because they are built against the PyTorch-index torch itself; #9
  ran the cp310 build from the same release with the same torch 2.7.1+cu126, so the cp311 build should load the same
  way.
- Dao-AILab's official releases have no flash-attn 2.6.3 build for torch 2.7; their first torch 2.7 cp311 build is
  2.7.4.post1 (`flash_attn-2.7.4.post1+cu12torch2.7cxx11abiTRUE-cp311-cp311-linux_x86_64.whl` would be the one
  matching the torch ABI, not `cxx11abiFALSE`). Kept as the fallback if the 2.6.3 cp311 wheel fails to import; that
  would change the flash-attn version against #9.

## Not verified yet (no run made)

- The image build on Python 3.11 (resolver accepting the installed `torch 2.7.1+cu126` for the library's
  `torch==2.7.1`, the cp311 flash-attn wheel on Modal's debian_slim, numpy 2.2.6 with the other pins).
- Python 3.11 instead of #9's 3.10 changing the timings (not expected for GPU-bound work, but not measured).
- `torchaudio.load` having a backend in the image (soundfile fallback is in place).
- Medium on the A10's 24 GB, and whether the flash-attn wheel covers sm_86 kernels the A10 needs (#9's A40 is also
  sm_86, so it should).
