"""Every number `estimate` and the prefetch quote use that is not read live from RunPod (issue 7, ADR-0011).

Each figure carries a tag: `measured` (from ~/.moni_pod/timings.json, our own runs) or `assumed` (published figure,
scaled figure or placeholder), and a source. Assumed values are replaced by measurements as they come in
(timings.py). Users can add or override workloads in ~/.moni_pod/workloads.json (see `load_workloads`).

Figures checked on 2026-12-09. A figure with no published source says so ("placeholder - to be measured").
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from . import timings as timings_mod

PLACEHOLDER = "placeholder - to be measured (issue 10)"
PLACEHOLDER_ISSUE9 = "placeholder - to be measured (issue 9)"


@dataclass(frozen=True)
class Figure:
    value: float
    tag: str  # "measured" | "assumed"
    source: str

    def label(self) -> str:
        return "M" if self.tag == "measured" else "A"


def assumed(value: float, source: str) -> Figure:
    return Figure(value, "assumed", source)


def measured(value: float, source: str) -> Figure:
    return Figure(value, "measured", source)


# ---- storage ---------------------------------------------------------------------------
PRICING_URL = "https://docs.runpod.io/pods/pricing"
NETWORK_VOLUME_USD_PER_GB_MONTH = assumed(0.07, f"RunPod network volume, under 1 TB ({PRICING_URL}, 2026-12-09)")
NETWORK_VOLUME_USD_PER_GB_MONTH_1TB = assumed(0.05, f"RunPod network volume, over 1 TB ({PRICING_URL}, 2026-12-09)")


def network_volume_rate(gb: float) -> Figure:
    """$/GB-month for a network volume of this size (billed whether a pod runs or not)."""
    return NETWORK_VOLUME_USD_PER_GB_MONTH_1TB if gb >= 1000 else NETWORK_VOLUME_USD_PER_GB_MONTH


# ---- download --------------------------------------------------------------------------
# No published Hugging Face -> RunPod throughput exists; 0.1 GB/s (~800 Mbit/s) is only a starting point.
DOWNLOAD_GB_PER_SEC = assumed(0.1, PLACEHOLDER)
# How the pod downloads (prefetch.py): huggingface_hub >= 0.32 installs hf_xet by itself; HF_XET_HIGH_PERFORMANCE=1
# is the fast mode. HF_HUB_ENABLE_HF_TRANSFER is deprecated and has no effect.
HF_FAST_DOWNLOAD_SOURCE = ("https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables, "
                           "https://huggingface.co/docs/huggingface_hub/guides/download")


def download_speed(items: list[timings_mod.Timing]) -> Figure:
    m = timings_mod.download_gb_per_sec(items)
    if m:
        return measured(m[0], f"median of {m[1]} download(s) in timings.json")
    return DOWNLOAD_GB_PER_SEC


# ---- retrieval (copying results off the pod, ADR-0013) ---------------------------------
# Dogfood #10, measured once per GPU: 37 PNGs (1024 px), 56 MB, copied with scp from the pod to a Windows PC in
# 105 s (A40) and 100.6 s (L40S) - about 0.56 MB/s. Many small files over scp; one archive is likely faster.
DOGFOOD10 = "https://github.com/reddol18/moni_pod/issues/10"
DOGFOOD9 = "https://github.com/reddol18/moni_pod/issues/9"
RETRIEVE_MB_PER_SEC = assumed(0.56, f"dogfood #10 measured once: 56 MB (37 PNGs) in ~100 s over scp ({DOGFOOD10})")


def retrieve_speed(items: list[timings_mod.Timing]) -> Figure:
    m = timings_mod.retrieve_mb_per_sec(items)
    if m:
        return measured(m[0], f"median of {m[1]} retrieve(s) in timings.json")
    return RETRIEVE_MB_PER_SEC


# ---- GPU speed -------------------------------------------------------------------------
# Dense BF16 tensor TFLOPS (no sparsity), keyed by RunPod GPU type id. Used only to scale a published or measured
# seconds-per-result from one GPU to another: crude (ignores memory bandwidth, kernels, offload). A GPU missing
# here gets "no data", never a guess.
_ADA = "https://images.nvidia.com/aem-dam/Solutions/geforce/ada/nvidia-ada-gpu-architecture.pdf"
_ADA_PRO = ("https://images.nvidia.com/aem-dam/en-zz/Solutions/technologies/"
            "NVIDIA-ADA-GPU-PROVIZ-Architecture-Whitepaper_1.1.pdf")
# Issue 15 (dogfood #9: RTX 3090 showed "no data"). Added 2026-12-09 from the documents below, read as text; the
# figure is the dense (first) number of "Peak BF16 Tensor TFLOPS with FP32 Accumulate" unless the source says
# otherwise. GPUs in `moni-pod list` still without a figure: RTX 4080 SUPER, RTX A2000, RTX 2000/4000/5000 Ada,
# RTX PRO 4000/4500/5000/6000 Blackwell (incl. MIG), A100 SXM4 40GB, AMD MI300X/MI350X - no FP16/BF16 dense figure
# in an NVIDIA document read for this table.
_GA102 = ("https://images.nvidia.com/aem-dam/en-zz/Solutions/geforce/ampere/pdf/"
          "NVIDIA-ampere-GA102-GPU-Architecture-Whitepaper-V1.pdf")
_RTX_BW = "https://images.nvidia.com/aem-dam/Solutions/geforce/blackwell/nvidia-rtx-blackwell-gpu-architecture.pdf"
_BF16 = "BF16 tensor, FP32 accumulate, dense"
_HGX = "https://www.nvidia.com/en-us/data-center/hgx/"
GPU_TFLOPS: dict[str, Figure] = {
    "NVIDIA GeForce RTX 3070": assumed(40.6, f"{_BF16}, GA102 whitepaper Table 10 ({_GA102})"),
    "NVIDIA GeForce RTX 3080": assumed(59.5, f"{_BF16}, GA102 whitepaper Table 2, 10 GB ({_GA102})"),
    "NVIDIA GeForce RTX 3080 Ti": assumed(68.2, f"{_BF16}, Ada whitepaper Table 3 ({_ADA})"),
    "NVIDIA GeForce RTX 3090": assumed(71.0, f"{_BF16}, GA102 whitepaper Table 9 ({_GA102})"),
    "NVIDIA GeForce RTX 3090 Ti": assumed(80.0, f"{_BF16}, Ada whitepaper Table 2 ({_ADA})"),
    "NVIDIA GeForce RTX 4070 Ti": assumed(80.2, f"{_BF16}, RTX Blackwell whitepaper Table 5 ({_RTX_BW})"),
    "NVIDIA GeForce RTX 4080": assumed(97.5, f"{_BF16}, RTX 4080 16 GB, Ada whitepaper Table 3 ({_ADA})"),
    "NVIDIA GeForce RTX 5080": assumed(112.6, f"{_BF16}, RTX Blackwell whitepaper Table 4 ({_RTX_BW})"),
    "NVIDIA RTX A4000": assumed(76.7, "half the sparse 'Tensor performance 153.4 TFLOPS' (https://www.nvidia.com/"
                                      "content/dam/en-zz/Solutions/gtcs21/rtx-a4000/nvidia-rtx-a4000-datasheet.pdf)"),
    "NVIDIA RTX A4500": assumed(94.6, "half the sparse 'Tensor performance 189.2 TFLOPS' (https://www.nvidia.com/"
                                      "content/dam/en-zz/Solutions/design-visualization/rtx/"
                                      "nvidia-rtx-a4500-datasheet.pdf)"),
    "Tesla V100-SXM2-16GB": assumed(125.0, "'Tensor Performance 125 TFLOPS' for V100 SXM2 - FP16 mixed precision, "
                                           "Volta has no BF16 and no sparsity (https://images.nvidia.com/content/"
                                           "technologies/volta/pdf/volta-v100-datasheet-update-us-1165301-r5.pdf)"),
    "NVIDIA H100 NVL": assumed(835.5, "half the 1,671 BF16 Tensor Core 'with sparsity' "
                                      "(https://www.nvidia.com/en-us/data-center/h100/)"),
    "NVIDIA H200 NVL": assumed(835.5, "half the 1,671 BF16 Tensor Core 'with sparsity', preliminary "
                                      "(https://www.nvidia.com/en-us/data-center/h200/)"),
    "NVIDIA B200": assumed(2250.0, f"HGX B200 FP16/BF16 36 PFLOPS sparse for 8 GPUs, 'Dense is 1/2 sparse', / 8 "
                                   f"({_HGX})"),
    "NVIDIA B300 SXM6 AC": assumed(2250.0, f"HGX B300 FP16/BF16 36 PFLOPS sparse for 8 GPUs, 'Dense is 1/2 "
                                           f"sparse', / 8 ({_HGX})"),
    "NVIDIA GeForce RTX 4090": assumed(165.2, f"Ada whitepaper, FP32 accumulate ({_ADA})"),
    "NVIDIA GeForce RTX 5090": assumed(209.5, "RTX Blackwell whitepaper (https://images.nvidia.com/aem-dam/Solutions/"
                                              "geforce/blackwell/nvidia-rtx-blackwell-gpu-architecture.pdf)"),
    "NVIDIA RTX A6000": assumed(154.8, f"Ada pro whitepaper, A6000 column ({_ADA_PRO})"),
    "NVIDIA RTX 6000 Ada Generation": assumed(364.2, f"Ada pro whitepaper ({_ADA_PRO})"),
    "NVIDIA RTX A5000": assumed(111.1, "half the sparse 222.2 (https://www.nvidia.com/content/dam/en-zz/Solutions/"
                                       "products/workstations/nvidia-rtx-a5000-datasheet.pdf)"),
    "NVIDIA L4": assumed(121.0, f"FP16 tensor, no separate BF16 row ({_ADA})"),
    "NVIDIA A40": assumed(149.7, f"FP16 tensor, no separate BF16 row ({_ADA})"),
    "NVIDIA L40": assumed(181.0, f"FP16 tensor, no separate BF16 row ({_ADA})"),
    "NVIDIA L40S": assumed(362.05, "https://www.nvidia.com/en-us/data-center/l40s/"),
    "NVIDIA A100 80GB PCIe": assumed(312.0, "https://www.nvidia.com/en-us/data-center/a100/"),
    "NVIDIA A100-SXM4-80GB": assumed(312.0, "https://www.nvidia.com/en-us/data-center/a100/"),
    "NVIDIA H100 PCIe": assumed(756.0, "https://www.nvidia.com/en-us/data-center/h100/"),
    "NVIDIA H100 80GB HBM3": assumed(989.5, "H100 SXM (https://www.nvidia.com/en-us/data-center/h100/)"),
    "NVIDIA H200": assumed(989.5, "https://www.nvidia.com/en-us/data-center/h200/"),
}


# ---- precision: bf16 support by architecture (issue 19) ---------------------------------
# A bf16 workload on a GPU without bf16 fails, falls back to slow emulation or needs fp16 (other memory and quality
# profile), so `estimate` excludes those GPUs. Matched on the RunPod GPU id (or Modal GPU name) by architecture.
# A GPU no rule matches is "unknown": shown with a remark, never excluded. Sources read 2026-12-14:
_CUDA_CC = ("CUDA Programming Guide, Compute Capabilities, Table 'Feature Support per Compute Capability', row "
            "'Bfloat16-precision floating-point operations': No for 7.x, Yes for 8.x "
            "(https://docs.nvidia.com/cuda/cuda-programming-guide/05-appendices/compute-capabilities.html)")
_V100_DS = ("V100 datasheet lists FP16 'Tensor Performance' only (https://images.nvidia.com/content/technologies/volta/"
            "pdf/volta-v100-datasheet-update-us-1165301-r5.pdf)")
_ROCM_PREC = ("ROCm precision support, matrix cores: bfloat16 supported on CDNA2 (MI210/MI250/MI250X), CDNA3 "
              "(MI300A/MI300X/MI325X), CDNA4 (MI350X/MI355X) "
              "(https://rocm.docs.amd.com/en/latest/reference/precision-support.html)")


@dataclass(frozen=True)
class Bf16Support:
    status: str  # "yes" | "no" | "unknown"
    arch: str | None  # architecture name, None when unknown
    source: str


# (regex on the lower-cased GPU id, status, architecture, source). First match wins: the newer architectures come
# first so that e.g. "RTX 2000 Ada Generation" is Ada, not Turing (RTX 20x0).
_BF16_RULES: list[tuple[str, str, str, str]] = [
    (r"blackwell|rtx pro \d{4}|rtx 50\d0|\bb200\b|\bb300\b|gb200|gb300", "yes", "Blackwell", f"compute capability 10.x/12.x; {_CUDA_CC}"),
    (r"\bh100\b|\bh200\b|gh200", "yes", "Hopper", f"compute capability 9.0; {_CUDA_CC}"),
    (r"ada generation|rtx \d{4} ada|rtx 40\d0|\bl4\b|\bl40s?\b", "yes", "Ada", f"compute capability 8.9; {_CUDA_CC}"),
    (r"rtx 30\d0|rtx a\d{4}|\ba10g?\b|\ba16\b|\ba30\b|\ba40\b|\ba100\b", "yes", "Ampere",
     f"compute capability 8.0/8.6; {_CUDA_CC}"),
    (r"\bmi2\d\d", "yes", "CDNA2", _ROCM_PREC),
    (r"\bmi3[0-2]\d", "yes", "CDNA3", _ROCM_PREC),
    (r"\bmi35\d", "yes", "CDNA4", _ROCM_PREC),
    (r"\bv100|titan v\b", "no", "Volta", f"compute capability 7.0; {_CUDA_CC}; {_V100_DS}"),
    (r"\bt4\b|rtx 20\d0|quadro rtx|titan rtx|gtx 16\d0", "no", "Turing", f"compute capability 7.5; {_CUDA_CC}"),
    (r"tesla p\d|\bp100\b|\bp40\b|\bp4\b|gtx 10\d0|titan x", "no", "Pascal",
     f"compute capability 6.x, older than 7.x; {_CUDA_CC}"),
]


def bf16_support(gpu: str) -> Bf16Support:
    """bf16 support of a GPU by its architecture; "unknown" if no rule matches (never a guess)."""
    name = gpu.lower()
    for pattern, status, arch, source in _BF16_RULES:
        if re.search(pattern, name):
            return Bf16Support(status, arch, source)
    return Bf16Support("unknown", None, "no architecture rule matches this GPU name")


# ---- Modal (ADR-0012 stage 0: static, no account, nothing read from Modal) -------------------
MODAL_PRICING_URL = "https://modal.com/pricing"
MODAL_GPU_URL = "https://modal.com/docs/guide/gpu"
MODAL_COLD_START_URL = "https://modal.com/docs/guide/cold-start"
MODAL_CHECKED = "2026-12-23"
_MP = f"{MODAL_PRICING_URL}, checked {MODAL_CHECKED}"


@dataclass(frozen=True)
class ModalGpu:
    name: str  # as on modal.com/pricing
    gpu_arg: str  # the `gpu=` string (modal.com/docs/guide/gpu)
    usd_per_sec: Figure
    vram_gb: Figure | None  # None = not stated in a source we have
    speed_ref: str | None  # GPU_TFLOPS key whose speed figure stands in for this GPU; None = no data

    @property
    def usd_per_hr(self) -> float:
        return self.usd_per_sec.value * 3600


MODAL_GPUS: list[ModalGpu] = [
    ModalGpu("A10", "A10", assumed(0.000275, _MP),
             assumed(24, f"'up to 4 GPUs (up to 96 GB GPU RAM)' / 4 ({MODAL_GPU_URL})"), None),
    ModalGpu("L4", "L4", assumed(0.000206, _MP),
             assumed(24, "https://www.nvidia.com/en-us/data-center/l4/"), "NVIDIA L4"),
    ModalGpu("L40S", "L40S", assumed(0.000553, _MP),
             assumed(48, f"'48 GB of GPU RAM' ({MODAL_GPU_URL})"), "NVIDIA L40S"),
    ModalGpu("A100 40GB", "A100-40GB", assumed(0.000608, _MP),
             assumed(40, f"'40 GB of RAM' ({MODAL_GPU_URL})"), "NVIDIA A100-SXM4-80GB"),
    ModalGpu("A100 80GB", "A100-80GB", assumed(0.000747, _MP),
             assumed(80, f"'80 GB of RAM' ({MODAL_GPU_URL})"), "NVIDIA A100-SXM4-80GB"),
    ModalGpu("H100", "H100", assumed(0.001192, _MP),
             assumed(80, f"H100 SXM 80 GB (https://www.nvidia.com/en-us/data-center/h100/; SXM per {MODAL_GPU_URL})"),
             "NVIDIA H100 80GB HBM3"),
    ModalGpu("H200", "H200", assumed(0.001386, _MP),
             assumed(141, f"'a capacity of 141 GB' ({MODAL_GPU_URL})"), "NVIDIA H200"),
    ModalGpu("B200", "B200", assumed(0.002081, _MP), None, None),  # no VRAM or TFLOPS source in this table
    # Added 2026-12-23 (B300 needs CUDA 13.1+ per MODAL_GPU_URL). T4 is Turing: no bf16, excluded for bf16 workloads.
    ModalGpu("B300", "B300", assumed(0.002497, _MP),
             assumed(288, f"'up to 8 GPUs (up to 2,304 GB GPU RAM)' / 8 ({MODAL_GPU_URL})"), "NVIDIA B300 SXM6 AC"),
    ModalGpu("RTX PRO 6000", "RTX-PRO-6000", assumed(0.000942, _MP),
             assumed(96, "RTX PRO 6000 Blackwell Server Edition 96 GB "
                         "(https://www.nvidia.com/en-us/data-center/rtx-pro-6000-blackwell-server-edition/)"),
             None),  # no dense BF16 figure in GPU_TFLOPS
    ModalGpu("T4", "T4", assumed(0.000150, _MP),
             assumed(16, "https://www.nvidia.com/en-us/data-center/tesla-t4/"), None),
]
# Modal Volumes: $0.09/GiB-month, the first 1 TiB/month free (MODAL_PRICING_URL, checked 2026-12-23) - a model cache
# on a Volume costs nothing at moni-pod's sizes, unlike a RunPod network volume.
MODAL_VOLUME_FREE_GIB = 1024
MODAL_VOLUME_USD_PER_GIB_MONTH = assumed(0.09, f"Volumes, above {MODAL_VOLUME_FREE_GIB} GiB/month free ({_MP})")
MODAL_STARTER_CREDIT_USD = assumed(30, f"Starter plan '$30 / month free credits' ({_MP})")
MODAL_SCALEDOWN_SEC = assumed(60, f"scaledown_window default 60 s ({MODAL_COLD_START_URL})")
# Issue 13, seen on a real Modal account (2026-12-23), not on modal.com/pricing: the $30 credit needs a payment
# method on file (without one: $1/month and a usage limit fixed at $1; adding a card makes a ~$0.50 authorization).
# With a card the default workspace usage limit is $42.50 ($30 credit + $12.50 billed to the card), and the dashboard
# says it is raised automatically once $10 of charges has been paid. Recommended: lower the limit to $30.
MODAL_NO_CARD_CREDIT_USD = 1.0
MODAL_DEFAULT_USAGE_LIMIT_USD = 42.5
MODAL_ACCOUNT_CHECKED = "2026-12-23"
MODAL_CREDIT_NOTE = (f"Modal's $30/month Starter credit applies only with a payment method on file; without one it is "
                     f"${MODAL_NO_CARD_CREDIT_USD:g}/month and the usage limit is fixed at ${MODAL_NO_CARD_CREDIT_USD:g} "
                     f"(adding a card makes a ~$0.50 authorization). With a card the default workspace usage limit is "
                     f"${MODAL_DEFAULT_USAGE_LIMIT_USD:.2f} - above the credit, so up to $12.50 is billed to the card - "
                     f"and Modal raises it automatically after $10 of charges is paid: lower it to $30 in the Modal "
                     f"dashboard (usage limit) so nothing is billed to the card (seen on a real account "
                     f"{MODAL_ACCOUNT_CHECKED}).")


# ---- workloads -------------------------------------------------------------------------
@dataclass(frozen=True)
class Workload:
    id: str
    title: str
    unit: str  # what one result is
    min_vram_gb: Figure
    model: str | None  # Hugging Face repo id
    model_gb: Figure | None  # download size (what is actually needed); None = no download
    startup_sec: Figure | None  # deps + model load on a fresh pod, after the download; None = unknown
    sec_per_result: dict[str, Figure] = field(default_factory=dict)  # GPU id -> seconds (published/measured)
    model_include: tuple[str, ...] | None = None  # allow patterns for --include
    notes: str = ""
    output_mb_per_result: Figure | None = None  # size of one result to copy off the pod (MB); None = unknown
    dtype: str = "bf16"  # precision the workload runs in: bf16 | fp16 | fp32 (issue 19); bf16 needs a bf16 GPU
    dtype_source: str = ""  # where the precision comes from

    @property
    def needs_bf16(self) -> bool:
        return self.dtype.lower() in ("bf16", "bfloat16")


_HF_LISTING = "Hugging Face file listing (https://huggingface.co/api/models/{}?blobs=true, 2026-12-09)"
_HF_LISTING_1210 = "Hugging Face file listing (https://huggingface.co/api/models/{}?blobs=true, 2026-12-10)"
_FLUX2_KLEIN = "https://huggingface.co/black-forest-labs/FLUX.2-klein-4B (model card)"
_FLUX_DOCS ="https://huggingface.co/docs/diffusers/main/en/api/pipelines/flux"
_WAN = "https://github.com/Wan-Video/Wan2.1 (README, assets/comp_effic.png, single GPU, --offload_model True)"
_SA3 = "https://github.com/Stability-AI/stable-audio-3 README, Performance table"
_SA3_INCLUDE = ("model.safetensors", "model_config.json", "t5gemma-b-b-ul2/*", "LICENSE.md", "LICENSE_GEMMA.md",
                "NOTICE")
# Output size per result (ADR-0013). Measured once in dogfood #10 (images) and #9 (audio), or computed from the
# format (uncompressed 16-bit PCM WAV = sample rate x channels x 2 bytes x seconds). None = no source or basis.
_PNG_1024 = assumed(1.5, f"dogfood #10 measured: 56 MB / 37 PNGs at 1024 px = 1.51 MB per PNG ({DOGFOOD10})")
_WAV_441_STEREO_MB_PER_SEC = 44100 * 2 * 2 / 1e6  # 0.1764 MB per second of audio; #9 measured 21 MB per 120 s WAV


def _wav_441_stereo(sec: float) -> Figure:
    return assumed(round(sec * _WAV_441_STEREO_MB_PER_SEC, 2),
                   f"{sec:g} s WAV, 44.1 kHz stereo 16-bit = 0.176 MB/s of audio; dogfood #9 measured 21 MB per "
                   f"120 s WAV ({DOGFOOD9})")

BUILTIN: dict[str, Workload] = {w.id: w for w in [
    Workload(
        id="image-flux-dev-1024", title="Image: FLUX.1-dev, 1024px, bf16", unit="image",
        min_vram_gb=assumed(40, f"bf16 without CPU offload; diffusers says ~50 GB RAM/VRAM to load every component, "
                                f"<16 GB only with FP8 + offload ({_FLUX_DOCS})"),
        model="black-forest-labs/FLUX.1-dev",
        model_gb=assumed(33.75, "diffusers layout only, " + _HF_LISTING.format("black-forest-labs/FLUX.1-dev")),
        model_include=("model_index.json", "scheduler/*", "text_encoder/*", "text_encoder_2/*", "tokenizer/*",
                       "tokenizer_2/*", "transformer/*", "vae/*"),
        startup_sec=None,
        sec_per_result={"NVIDIA H100 80GB HBM3": assumed(
            7.3, "bf16 baseline on H100, resolution/steps not stated "
                 "(https://pytorch.org/blog/presenting-flux-fast-making-flux-go-brrr-on-h100s/)")},
        notes="gated: needs --hf-secret. Skips the duplicate single-file flux1-dev.safetensors (23.8 GB).",
        output_mb_per_result=_PNG_1024,
        dtype="bf16", dtype_source=f"bf16 baseline (PyTorch flux-fast blog above); diffusers FLUX docs ({_FLUX_DOCS})",
    ),
    # Dogfood #10. Model card and BFL's announcement state ~13 GB VRAM but no seconds per image on a named GPU
    # ("sub-second", "under 0.5s on modern hardware"; the chart is GB200 bf16 for unnamed klein variants).
    Workload(
        id="image-flux2-klein-4b-1024", title="Image: FLUX.2 [klein] 4B, 1024px, 4 steps, bf16", unit="image",
        min_vram_gb=assumed(13, f"'fits in ~13GB VRAM and is accessible on NVIDIA RTX 3090/4070 and above' "
                                f"({_FLUX2_KLEIN}, checked 2026-12-10; same figure in "
                                f"https://bfl.ai/blog/flux2-klein-towards-interactive-visual-intelligence). "
                                f"The flux2 GitHub README says ~8GB; the higher figure is kept"),
        model="black-forest-labs/FLUX.2-klein-4B",
        model_gb=assumed(15.98, "diffusers layout of 23.74 GB, "
                                + _HF_LISTING_1210.format("black-forest-labs/FLUX.2-klein-4B")),
        model_include=("model_index.json", "scheduler/*", "text_encoder/*", "tokenizer/*", "transformer/*", "vae/*"),
        startup_sec=None,
        sec_per_result={},  # no published seconds per image on a named GPU: "no data" until measured
        notes="not gated, apache-2.0. diffusers Flux2KleinPipeline (needs diffusers from git main per the model "
              "card), num_inference_steps=4, guidance_scale=1.0. Skips the duplicate single-file "
              "flux-2-klein-4b.safetensors (7.75 GB). No published seconds per image on a named GPU (only "
              "'sub-second' claims) - record one with `moni-pod timing add|import`. Dogfood #10 also loads the LoRA "
              "limbicnation/pixel-art-lora (apache-2.0, 0.33 GB); it is not part of this workload.",
        output_mb_per_result=_PNG_1024,
        dtype="bf16", dtype_source="bf16: the BFL announcement's speed chart is bf16 (https://bfl.ai/blog/"
                                    "flux2-klein-towards-interactive-visual-intelligence)",
    ),
    Workload(
        id="3d-hunyuan3d2", title="3D: Hunyuan3D-2, shape + texture", unit="mesh",
        min_vram_gb=assumed(16, "shape + texture (https://github.com/Tencent-Hunyuan/Hunyuan3D-2)"),
        model="tencent/Hunyuan3D-2",
        model_gb=assumed(18.43, "dit-v2-0 fp16 + paint-v2-0 + delight-v2-0 (include patterns not yet verified), "
                                + _HF_LISTING.format("tencent/Hunyuan3D-2")),
        model_include=("hunyuan3d-dit-v2-0/config.yaml", "hunyuan3d-dit-v2-0/model.fp16.safetensors",
                       "hunyuan3d-paint-v2-0/*", "hunyuan3d-delight-v2-0/*"),
        startup_sec=None,
        sec_per_result={},  # no published time: "no data" until measured (issue 10)
        notes="no published seconds per mesh - record one with `moni-pod timing add`.",
        output_mb_per_result=None,  # no published mesh size (GLB with texture): retrieval not counted until measured
        dtype="fp16", dtype_source="shape pipeline defaults to dtype=torch.float16, variant='fp16' (https://github.com/"
                                   "Tencent-Hunyuan/Hunyuan3D-2/blob/main/hy3dgen/shapegen/pipelines.py, checked "
                                   "2026-12-14); texture pipeline dtype not checked",
    ),
    Workload(
        id="video-wan21-i2v-14b-720p", title="Video: Wan2.1 I2V 14B, 720p, 5 s clip", unit="clip",
        min_vram_gb=assumed(80, f"peak 76.7 GB on one GPU with offload ({_WAN})"),
        model="Wan-AI/Wan2.1-I2V-14B-720P",
        model_gb=assumed(82.27, "whole repo, " + _HF_LISTING.format("Wan-AI/Wan2.1-I2V-14B-720P")),
        startup_sec=None,
        sec_per_result={
            "NVIDIA A100-SXM4-80GB": assumed(2715.5, _WAN),
            "NVIDIA H100 80GB HBM3": assumed(1491.6, _WAN),
        },
        notes="published times are for 40 steps with model offload on one GPU.",
        output_mb_per_result=None,  # the Wan2.1 README states no output bitrate: retrieval not counted until measured
        dtype="bf16", dtype_source="param_dtype = t5_dtype = torch.bfloat16 (https://github.com/Wan-Video/Wan2.1/blob/"
                                   "main/wan/configs/shared_config.py, checked 2026-12-14)",
    ),
    # Issue 9 (audio). No published seconds per track/clip and no VRAM figure for these exact models: the VRAM
    # values are placeholders (tagged assumed, source says so) until the dogfood session measures them.
    Workload(
        id="music-musicgen-large", title="Music: MusicGen large (3.3B), ~30 s track, transformers", unit="track",
        min_vram_gb=assumed(16, "audiocraft docs: 'We recommend 16GB of memory' (all MusicGen sizes, not stated for "
                                "large; https://github.com/facebookresearch/audiocraft/blob/main/docs/MUSICGEN.md) - "
                                + PLACEHOLDER_ISSUE9),
        model="facebook/musicgen-large",
        model_gb=assumed(13.72, "transformers layout (pytorch_model-*.bin, json, spiece.model) of 20.47 GB; skips the "
                                "audiocraft state_dict.bin + compression_state_dict.bin, "
                                + _HF_LISTING.format("facebook/musicgen-large")),
        model_include=("*.json", "pytorch_model-*.bin", "spiece.model"),
        startup_sec=None,
        sec_per_result={},  # no published time: "no data" until measured (issue 9)
        notes="not gated. No published seconds per track - record one with `moni-pod timing add|import`.",
        output_mb_per_result=assumed(1.92, "30 s WAV, 32 kHz mono 16-bit (MusicGen's EnCodec is 32 kHz mono, "
                                           "https://huggingface.co/facebook/musicgen-large) = 0.064 MB/s of audio; "
                                           "a float32 WAV is twice that"),
        dtype="fp32", dtype_source="weights are F32 and the model card's transformers snippets set no torch_dtype "
                                   "(https://huggingface.co/facebook/musicgen-large, checked 2026-12-14)",
    ),
    Workload(
        id="sfx-stable-audio-open", title="Sound effect: Stable Audio Open 1.0, <=10 s clip, diffusers",
        unit="clip",
        min_vram_gb=assumed(16, "no published VRAM figure; 3x the 5.3 GB fp32 weights, rounded - "
                                + PLACEHOLDER_ISSUE9),
        model="stabilityai/stable-audio-open-1.0",
        model_gb=assumed(5.30, "diffusers layout (model_index.json, transformer, vae, text_encoder, tokenizer, "
                               "projection_model, scheduler) of 15.68 GB; skips model.ckpt, model.safetensors, "
                               "vae_model.ckpt and the attribution CSVs, "
                               + _HF_LISTING.format("stabilityai/stable-audio-open-1.0")),
        model_include=("model_index.json", "projection_model/*", "scheduler/*", "text_encoder/*", "tokenizer/*",
                       "transformer/*", "vae/*"),
        startup_sec=None,
        sec_per_result={},  # no published time: "no data" until measured (issue 9)
        notes="gated (accept the licence on Hugging Face): needs --hf-secret. For stable-audio-tools instead of "
              "diffusers, include model.safetensors,model_config.json (4.85 GB).",
        output_mb_per_result=_wav_441_stereo(10),
        dtype="fp16", dtype_source="diffusers example uses torch_dtype=torch.float16 (https://huggingface.co/"
                                   "stabilityai/stable-audio-open-1.0, checked 2026-12-14)",
    ),
    # Issue 9: Stable Audio 3.0 (what the issue 9 dogfood uses). Peak VRAM and seconds per clip are the official
    # README's H200 figures; the README does not say how the times were measured (steps, warm/cold, what is timed).
    *[Workload(
        id=wid, title=title, unit=unit,
        min_vram_gb=assumed(vram, f"peak allocated VRAM {vram:g} GB for {size} at {dur} s, H200, unchunked decode "
                                  f"({_SA3}, checked 2026-12-09)"),
        model=repo,
        model_gb=assumed(gb, "model + T5Gemma encoder + licence files, " + _HF_LISTING.format(repo)),
        model_include=_SA3_INCLUDE,
        startup_sec=None,
        sec_per_result={"NVIDIA H200": assumed(sec, f"{sec:g} s for {size} at {dur} s of audio on H200 (no TensorRT; "
                                                    f"steps and timing method not stated) ({_SA3}, checked 2026-12-09)")},
        notes=f"gated (auto-approved after accepting the licence on Hugging Face): needs --hf-secret. Runs with the "
              f"official stable-audio-3 library ({_SA3}), not diffusers. 44.1 kHz stereo. {extra}".rstrip(),
        output_mb_per_result=out,
        dtype="bf16", dtype_source=f"not stated in the README ({_SA3}, checked 2026-12-14): bf16 kept as the default "
                                   "for current models (issue 19) until measured",
    ) for wid, title, unit, repo, gb, size, dur, vram, sec, extra, out in [
        ("sfx-stable-audio-3-small", "Sound effect: Stable Audio 3.0 small SFX, ~7 s clip", "clip",
         "stabilityai/stable-audio-3-small-sfx", 3.49, "small", 30, 1.89, 0.46,
         "Published figures are for 30 s (the nearest row above a 7 s default).", _wav_441_stereo(7)),
        ("music-stable-audio-3-small", "Music: Stable Audio 3.0 small music, ~120 s track", "track",
         "stabilityai/stable-audio-3-small-music", 3.49, "small", 120, 2.40, 0.45, "",
         assumed(21, f"dogfood #9 measured: 21 MB per 120 s WAV, 44.1 kHz stereo 16-bit; MP3 copies were about "
                     f"10x smaller ({DOGFOOD9})")),
        ("music-stable-audio-3-medium", "Music: Stable Audio 3.0 medium, ~180 s track", "track",
         "stabilityai/stable-audio-3-medium", 10.45, "medium", 380, 6.52, 1.31,
         "Needs Flash Attention 2 (README: without it the output can be static), so an Ampere or newer GPU "
         "(https://github.com/Dao-AILab/flash-attention). Published figures are for 380 s (the nearest row above a "
         "180 s default).", _wav_441_stereo(180)),
    ]],
]}


def _fig(v, default_source: str) -> Figure | None:
    if v is None:
        return None
    if isinstance(v, dict):
        return Figure(float(v["value"]), v.get("tag", "assumed"), v.get("source") or default_source)
    return assumed(float(v), default_source)


def workload_from_dict(d: dict, source: str) -> Workload:
    """A workload from ~/.moni_pod/workloads.json. Numbers may be plain (tagged assumed, source = the file) or
    {"value", "tag", "source"}."""
    return Workload(
        id=d["id"], title=d.get("title") or d["id"], unit=d.get("unit") or "result",
        min_vram_gb=_fig(d.get("min_vram_gb", 0), source),
        model=d.get("model"), model_gb=_fig(d.get("model_gb"), source),
        startup_sec=_fig(d.get("startup_sec"), source),
        sec_per_result={g: _fig(v, source) for g, v in (d.get("sec_per_result") or {}).items()},
        model_include=tuple(d["model_include"]) if d.get("model_include") else None,
        notes=d.get("notes", ""),
        output_mb_per_result=_fig(d.get("output_mb_per_result"), source),
        dtype=str(d.get("dtype") or "bf16"),
        dtype_source=d.get("dtype_source") or (source if d.get("dtype") else f"default bf16 ({source} sets no dtype)"),
    )


def load_workloads(home: Path | None = None) -> dict[str, Workload]:
    """Built-in workloads, then the user's ~/.moni_pod/workloads.json ({"workloads": [...]}) - same id replaces."""
    out = dict(BUILTIN)
    path = (Path(home) if home else config.home_dir()) / "workloads.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        for d in data.get("workloads", []):
            w = workload_from_dict(d, f"user file {path.name}")
            out[w.id] = w
    return out


