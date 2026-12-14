# ADR-0013 — Count result retrieval time in `estimate`

- Status: accepted (0.2.2)
- Trigger: https://github.com/reddol18/moni_pod/issues/18 (dogfood https://github.com/reddol18/moni_pod/issues/9
  and https://github.com/reddol18/moni_pod/issues/10)
- Related: ADR-0011 (cost per result), ADR-0010 (model prefetch, measured download speed)

## Context

`moni-pod estimate` counted download + startup + N x generation. The pod keeps billing while the results are copied
off it, and the dogfood sessions showed this is not small:

- #10: 37 PNGs at 1024 px, 56 MB, took 105 s (A40) and 100.6 s (L40S) over `scp -r`, about 0.56 MB/s. Generating
  the same 37 images took 49-86 s. For a fast model the copy costs as much as the generation.
- #9: a 120 s 44.1 kHz stereo WAV was 21 MB; copying the WAVs took minutes, MP3 copies were about 10x smaller.

## Decision

1. Timings get a fourth phase, `retrieve`: seconds, `mb` (size copied, required for this phase) and `results`
   (how many results were in it). `mb` is a new optional `Timing` field and is added to the strict import
   allow-list; `timing add` gets `--mb`. A retrieve needs no workload id; with one, it also gives that workload's
   MB per result.
2. Each built-in workload has `output_mb_per_result: Figure | None` (tagged assumed, with its source or basis):
   1.5 MB per 1024 px PNG (#10 measured: 56 MB / 37), 21 MB per 120 s WAV (#9 measured), other audio from the
   format (44.1 kHz stereo 16-bit = 0.176 MB per second of audio; MusicGen 32 kHz mono). Hunyuan3D-2 meshes and
   Wan2.1 clips have no published size or bitrate: `None`, never a guess. User workloads may set it in
   `workloads.json`.
3. A default transfer speed `RETRIEVE_MB_PER_SEC = 0.56 MB/s` (assumed; #10 measured once over scp).
   `timings.retrieve_mb_per_sec` gives the median measured MB/s over every retrieve (any GPU, any workload: it is
   bound by the path to the user's machine), preferred over the default, like `download_gb_per_sec`.
   `timings.retrieve_mb_per_result` gives the measured MB per result of one workload, preferred over its figure.
4. `estimate` adds `N x MB/result / MB/s` to the total time, and so to the total cost and `$/res N`, on RunPod
   rows. It is shown on its own line under "Cold start" and in the Recommended line. `$/res w` (warm generation
   only) and "1st res" are unchanged. When retrieval is >= 25% of the recommended (or cheapest) row's total time,
   a note says so, names whether the speed is measured or assumed, and points to the guide (one archive,
   compressed previews). An unknown output size adds nothing and says so in a note.
5. Modal rows do not count retrieval: Modal returns results from the function or a Volume outside the GPU-billed
   container (stated in the Modal note).
6. The #10 figures are kept as `docs/reports/2026-12-10-dogfood-10-retrieve.jsonl` (two retrieve lines) for the
   user to `moni-pod timing import`; the code does not write to `~/.moni_pod` by itself.

## Rationale

- Counting it moves the recommendation toward what the user actually pays. For fast image models the ranking by
  total $ can change once a fixed, GPU-independent time is added at each GPU's rate (cheaper GPUs lose less).
- A size per result plus one speed is the simplest model that fits both measurements and scales with N.
- Measured beats assumed everywhere else in `estimate`; the same rule here keeps the tags honest.

## Alternatives

- **A fixed overhead per session** (e.g. "+2 min"): does not scale with N or with output size (WAV vs PNG).
- **Seconds per result for retrieval, per workload**: mixes output size with the user's connection; one speed
  measured once applies to every workload, a size per result is known from the format.
- **Per-GPU retrieval speed**: the two #10 GPUs gave the same speed; the bottleneck is the network to the user.
- **Also count it in Modal rows**: not billed GPU time there.

## Consequences

- Totals for workloads with a known output size go up (e.g. 37 FLUX.2 [klein] images: +99 s assumed).
- Users who record one `retrieve` timing get their own speed everywhere.
- The guide asks for packing outputs into one archive and copying compressed previews first, and shows how to time
  and record the copy.
- Open: the 0.56 MB/s default is one connection measured once with many small files; a single archive is likely
  faster and will show up as a measured figure once recorded.
