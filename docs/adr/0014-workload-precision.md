# ADR-0014 - Workload precision and bf16-capable GPUs in `estimate`

- Status: accepted (0.2.3)
- Trigger: https://github.com/reddol18/moni_pod/issues/19
- Related: ADR-0011 (cost per result), ADR-0012 (Modal backend)

## Context

`moni-pod estimate --workload image-flux2-klein-4b-1024 --count 37` recommended Tesla V100-SXM2-16GB COMMUNITY
($0.23/h). The workload runs in bf16 and Volta has no bf16: the run would fail, fall back to slow emulation, or need
fp16 with a different memory and quality profile. `estimate` only checked VRAM.

## Decision

1. `Workload` gets `dtype` (`bf16` | `fp16` | `fp32`, default `bf16`) and `dtype_source`. Built-ins are set from
   their sources: FLUX.1-dev, FLUX.2 [klein] 4B and Wan2.1 bf16; Hunyuan3D-2 fp16 (shape pipeline default);
   Stable Audio Open 1.0 fp16 (diffusers example); MusicGen large fp32 (F32 weights, no `torch_dtype` in the model
   card). Stable Audio 3.0 states no precision: bf16 is kept as the default until measured. `workloads.json`
   entries may set `dtype` (and `dtype_source`); without one they are bf16.
2. `assumptions.bf16_support(gpu)` maps a GPU id (RunPod) or name (Modal) to `yes` / `no` / `unknown` by
   architecture, with a source per rule: Ampere, Ada, Hopper, Blackwell yes and Volta, Turing, Pascal no (CUDA
   Programming Guide, "Feature Support per Compute Capability", row "Bfloat16-precision floating-point operations":
   No for 7.x, Yes for 8.x); AMD CDNA2/3/4 (MI200/MI300/MI350) yes (ROCm precision-support page). Newer
   architectures are matched first so "RTX 2000 Ada Generation" is not read as Turing (RTX 20x0).
3. For a bf16 workload, a `no` GPU gets the reason `no bf16 (<arch>)`: it is excluded from the recommendation, the
   cheapest-option notes and the over-budget fallback, like a VRAM shortfall, and sorted with the rows that do not
   fit. An `unknown` GPU is kept, with the remark `bf16 support unknown`. RunPod and Modal rows alike; `--json`
   rows carry `bf16_support` and the workload carries `dtype`.
4. `quote` does not know workloads, so it is left alone.

## Rationale

A recommendation that cannot run is worse than none. Excluding by a name match only when the architecture is known
avoids hiding a GPU we simply have not mapped.

## Alternatives

- A per-GPU capability flag in the TFLOPS table: that table only covers GPUs with a speed figure; precision support
  is needed for every listed GPU.
- Treat fp16 as a fallback for bf16 workloads: different memory and quality profile, so it is a different workload
  (set `dtype: fp16` in `workloads.json` to opt in).

## Consequences

- Klein 37 images no longer recommends a V100; Volta/Turing/Pascal rows show why.
- A new GPU name that no rule matches shows "bf16 support unknown" until a rule is added.