# ---- seconds per result for one GPU ------------------------------------------------------
def sec_per_result(w: Workload, gpu: str, items: list[timings_mod.Timing]) -> Figure | None:
    """Measured (timings.json) > published for this GPU > scaled by TFLOPS from the nearest known GPU > None."""
    m = timings_mod.sec_per_result(items, w.id, gpu)
    if m:
        return measured(m[0], f"median of {m[1]} run(s) in timings.json")
    if gpu in w.sec_per_result:
        return w.sec_per_result[gpu]
    target = GPU_TFLOPS.get(gpu)
    if target is None:
        return None
    refs: dict[str, tuple[float, str]] = {g: (f.value, f"{f.value:g} s {f.tag}") for g, f in w.sec_per_result.items()}
    for g in {t.gpu for t in items if t.workload == w.id and t.phase == "generate"}:
        mm = timings_mod.sec_per_result(items, w.id, g)
        if mm:
            refs[g] = (mm[0], f"{mm[0]:.3g} s measured")  # measured beats published as a reference
    refs = {g: r for g, r in refs.items() if g in GPU_TFLOPS}
    if not refs:
        return None
    ref = min(refs, key=lambda g: abs(GPU_TFLOPS[g].value - target.value))  # nearest class of GPU
    sec, what = refs[ref]
    return assumed(sec * GPU_TFLOPS[ref].value / target.value,
                   f"scaled from {what} on {ref} by dense BF16 TFLOPS {GPU_TFLOPS[ref].value:g}/{target.value:g} "
                   "(crude: ignores memory bandwidth and offload)")


def startup(w: Workload, items: list[timings_mod.Timing]) -> Figure | None:
    m = timings_mod.startup_sec(items, w.id)
    if m:
        return measured(m[0], f"median of {m[1]} startup(s) in timings.json")
    return w.startup_sec


def output_mb(w: Workload, items: list[timings_mod.Timing]) -> Figure | None:
    """MB per result to copy off the pod: measured (retrieve timings of this workload) > the workload's figure."""
    m = timings_mod.retrieve_mb_per_result(items, w.id)
    if m:
        return measured(m[0], f"median of {m[1]} retrieve(s) of {w.id} in timings.json")
    return w.output_mb_per_result
