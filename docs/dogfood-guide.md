# Dogfood guide — one generation session through moni-pod (issues 9 and 10)

For the agent that runs the dogfood sessions of https://github.com/reddol18/moni_pod/issues/9 (sound effects and
music) and https://github.com/reddol18/moni_pod/issues/10 (FLUX.1-dev images, Wan 14B video) from another project
folder, with the moni-pod plugin installed (0.2.0 or later).

## Ground rules

- **You cannot start, resume, extend or delete pods.** The user types `/moni-pod:gpu-start`, `/moni-pod:gpu-extend`
  and `/moni-pod:gpu-stop`; you prepare the exact arguments and ask them to type it. Every other path (RunPod MCP
  tools, `runpodctl`, the REST API) is locked by the plugin and must not be tried.
- **Never read or print secrets**: not the RunPod API key (`.env`, `RUNPOD_API_KEY`), not the Hugging Face token, not
  `~/.modal.toml`. moni-pod reads the RunPod key itself; you only run `moni-pod` commands.
- **Timings are numbers and ids only.** Never put prompts, captions, output file names or generated content in a
  timing or its note. The note is for settings: resolution, steps, seconds of audio.
- **Copy results off the pod before the user deletes it.** A stopped pod still bills its disk.

`MONI` below means the prefix the session-start context shows:
`uv run --quiet --project "<moni-pod plugin dir>" moni-pod`. All `MONI` commands used here are read-only on
RunPod except what the user's slash commands do.

## Before the first session (the user, once)

1. Hugging Face: accept the licence of each gated model on its model page while logged in
   (`black-forest-labs/FLUX.1-dev`, `stabilityai/stable-audio-open-1.0`, and for issue 9 the three Stable Audio 3.0
   repos `stabilityai/stable-audio-3-small-sfx`, `stabilityai/stable-audio-3-small-music`,
   `stabilityai/stable-audio-3-medium` - each needs its own acceptance; access is granted automatically), and create
   a **read** token.
2. RunPod console → **Secrets** → create a secret named e.g. `hf_token` with that token as its value. moni-pod passes
   only the reference `{{ RUNPOD_SECRET_hf_token }}` in the pod environment as `HF_TOKEN`; the token itself never
   appears in a command, the ledger or a log. Check the name with `MONI secrets` (read-only, names only); the quote
   refuses a `--hf-secret` name the account does not have.
3. **Unverified**: RunPod documents secret references for pod templates and pod env; that the reference resolves in a
   pod created through the REST API (`POST /v2/pods`, which moni-pod uses) has not been checked yet. The first
   session with `--hf-secret` checks it: if `prefetch-status` shows `failed` with 401/403, the reference did not
   resolve (or the licence was not accepted). Record which one it was in the issue.

## One session, step by step

### 0. Prepare and test the generation script before the pod exists

The pod bills from the moment it starts. In dogfood #9 most of the 1 h 08 min session went to reading the library's
code and fixing shell quoting inside the pod, not to generating. Before asking for `/moni-pod:gpu-start`:

- Write the whole generation script locally (loading from `/workspace/models/...`, the timing helper below, output
  paths, the job list in a separate JSON file) and a small `run.sh` that runs it with its logs redirected to files.
- Read the library's loading code now, not on the pod (see "Libraries that re-download" below).
- Test what you can without a GPU: `python -m py_compile gen.py`, the imports in a local venv, the JSON jobs file,
  and if the library runs on CPU, one tiny job.
- On the pod, copy the files over with `scp` and run `bash run.sh` (or `nohup bash run.sh &`). Do not type multi-line
  Python or nested quotes through `ssh "..."`: each quoting mistake costs a round trip of GPU time.
- **Check a LoRA early** (dogfood #10, https://github.com/reddol18/moni_pod/issues/10): a LoRA that loads without an
  error can still ruin every image. In #10 a pixel-art LoRA on FLUX.2 [klein] 4B turned every image into dark noise,
  also at scale 0.5 and 512 px, and finding it cost extra pod time. Before the pod, try the LoRA locally (CPU or a
  small GPU) at low resolution and few steps if the model fits; on the pod, generate **one** image first, copy it off
  and look at it before starting the batch. The fix for that LoRA is the tensor filter under "Model notes" below.
- **Record the library versions with each session**: `pip freeze > /workspace/out/pip-freeze.txt` (into the run
  folder you copy off). With diffusers installed from git main (FLUX.2 [klein] needs it), two sessions a day apart
  can run different code and give different results or timings; the freeze file shows which version made which
  results.

### 1. Estimate (read-only)

```
MONI estimate                                   # lists workload ids
MONI estimate --workload <id> --count <N> [--max-wait S] [--budget USD] [--mode interactive]
```

Or invoke the Skill `moni-pod:gpu-estimate`. Show the user the table. `A` = assumed, `M` = measured, `>=` = startup
not measured yet, `no data` = nothing published (MusicGen and Stable Audio Open 1.0 have no seconds-per-result figure until you
measure one - pick the GPU from `moni-pod list` / `/moni-pod:gpu-list` by VRAM and price; the Stable Audio 3.0
rows are the README's H200 times scaled by TFLOPS, crude until measured). Without `--budget`, the session budget (default $2) applies to every row; when nothing fits, the
output names the cheapest option and the `--budget` it needs. Save the output: step 8 compares against it.

### 2. Ask the user to start the pod

Give the user the exact line to type (ready-made lines below). The slash command shows a quote (GPU, rate, stock
level, max cost, model size, estimated download time and its billed cost) and asks the user to confirm. Note from
the quote: GPU, $/h, stock level, max cost, estimated download.

### 3. SSH address

```
MONI status --json
```

Take `ssh_host`, `ssh_port`, `ssh_user` of the pod (its entry in `"rows"`). Since 0.2.1 `this_session` is decided
against `CLAUDE_CODE_SESSION_ID` when `--session` is not given (same as `/moni-pod:gpu-stop`'s `*`); the JSON's
`session_id` shows which id was used. Then `ssh -p <port> <user>@<host>`.
The model is downloaded to `/workspace/models/<org>/<repo>` in the background from container start.

### 4. Download progress

```
MONI prefetch-status --pod <pod id>
```

States: `installing` → `downloading` → `done` | `failed`. When `done`, it records the measured download time and
size in the ledger and in timings (phase `download`) by itself - do not record it again. Install your dependencies
while it downloads. Do not run `pkill -f python` on the pod: it kills the download.

### 5. Generate and time it

Put the helper below on the pod (e.g. `/workspace/moni_timing.py`) and use it in your generation script. It appends
one JSON line per measurement to `/workspace/moni_timings.jsonl`. Order of a session:

1. Time the dependency install in the shell:
   `s=$(date +%s); pip install ...; echo $(( $(date +%s) - s )) > /workspace/install_sec`
2. `with timed("startup"):` around loading the pipeline from `/workspace/models/...` (the helper adds the install
   seconds, so one startup entry = install + load).
3. `with timed("generate", warm=False):` around the **first** result (cold).
4. `with timed("generate", warm=True):` around each following result (warm), or one block with `results=N`.

```python
# moni_timing.py - pod side helper for moni-pod timing import (numbers only, never prompts or outputs)
import json, os, time
from contextlib import contextmanager

LOG = "/workspace/moni_timings.jsonl"

@contextmanager
def timed(phase, *, warm=False, results=1, note=""):
    """phase: 'startup' or 'generate'. note: settings only, e.g. '1024px 28 steps' (max 120 chars)."""
    t0 = time.perf_counter()
    yield
    sec = time.perf_counter() - t0
    if phase == "startup" and os.path.exists("/workspace/install_sec"):
        sec += float(open("/workspace/install_sec").read().strip() or 0)
    rec = {"phase": phase, "seconds": round(sec, 2), "results": results, "warm": warm}
    if note:
        rec["note"] = note[:120]
    with open(LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")
```

Example (FLUX.1-dev, diffusers):

```python
import torch
from diffusers import FluxPipeline
from moni_timing import timed

with timed("startup"):
    pipe = FluxPipeline.from_pretrained("/workspace/models/black-forest-labs/FLUX.1-dev",
                                        torch_dtype=torch.bfloat16).to("cuda")
for i, prompt in enumerate(prompts):            # prompts stay in your script, never in a timing
    with timed("generate", warm=i > 0, note="1024px 28 steps"):
        img = pipe(prompt, height=1024, width=1024, num_inference_steps=28).images[0]
    img.save(f"/workspace/out/img_{i:02d}.png")
```

Model notes:
- **Wan2.1 I2V 14B**: the repo is the original layout; run the official `generate.py` from
  https://github.com/Wan-Video/Wan2.1 (`--task i2v-14B --size 1280*720 --ckpt_dir /workspace/models/Wan-AI/Wan2.1-I2V-14B-720P
  --offload_model True --image ...`). Each `generate.py` call loads the model again, so every clip is a cold run:
  time the whole call as `generate` with `warm=False`, and note it. The published figures (40 steps, offload) are
  what `estimate` compares against.
- **MusicGen large** (transformers): `MusicgenForConditionalGeneration` / `AutoProcessor` from
  `/workspace/models/facebook/musicgen-large`; about 50 tokens per second of audio (`max_new_tokens=1500` ≈ 30 s).
  Note the seconds of audio in the note.
- **Stable Audio 3.0** (what issue 9 uses; workloads `sfx-stable-audio-3-small`, `music-stable-audio-3-small`,
  `music-stable-audio-3-medium`): runs with the official library https://github.com/Stability-AI/stable-audio-3
  (`uv sync`, `from stable_audio_3 import StableAudioModel`), not diffusers; follow its README to load from
  `/workspace/models/stabilityai/<repo>`. 44.1 kHz stereo. **Medium needs Flash Attention 2** (an Ampere or newer
  GPU, e.g. A40, A6000, RTX 4090); without it the README warns the output can be a static glitch sound. Note the
  seconds of audio and steps in the note (defaults: SFX 7 s, small music 120 s, medium 180 s). `estimate` scales
  the README's H200 times (steps and method not stated) to other GPUs - your measurement replaces them.
- **Libraries that re-download into the HF cache** (found in dogfood #9 with Stable Audio 3.0): some loaders take a
  model *name* and fetch it from the Hub into `~/.cache/huggingface` themselves - `StableAudioModel.from_pretrained()`
  ignores the files moni-pod already put in `/workspace/models/...`. A hidden second download bills GPU time and
  container disk. The fix used in #9: set `HF_HUB_OFFLINE=1` **before** importing the library, so any Hub download
  fails loudly instead of running, and redirect the library's own path lookups to the prefetch directory. For
  stable-audio-3 (as of the version used in #9) that is `ModelConfig.resolve` (model config + checkpoint) and the
  T5Gemma text encoder (`T5GemmaConditioner`, which also takes a `model_path`):

  ```python
  import os
  os.environ["HF_HUB_OFFLINE"] = "1"          # before any HF import: a download now raises instead of billing
  import stable_audio_3.model_configs as mc
  from stable_audio_3.models import conditioners as C
  from stable_audio_3 import StableAudioModel

  ROOT = "/workspace/models/"                  # where --model put the files

  def _local(self):                            # model config + checkpoint from the prefetch directory
      d = ROOT + self.repo_id
      return d + "/" + self.config_path, d + "/" + self.ckpt_path
  mc.ModelConfig.resolve = _local

  _orig = C.T5GemmaConditioner.__init__
  def _init(self, *a, **k):                    # text encoder: local folder instead of repo_id + subfolder
      rid, sub = k.get("repo_id"), k.get("subfolder")
      if rid and sub and os.path.isdir(ROOT + rid + "/" + sub):
          k.update(model_path=ROOT + rid + "/" + sub, repo_id=None, subfolder=None)
      _orig(self, *a, **k)
  C.T5GemmaConditioner.__init__ = _init

  model = StableAudioModel.from_pretrained("small-sfx")   # now loads only from /workspace/models
  ```

  These are internal names and can change between versions: read the library's loader before the session (step 0)
  and check that the first load with `HF_HUB_OFFLINE=1` succeeds. For other libraries, look for an option that takes
  a local path (`from_pretrained("/workspace/models/<org>/<repo>")` in diffusers and transformers) before patching
  anything. (Technique from the dogfood #9 session, https://github.com/reddol18/moni_pod/issues/9.)
- **FLUX.2 [klein] 4B + a LoRA** (workload `image-flux2-klein-4b-1024`; `Flux2KleinPipeline` from diffusers git
  main, `num_inference_steps=4`, `guidance_scale=1.0`). In dogfood #10 (diffusers 0.44.0.dev0) loading the
  pixel-art LoRA whole with `pipe.load_lora_weights(<dir>)` gave dark noise. Of its 172 tensors, 12 belong to
  modulation, `context_embedder`, `x_embedder` and `proj_out`; loading only the 160 attention / feed-forward
  tensors gave normal images with the style kept. Filter the state dict and pass the dict itself (technique from
  the dogfood #10 session, https://github.com/reddol18/moni_pod/issues/10; its script also skips `time_guidance`
  and `norm_out` keys in case a LoRA has them):

  ```python
  import os
  import safetensors.torch as st

  LORA = "/workspace/models/<org>/<lora repo>/pytorch_lora_weights.safetensors"
  raw = st.load_file(LORA)
  SKIP = ("modulation", "context_embedder", "x_embedder", "time_guidance", "norm_out", "proj_out")
  lora = {k: v for k, v in raw.items() if not any(s in k for s in SKIP)}   # attention / feed-forward only
  print(f"LoRA tensors kept {len(lora)} of {len(raw)}")                   # #10: 160 of 172
  pipe.load_lora_weights(lora, adapter_name="style")
  pipe.set_adapters(["style"], adapter_weights=[1.0])
  pipe.to("cuda")
  ```

  The key names depend on the LoRA and the diffusers version: print the dropped keys once and check that only
  non-attention layers go. Whether a LoRA needs this is not known in advance - check the first image (step 0).
- **Stable Audio Open 1.0** (diffusers, not used by #9 any more): `StableAudioPipeline` from
  `/workspace/models/stabilityai/stable-audio-open-1.0`; the model card example uses `num_inference_steps=200`,
  `audio_end_in_s=10.0`. Note steps and length.

Then copy the timings file back and import it:

```
scp -P <port> <user>@<host>:/workspace/moni_timings.jsonl .
MONI timing import moni_timings.jsonl --pod <pod id> --workload <workload id>
MONI timing list
```

`--pod` fills the GPU from the ledger. A workload id that `MONI estimate` does not list prints a WARNING with the
closest known ids (still recorded; add `--strict` to refuse) - fix a typo before going on. A line with any key other than `phase, seconds, results, warm, workload,
gpu, gb, mb, model, note` refuses the whole file and nothing is recorded; fix it and import again. Single entries:
`MONI timing add --phase generate --seconds 42 --pod <pod id> --workload <id> --warm` (Skill `moni-pod:gpu-timing`).

If you download a model by hand (issue 10 session A, baseline), time it and record it yourself:
`MONI timing add --phase download --seconds S --gb G --model <org/repo> --pod <pod id> --note "plain, no filter"`.

### 6. Copy results off

The pod bills while you copy. In dogfood #10, 37 PNGs (1024 px, 56 MB) took about 100-105 s over `scp -r` on both
GPUs - longer than generating them (49-86 s). `moni-pod estimate` counts this retrieval time in the total (0.2.2,
ADR-0013), so keep it short:

- **Pack the outputs into one archive** before copying: many small files are slower over scp than one file.
  On the pod: `tar -C /workspace -cf /workspace/out.tar out` (PNG, WebP and MP3 are already compressed, so plain
  `tar` is enough; use `tar -czf` for WAV or text). Then `scp -P <port> <user>@<host>:/workspace/out.tar .` and
  `tar -xf out.tar` locally (Windows 10 and later ship `tar`).
- **Copy compressed preview/listening copies first** (small WebP/JPEG previews, MP3s), look at them with the user,
  and copy the full-size files only for the results that are kept.
- **Time the copy and record it** so `estimate` uses your connection's real speed (MB/s) and the real size per
  result instead of the assumed ones:

  ```
  # PowerShell, local
  $s = Get-Date; scp -P <port> <user>@<host>:/workspace/out.tar .; ((Get-Date) - $s).TotalSeconds
  (Get-Item out.tar).Length / 1MB
  MONI timing add --phase retrieve --seconds <S> --mb <MB> --results <N> --pod <pod id> --workload <id> --note "scp, 1 tar"
  ```

Check the files locally. Count generated vs usable results with the user (counts only).

For audio, copy compressed listening copies, not the WAVs: in dogfood #9 a 120 s 44.1 kHz stereo WAV was 21 MB and
the same clip as MP3 1.9 MB. On the pod (`apt-get install -y ffmpeg` if it is missing):

```
mkdir -p /workspace/out_mp3
for f in /workspace/out/*.wav; do ffmpeg -loglevel error -y -i "$f" -b:a 192k "/workspace/out_mp3/$(basename "${f%.wav}").mp3"; done
```

then `scp -r` the `out_mp3` folder. Copy a WAV only when it is needed (the clips the user keeps for editing or the
final build), and do that before the user deletes the pod.

### 7. Ask the user to stop

Ask the user to type `/moni-pod:gpu-stop`. They choose stop (disk keeps billing) or delete (they confirm that the
results were copied off). The output shows the ledger estimate and what RunPod has billed so far; billing posts
late, so `MONI reconcile` (or `/moni-pod:gpu-status` later) settles it.

### 8. Compare predicted vs measured

```
MONI estimate --workload <id> --count <N>
```

The rows of the GPU you used now show `M` figures. Compare with the step 1 output: s/result, first result, total $.
With `--sessions-per-month M` the storage block uses the measured download speed.

## Modal first-time setup (the user, once; issue 13)

For comparing a RunPod session with the same job on Modal
(https://github.com/reddol18/moni_pod/issues/13; the ready-made benchmark is
[`dogfood/modal_klein4b/`](../dogfood/modal_klein4b/README.md)). Every step is done by the user; the agent only
prepares the commands. Seen on a real account on 2026-12-23:

1. **Sign up** at https://modal.com (Starter plan).
2. **Install the CLI**: `uv tool install modal` (`modal --version`).
3. **The user runs `modal token new`** in their own terminal. It opens the browser and writes the token to
   `~/.modal.toml`. Agents never read, print or write that file; the moni-pod lock hook denies `modal token new|set`,
   shell writes to the file and reading it (ADR-0012).
4. **Add a payment method** (dashboard → billing). Without one, the Starter credit is **$1/month** and the usage limit
   is fixed at $1 - not enough for a benchmark. Adding a card makes a **~$0.50 authorization**. The $30/month credit
   applies only after this.
5. **Lower the workspace usage limit to $30.** After adding a card the default limit is **$42.50** ($30 credit + $12.50
   billed to the card), and the dashboard says it is raised automatically once $10 of charges has been paid. At $30
   nothing is billed to the card. If you keep $1 (no card) instead, set `"modal_monthly_credit_usd": 1` in
   `~/.moni_pod/config.json` so the `h on $X` column of `MONI list --backend modal` matches.
6. **Create the Hugging Face secret in Modal** (dashboard → Secrets; there is a Hugging Face template): name
   `huggingface-secret` (the template's default name), key `HF_TOKEN`, value = a Hugging Face **read** token. Or in
   the user's own terminal: `modal secret create huggingface-secret HF_TOKEN=<token>` (the dashboard keeps the token out of shell history). The agent
   never creates or reads it.

Agent-run `modal run` / `deploy` / `serve` / `shell` always raise Claude Code's permission prompt (moni-pod lock,
ADR-0012); approve only a command you have seen with its GPU, time cap and cost, as in the benchmark README.

## Ready-made `/moni-pod:gpu-start` lines

Prices and stock change: check `/moni-pod:gpu-list` first and swap the GPU if needed. `--volume` holds the model
(`/workspace`); `--disk 40` leaves room for PyTorch and the libraries. Max cost = hours × rate; when it is over the
session budget ($2 by default) the quote refuses unless the user passes `--budget`.

| Workload | Line for the user to type |
|---|---|
| FLUX.1-dev image (`image-flux-dev-1024`, 33.75 GB of 53.9, gated) | `/moni-pod:gpu-start --gpu "NVIDIA A40" --cloud SECURE --hours 2 --disk 40 --volume 45 --model black-forest-labs/FLUX.1-dev --include "model_index.json,scheduler/*,text_encoder/*,text_encoder_2/*,tokenizer/*,tokenizer_2/*,transformer/*,vae/*" --hf-secret hf_token` |
| FLUX.1-dev on a 2nd GPU type (issue 10 B) | same line with `--gpu "NVIDIA RTX A6000"` (or another ≥ 40 GB GPU in stock) |
| Wan2.1 I2V 14B (`video-wan21-i2v-14b-720p`, 82.27 GB, not gated) | `/moni-pod:gpu-start --gpu "NVIDIA A100-SXM4-80GB" --cloud SECURE --hours 3 --disk 40 --volume 100 --budget 8 --model Wan-AI/Wan2.1-I2V-14B-720P` |
| MusicGen large (`music-musicgen-large`, 13.72 GB of 20.47, not gated) | `/moni-pod:gpu-start --gpu "NVIDIA A40" --cloud SECURE --hours 1.5 --disk 40 --volume 30 --model facebook/musicgen-large --include "*.json,pytorch_model-*.bin,spiece.model"` |
| **Issue 9:** Stable Audio 3.0 small SFX (`sfx-stable-audio-3-small`, 3.49 GB, gated) | `/moni-pod:gpu-start --gpu "NVIDIA GeForce RTX 4090" --cloud SECURE --hours 1.5 --disk 40 --volume 30 --model stabilityai/stable-audio-3-small-sfx --include "model.safetensors,model_config.json,t5gemma-b-b-ul2/*,LICENSE.md,LICENSE_GEMMA.md,NOTICE" --hf-secret hf_token` |
| **Issue 9:** Stable Audio 3.0 small music (`music-stable-audio-3-small`, 3.49 GB, gated) | same line with `--model stabilityai/stable-audio-3-small-music` |
| **Issue 9:** Stable Audio 3.0 medium (`music-stable-audio-3-medium`, 10.45 GB, gated, Flash Attention 2 → Ampere or newer) | same line with `--model stabilityai/stable-audio-3-medium` |
| Stable Audio Open 1.0 (`sfx-stable-audio-open`, 5.30 GB of 15.68, gated; not used by #9 any more) | `/moni-pod:gpu-start --gpu "NVIDIA A40" --cloud SECURE --hours 1.5 --disk 40 --volume 20 --model stabilityai/stable-audio-open-1.0 --include "model_index.json,projection_model/*,scheduler/*,text_encoder/*,tokenizer/*,transformer/*,vae/*" --hf-secret hf_token` |

Notes: the Stable Audio 3.0 VRAM figures are the README's peak allocated VRAM on H200 (small 2.40 GB at 120 s,
medium 6.52 GB at 380 s), so any 24 GB GPU is plenty; pick the cheapest Ampere-or-newer GPU in stock. The MusicGen and
Stable Audio Open 1.0 VRAM figures are placeholders. For FLUX issue 10 session A (plain baseline) leave out
`--model/--include/--hf-secret` and download by hand on the pod, timing it.

**Several Stable Audio 3.0 models in one pod (issue 9):** repeat `--model` (issue 12); the pod downloads them one after
another, the one `--include` applies to each, the quote shows each size and the total, and `prefetch-status` records
one download timing per model:
`/moni-pod:gpu-start --gpu "NVIDIA GeForce RTX 4090" --cloud SECURE --hours 1.5 --disk 40 --volume 30 --model stabilityai/stable-audio-3-small-sfx --model stabilityai/stable-audio-3-small-music --model stabilityai/stable-audio-3-medium --include "model.safetensors,model_config.json,t5gemma-b-b-ul2/*,LICENSE.md,LICENSE_GEMMA.md,NOTICE" --hf-secret hf_token`.

Only if you need a model that was not in the start command, download it by hand on the pod and time it:

```
s=$(date +%s); hf download stabilityai/stable-audio-3-medium --local-dir /workspace/models/stabilityai/stable-audio-3-medium \
  --include "model.safetensors" "model_config.json" "t5gemma-b-b-ul2/*" "LICENSE.md" "LICENSE_GEMMA.md" "NOTICE"; echo $(( $(date +%s) - s ))
```

(`HF_TOKEN` from `--hf-secret` lives only in the container's own environment, not in SSH shells. Since 0.2.1 the
prefetch also saves it, once, in `~/.cache/huggingface/token` (mode 600) - the file `hf` and `huggingface_hub` read
when `HF_TOKEN` is not set - so this works from SSH as is. On a pod started with 0.2.0, set it for the current shell
only, without printing it: `export HF_TOKEN="$(tr '\0' '\n' < /proc/1/environ | sed -n 's/^HF_TOKEN=//p')"` - and
do not run `env`/`printenv` in that shell afterwards. `du -s --block-size=1G` or the repo sizes above give the
size). Then record it yourself - `prefetch-status` only records the `--model` downloads:
`MONI timing add --phase download --seconds S --gb 10.45 --model stabilityai/stable-audio-3-medium --pod <pod id> --note "manual, 2nd model in pod"`.
Use `--volume 30` so all three (3.49 + 3.49 + 10.45 GB) fit. Record each model's startup and generate timings under
its own workload id.

## Where each "What to record" row comes from

| Issue | Row | Answered by |
|---|---|---|
| 9, 10 | GPU, $/h, stock level at start | The `/moni-pod:gpu-start` quote (`Pod:`, `Rate:`, `OK to start (stock …)`) and the `STARTED … $/h` line; `MONI status --json` |
| 9 | Model download time and size | `MONI prefetch-status --pod <id>` (`downloaded X GB in Y min, billed ~$Z`); `MONI timing list` (phase download) |
| 10 | Download size and time: plain vs fast transfer + include filter | Session A: your own `timing add --phase download … --note "plain, no filter"`; session B: `prefetch-status` (its timing note lists the include patterns); compare in `MONI timing list` |
| 9, 10 | Setup time (deps, first load) | `startup` lines from the helper → `timing import`; `MONI timing list`; `estimate` startup column (`M`) |
| 9 | Generation time per clip / per track | `generate` lines (cold and warm) → `timing import`; `estimate` s/res and $/res columns (`M`) |
| 10 | Seconds per image (fixed resolution and steps) on 2 GPU types | Same, one pod per GPU type, same note (`1024px 28 steps`); `MONI estimate --workload image-flux-dev-1024 --count N` shows both GPUs with `M` and the "cheapest per hour is (NOT) the cheapest" note |
| 10 | Seconds per video clip (resolution, length) | `generate` timings for `video-wan21-i2v-14b-720p` with the note `720p 5 s 40 steps` |
| 10 | Cold vs warm: download / startup / generation, each with its cost | download: `prefetch-status`; startup and cold/warm generate: `timing list`; cost of each = seconds × the pod's $/h from the quote; `estimate --mode interactive` shows cold-start cost vs keep-warm |
| 9, 10 | Usable results vs generated | Counted with the user after step 6 (not stored by moni-pod); cost per usable result = session cost ÷ usable count |
| 10 | Re-download per session vs network volume $/month | `MONI estimate --workload <id> --sessions-per-month M` (storage block, uses the measured download) |
| 9, 10 | Ledger estimate vs RunPod billing | `/moni-pod:gpu-stop` output (`estimate $… RunPod billed …`); later `MONI reconcile` or `/moni-pod:gpu-status` |
| 9, 10 | TTL, extend, stop/delete flow | What happened when the user typed `/moni-pod:gpu-extend` / `/moni-pod:gpu-stop`; `MONI status` shows the auto-stop time |
| 9, 10 | Disk still billing after stop | `/moni-pod:gpu-stop` output, `/moni-pod:gpu-status`, and the next session-start message (stopped pods with $/day) |

Write the filled tables into the issues by hand (the user posts them); moni-pod keeps only the numbers above.
