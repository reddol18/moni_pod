"""Issue 7: `moni-pod estimate` - cost per result and wait time, not hourly price. Fake catalog only."""

import fnmatch
import json
import math

import pytest

from moni_pod import assumptions as A
from moni_pod import cli, estimate, timings
from moni_pod.catalog import GpuOffer


def offer(gid, mem, secure=None, community=None, s_stock="HIGH", c_stock="HIGH"):
    return GpuOffer(gid, mem, {"SECURE": secure, "COMMUNITY": community},
                    {"SECURE": s_stock if secure else None, "COMMUNITY": c_stock if community else None})


L4, R4090, A40, ODD = "NVIDIA L4", "NVIDIA GeForce RTX 4090", "NVIDIA A40", "Some GPU Not In The Table"
OFFERS = [offer(L4, 24, secure=0.40), offer(R4090, 24, secure=0.70), offer(A40, 48, secure=0.50, s_stock="NONE"),
          offer(ODD, 24, secure=0.10)]

# A workload with hand values: L4 slow and cheap per hour, 4090 fast and dearer per hour.
W = A.workload_from_dict({"id": "img-test", "title": "test image", "unit": "image", "min_vram_gb": 20,
                          "model": "org/m", "model_gb": 10, "startup_sec": 60,
                          "sec_per_result": {L4: 100, R4090: 20}}, "test")


def build(**kw):
    kw.setdefault("count", 10)
    kw.setdefault("items", [])
    return estimate.build(kw.pop("w", W), kw.pop("offers", OFFERS), True, **kw)


def row(e, gpu):
    return next(r for r in e.rows if r.gpu == gpu)


def test_table_hand_values():
    e = build()
    l4 = row(e, L4)
    # download 10 GB / 0.1 GB/s = 100 s; startup 60 s
    assert e.download_sec.value == pytest.approx(100)
    assert l4.usd_per_result == pytest.approx(0.40 * 100 / 3600)
    assert l4.first_result_sec.value == pytest.approx(100 + 60 + 100)
    assert l4.total_sec.value == pytest.approx(100 + 60 + 10 * 100)
    assert l4.total_usd == pytest.approx(0.40 * 1160 / 3600)
    g = row(e, R4090)
    assert g.total_usd == pytest.approx(0.70 * (160 + 200) / 3600)
    assert l4.sec_per_result.tag == "assumed" and l4.sec_per_result.source == "test"
    assert all(r.gpu != A40 for r in e.rows)  # no stock -> not listed
    assert "no data" in row(e, ODD).reasons  # not in the TFLOPS table, no figure: no guess
    assert row(e, ODD).sec_per_result is None


# ---- retrieval: copying results off the pod (issue 18, ADR-0013) ----------------------------

WR = A.workload_from_dict({"id": "img-ret", "unit": "image", "min_vram_gb": 20, "model_gb": 10, "startup_sec": 60,
                           "sec_per_result": {L4: 100, R4090: 20}, "output_mb_per_result": 2.8}, "test")


def test_retrieval_added_to_total_cost_and_per_n():
    e = build(w=WR)  # 10 x 2.8 MB / 0.56 MB/s (assumed, dogfood #10) = 50 s
    assert e.output_mb.value == 2.8 and e.retrieve_mb_per_sec is A.RETRIEVE_MB_PER_SEC
    assert e.retrieve_sec.value == pytest.approx(50) and e.retrieve_sec.tag == "assumed"
    g = row(e, R4090)
    assert g.total_sec.value == pytest.approx(100 + 60 + 10 * 20 + 50)
    assert g.total_usd == pytest.approx(0.70 * 410 / 3600)
    assert g.usd_per_result_n == pytest.approx(g.total_usd / 10)
    assert g.usd_per_result == pytest.approx(0.70 * 20 / 3600)  # $/res w: warm generation only, unchanged
    assert g.first_result_sec.value == pytest.approx(100 + 60 + 20)  # first result: no retrieval
    text = estimate.render(e)
    assert "Retrieve:   10 x 2.8 MB A at 0.56 MB/s A = 50A s" in text
    assert "cold start and retrieval spread over" in text
    assert "incl. cold start + retrieval" in text and "(retrieve 50s of 6.8m)" in text
    assert not any("copying 10" in n for n in e.notes)  # 50 / 410 = 12% < 25%
    d = e.to_dict()
    assert d["retrieve_sec"]["value"] == 50 and d["output_mb_per_result"]["value"] == 2.8


def test_retrieval_note_when_large_share():
    w = A.workload_from_dict({"id": "fast", "unit": "image", "min_vram_gb": 20, "startup_sec": 10,
                              "sec_per_result": {R4090: 2}, "output_mb_per_result": 1.5}, "t")
    e = build(w=w, offers=[offer(R4090, 24, secure=0.70)], count=37)
    # 37 x 1.5 / 0.56 = 99.1 s of a 10 + 74 + 99.1 s total = 54%
    r = e.recommended
    assert r.total_sec.value == pytest.approx(10 + 74 + 37 * 1.5 / 0.56)
    msg = next(n for n in e.notes if "off the pod" in n and "copying 37" in n)
    assert "54% of the total time" in msg and "assumed, dogfood #10 scp" in msg and "one archive" in msg


def test_measured_retrieve_speed_and_size_preferred():
    items = [timings.Timing(phase="retrieve", seconds=50, gpu=A40, workload="img-ret", mb=100, results=20),
             timings.Timing(phase="retrieve", seconds=10, gpu=L4, mb=40)]  # 2 and 4 MB/s -> median 3
    assert timings.retrieve_mb_per_sec(items) == (pytest.approx(3.0), 2)
    e = build(w=WR, items=items)
    assert e.retrieve_mb_per_sec.tag == "measured" and e.retrieve_mb_per_sec.value == pytest.approx(3.0)
    assert e.output_mb.tag == "measured" and e.output_mb.value == pytest.approx(5.0)  # 100 MB / 20 results
    assert e.retrieve_sec.tag == "measured" and e.retrieve_sec.value == pytest.approx(10 * 5 / 3)


def test_unknown_output_size_is_not_counted_and_said():
    e = build()  # W has no output size
    assert e.retrieve_sec is None and row(e, L4).total_sec.value == pytest.approx(1160)
    assert any("output size per image not known" in n for n in e.notes)
    assert "Retrieve:   not counted (output size unknown)" in estimate.render(e)


def test_modal_rows_do_not_count_retrieval():
    e = build(w=WR, offers=[], backend="modal", count=10)
    m = row(e, "Modal L4")
    assert m.total_sec.value == pytest.approx(100 + 60 + 10 * 100)  # no retrieval in Modal rows
    assert any("copying results off is not counted" in n for n in e.notes)


def test_builtin_output_sizes_cite_a_source_or_basis():
    ws = A.BUILTIN
    assert ws["image-flux2-klein-4b-1024"].output_mb_per_result.value == 1.5
    assert "dogfood #10" in ws["image-flux2-klein-4b-1024"].output_mb_per_result.source
    assert ws["music-stable-audio-3-small"].output_mb_per_result.value == 21
    assert "dogfood #9" in ws["music-stable-audio-3-small"].output_mb_per_result.source
    assert ws["music-stable-audio-3-medium"].output_mb_per_result.value == pytest.approx(31.75)
    assert ws["video-wan21-i2v-14b-720p"].output_mb_per_result is None  # no bitrate in a source: no guess
    for w in ws.values():
        f = w.output_mb_per_result
        assert f is None or (f.tag == "assumed" and "http" in f.source)
    assert A.RETRIEVE_MB_PER_SEC.value == 0.56 and "dogfood #10" in A.RETRIEVE_MB_PER_SEC.source


def test_cheapest_hourly_is_not_cheapest_per_result():
    e = build()
    assert e.recommended.gpu == R4090  # $0.0700 total vs $0.1289
    msg = next(n for n in e.notes if "cheapest per hour" in n)
    assert "NOT the cheapest for 10 image(s) incl. cold start" in msg and L4 in msg and R4090 in msg
    text = estimate.render(e)
    assert "Recommended: NVIDIA GeForce RTX 4090 SECURE" in text and "NOT the cheapest for 10" in text


A100P, H200 = "NVIDIA A100 80GB PCIe", "NVIDIA H200"
WAN = A.BUILTIN["video-wan21-i2v-14b-720p"]
# The live 2026-12-09 shape: A100 PCIe cheaper per hour AND per N incl. cold start; H200 COMMUNITY cheaper warm.
WAN_OFFERS = [offer(A100P, 80, secure=2.09), offer(H200, 141, community=3.59)]


def test_cheapest_note_uses_the_recommendation_basis():
    """Regression (Task A): the note compared warm $/result while the recommendation ranks by total for N, so it
    said 'NOT the cheapest' about the GPU it had just recommended."""
    e = build(w=WAN, offers=WAN_OFFERS, count=3)
    a100, h200 = row(e, A100P), row(e, H200)
    assert h200.usd_per_result < a100.usd_per_result  # warm: H200 cheaper ($1.4875 vs $1.5765)
    assert a100.usd_per_result == pytest.approx(1.5765, abs=1e-4)
    assert a100.total_usd < h200.total_usd  # incl. the 823 s download at each rate: A100 cheaper for 3
    assert e.recommended is a100
    assert a100.usd_per_result_n == pytest.approx(a100.total_usd / 3)
    assert not any("NOT the cheapest" in n for n in e.notes)
    assert any("A100 80GB PCIe SECURE, is also the cheapest for 3 clip(s) incl. cold start" in n for n in e.notes)
    text = estimate.render(e)
    assert "$/res w" in text and "$/res N" in text and "warm cost of one result" in text
    assert f"Recommended: {A100P} SECURE - >=${a100.usd_per_result_n:.4f}/clip incl. cold start" in text


def test_cheapest_note_fires_when_bases_really_differ():
    e = build(w=WAN, offers=WAN_OFFERS, count=20)  # more clips: H200's speed outweighs its cold start
    assert e.recommended.gpu == H200
    msg = next(n for n in e.notes if "cheapest per hour" in n)
    assert f"{A100P} SECURE ($2.09/h), is NOT the cheapest for 20 clip(s) incl. cold start: {H200} COMMUNITY" in msg


# ---- Modal (ADR-0012 stage 0) -------------------------------------------------------------

def test_modal_table_is_sourced_and_hand_values():
    gpus = {g.name: g for g in A.MODAL_GPUS}
    assert set(gpus) == {"A10", "L4", "L40S", "A100 40GB", "A100 80GB", "H100", "H200", "B200",
                         "B300", "RTX PRO 6000", "T4"}
    assert gpus["A100 80GB"].usd_per_sec.value == 0.000747 and gpus["H100"].usd_per_sec.value == 0.001192
    assert gpus["A100 80GB"].usd_per_hr == pytest.approx(2.6892)
    # modal.com/pricing 2026-12-23, per hour
    hourly = {"B300": 8.99, "B200": 7.49, "H200": 4.99, "H100": 4.29, "RTX PRO 6000": 3.39, "A100 80GB": 2.69,
              "A100 40GB": 2.19, "L40S": 1.99, "A10": 0.99, "L4": 0.74, "T4": 0.54}
    for name, usd_hr in hourly.items():
        assert gpus[name].usd_per_hr == pytest.approx(usd_hr, abs=0.005), name
    for g in gpus.values():
        assert g.usd_per_sec.tag == "assumed" and "https://modal.com/pricing" in g.usd_per_sec.source
        assert "2026-12-23" in g.usd_per_sec.source
        assert g.vram_gb is None or "http" in g.vram_gb.source
        assert g.speed_ref is None or g.speed_ref in A.GPU_TFLOPS  # no invented speed figure
    assert gpus["A10"].speed_ref is None and gpus["B200"].speed_ref is None and gpus["B200"].vram_gb is None
    assert {n: gpus[n].gpu_arg for n in ("B300", "RTX PRO 6000", "T4")} == {
        "B300": "B300", "RTX PRO 6000": "RTX-PRO-6000", "T4": "T4"}  # modal.com/docs/guide/gpu
    assert [gpus[n].vram_gb.value for n in ("B300", "RTX PRO 6000", "T4")] == [288, 96, 16]
    assert gpus["B300"].speed_ref == "NVIDIA B300 SXM6 AC"
    assert A.bf16_support("T4").status == "no" and A.bf16_support("RTX PRO 6000").arch == "Blackwell"
    assert A.bf16_support("B300").arch == "Blackwell"
    assert A.MODAL_VOLUME_FREE_GIB == 1024 and A.MODAL_VOLUME_USD_PER_GIB_MONTH.value == 0.09
    assert A.MODAL_STARTER_CREDIT_USD.value == 30 and A.MODAL_SCALEDOWN_SEC.value == 60


def test_modal_rows_per_second_and_session_budget():
    e = build(w=WAN, offers=WAN_OFFERS, count=3, backend="modal", session_budget=2.0)
    assert {r.backend for r in e.rows} == {"modal"}  # RunPod offers ignored
    a = row(e, "Modal A100 80GB")
    assert a.cloud == "MODAL" and a.stock is None and a.sec_per_result.value == 2715.5  # A100 figure
    dl = 82.27 / 0.1
    assert a.total_usd == pytest.approx(0.000747 * (dl + 3 * 2715.5 + 60))  # cold start + N + scaledown, no idle
    assert a.within_budget is False and "session budget $2.00" in a.reasons[-1]
    assert e.recommended is None  # all over the $2 session budget
    assert "no data" in row(e, "Modal A10").reasons and "VRAM not stated in our sources" in row(e, "Modal B200").reasons
    assert row(e, "Modal H100").sec_per_result.value == 1491.6  # H100 SXM figure
    assert not row(e, "Modal L40S").fits  # 48 GB < 80 GB
    e2 = build(w=WAN, offers=WAN_OFFERS, count=3, backend="modal", budget=10, session_budget=2.0)
    assert e2.recommended is not None and e2.recommended.backend == "modal"  # explicit --budget wins
    text = estimate.render(e2)
    assert "not startable from moni-pod yet (stage 2+)" in text and "STOCK NOT CHECKED" not in text
    assert "Modal prices are static" in text and "n/a" in text


def test_modal_all_backends_in_one_table_and_interactive():
    w = A.workload_from_dict({"id": "x", "unit": "image", "min_vram_gb": 20, "model_gb": 10, "startup_sec": 60,
                              "sec_per_result": {L4: 100, R4090: 20}}, "t")
    e = build(w=w, count=1, backend="all", session_budget=2.0, mode="interactive", offers=[offer(L4, 24, secure=2.0)])
    backends = {r.backend for r in e.rows}
    assert backends == {"runpod", "modal"}
    m = row(e, "Modal L4")
    assert m.total_usd == pytest.approx(0.000206 * (100 + 60 + 100 + 60))
    assert e.recommended.backend == "modal" and e.recommended.gpu == "Modal L4"  # no idle cost, cheapest for 1
    assert e.interactive["backend"] == "modal" and e.interactive["scaledown_sec"] == 60
    text = estimate.render(e)
    assert "per-second billing" in text and "scaledown_window tail" in text
    assert e.storage is not None and e.storage["gpu"] == L4 and e.storage["cloud"] == "SECURE"  # RunPod rows only


def test_list_backend_modal_needs_no_key(monkeypatch, capsys):
    def no_key():
        raise AssertionError("must not need the RunPod key")
    monkeypatch.setattr(cli, "_client", no_key)
    assert cli.main(["list", "--backend", "modal"]) == 0
    out = capsys.readouterr().out
    assert "STATIC price table" in out and "https://modal.com/pricing" in out and "2026-12-23" in out
    assert "RTX PRO 6000" in out and "B300" in out and "T4" in out
    assert "A100 80GB" in out and "2.69" in out and "11.2h" in out  # $30 / $2.6892/h
    assert "session budget ($2.00)" in out
    assert cli.main(["list", "--backend", "modal", "--min-vram", "80", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {g["name"] for g in data["gpus"]} == {"A100 80GB", "H100", "H200", "B300", "RTX PRO 6000"} and data["static"] is True
    assert cli.main(["estimate", "--workload", "video-wan21-i2v-14b-720p", "--backend", "modal", "--count", "3",
                     "--budget", "10"]) == 0
    assert "Modal A100 80GB" in capsys.readouterr().out


def test_max_wait_excludes_gpus():
    # make L4 the cheaper one per result, then exclude it by --max-wait
    w = A.workload_from_dict({"id": "x", "min_vram_gb": 20, "startup_sec": 0,
                              "sec_per_result": {L4: 30, R4090: 20}}, "test")
    assert build(w=w).recommended.gpu == L4
    e = build(w=w, max_wait=25)
    assert e.recommended.gpu == R4090
    l4 = row(e, L4)
    assert l4.meets_wait is False and not l4.eligible and "max wait 25 s" in l4.reasons[0]
    none = build(w=w, max_wait=5)
    assert none.recommended is None and any("no GPU meets every limit" in n for n in none.notes)


def test_budget_excludes():
    e = build(budget=0.10)  # L4 $0.129 > 0.10; 4090 $0.07
    assert row(e, L4).within_budget is False and e.recommended.gpu == R4090


def test_vram_does_not_fit():
    big = A.workload_from_dict({"id": "big", "min_vram_gb": 40, "sec_per_result": {L4: 1, R4090: 1}}, "t")
    e = build(w=big)
    assert e.recommended is None and all(not r.fits for r in e.rows)


def test_measured_overrides_assumed():
    items = [timings.Timing(phase="generate", seconds=50, gpu=L4, workload="img-test", results=5, warm=True),
             timings.Timing(phase="generate", seconds=300, gpu=L4, workload="img-test", warm=False)]  # cold ignored
    e = build(items=items)
    s = row(e, L4).sec_per_result
    assert s.tag == "measured" and s.value == pytest.approx(10)
    assert e.recommended.gpu == L4  # now 10 s on a $0.40 GPU beats 20 s on $0.70
    assert row(e, R4090).sec_per_result.tag == "assumed"


def test_measured_startup_and_download_speed():
    items = [timings.Timing(phase="startup", seconds=30, gpu=L4, workload="img-test"),
             timings.Timing(phase="download", seconds=20, gpu=L4, model="org/m", gb=10)]
    e = build(items=items)
    assert e.startup_sec.tag == "measured" and e.startup_sec.value == 30
    assert e.download_sec.value == pytest.approx(20)  # 10 GB at measured 0.5 GB/s


def test_scaled_by_tflops_from_nearest_gpu():
    wan = A.BUILTIN["video-wan21-i2v-14b-720p"]
    s = A.sec_per_result(wan, "NVIDIA H100 PCIe", [])
    assert s.tag == "assumed" and s.value == pytest.approx(1491.6 * 989.5 / 756)  # nearer to H100 SXM than A100
    assert "scaled from" in s.source
    assert A.sec_per_result(wan, "NVIDIA A100-SXM4-80GB", []).value == 2715.5  # published, not scaled
    assert A.sec_per_result(wan, "Unknown GPU", []) is None


ISSUE15_GPUS = {  # RunPod id -> dense BF16 (or FP16 tensor) TFLOPS from the cited NVIDIA document
    "NVIDIA GeForce RTX 3070": 40.6, "NVIDIA GeForce RTX 3080": 59.5, "NVIDIA GeForce RTX 3080 Ti": 68.2,
    "NVIDIA GeForce RTX 3090": 71.0, "NVIDIA GeForce RTX 3090 Ti": 80.0, "NVIDIA GeForce RTX 4070 Ti": 80.2,
    "NVIDIA GeForce RTX 4080": 97.5, "NVIDIA GeForce RTX 5080": 112.6, "NVIDIA RTX A4000": 76.7,
    "NVIDIA RTX A4500": 94.6, "Tesla V100-SXM2-16GB": 125.0, "NVIDIA H100 NVL": 835.5, "NVIDIA H200 NVL": 835.5,
    "NVIDIA B200": 2250.0, "NVIDIA B300 SXM6 AC": 2250.0,
}


@pytest.mark.parametrize("gpu,tflops", ISSUE15_GPUS.items())
def test_issue15_gpus_have_sourced_figures(gpu, tflops):
    f = A.GPU_TFLOPS[gpu]
    assert f.value == tflops and f.tag == "assumed" and "nvidia.com" in f.source


def test_rtx3090_gets_a_prediction_in_estimate():
    """Issue 15: dogfood #9 skipped the cheapest 24 GB GPU because `estimate` said "no data"."""
    sa3 = A.BUILTIN["sfx-stable-audio-3-small"]
    r3090 = "NVIDIA GeForce RTX 3090"
    e = build(w=sa3, offers=[offer(r3090, 24, community=0.22), offer(A40, 48, secure=0.59)], count=5)
    r = row(e, r3090)
    assert r.sec_per_result is not None and "no data" not in r.reasons
    assert r.sec_per_result.value == pytest.approx(0.46 * 989.5 / 71.0)  # scaled from the H200 figure
    assert "scaled from" in r.sec_per_result.source
    for gpu in ("NVIDIA GeForce RTX 4080 SUPER", "NVIDIA RTX 4000 Ada Generation", "NVIDIA RTX PRO 6000 Blackwell "
                "Server Edition"):  # no NVIDIA dense BF16 figure read: still no guess
        assert gpu not in A.GPU_TFLOPS


def test_builtin_workloads_cover_image_3d_video_and_cite_sources():
    ws = A.load_workloads()
    assert {"image-flux-dev-1024", "image-flux2-klein-4b-1024", "3d-hunyuan3d2", "video-wan21-i2v-14b-720p", "music-musicgen-large",
            "sfx-stable-audio-open"} <= set(ws)
    for w in ws.values():
        for f in [w.min_vram_gb, w.model_gb, *w.sec_per_result.values()]:
            assert f is None or ("http" in f.source or f.source.endswith((A.PLACEHOLDER, A.PLACEHOLDER_ISSUE9)))
    assert A.DOWNLOAD_GB_PER_SEC.source == A.PLACEHOLDER
    assert all("http" in f.source for f in A.GPU_TFLOPS.values())


def test_flux2_klein_4b_workload_dogfood10():
    w = A.BUILTIN["image-flux2-klein-4b-1024"]
    assert w.model == "black-forest-labs/FLUX.2-klein-4B" and w.unit == "image"
    assert w.min_vram_gb.value == 13 and w.min_vram_gb.tag == "assumed" and "FLUX.2-klein-4B" in w.min_vram_gb.source
    assert w.model_gb.value == 15.98 and "2026-12-10" in w.model_gb.source
    assert "FLUX.2-klein-4B" in w.model_gb.source
    assert w.sec_per_result == {} and w.startup_sec is None  # nothing published on a named GPU: never a guess
    assert "--hf-secret" not in w.notes and "Flux2KleinPipeline" in w.notes and "pixel-art-lora" in w.notes
    # include keeps the diffusers layout and skips the duplicate single file (file list from the HF API, 2026-12-10)
    files = ["flux-2-klein-4b.safetensors", "model_index.json", "scheduler/scheduler_config.json",
             "text_encoder/model-00001-of-00002.safetensors", "tokenizer/tokenizer.json",
             "transformer/diffusion_pytorch_model.safetensors", "vae/diffusion_pytorch_model.safetensors",
             "README.md", "realism.jpg"]
    kept = [f for f in files if any(fnmatch.fnmatch(f, p) for p in w.model_include)]
    assert "flux-2-klein-4b.safetensors" not in kept and "realism.jpg" not in kept
    assert "transformer/diffusion_pytorch_model.safetensors" in kept and "vae/diffusion_pytorch_model.safetensors" in kept
    e = build(w=w, offers=[offer(L4, 24, secure=0.43), offer("NVIDIA GeForce RTX 3070", 8, community=0.13)])
    assert e.recommended is None and all(r.sec_per_result is None for r in e.rows)
    assert row(e, L4).fits and not row(e, "NVIDIA GeForce RTX 3070").fits  # 24 GB fits 13 GB, 8 GB does not
    assert "VRAM 8 GB < 13 GB" in row(e, "NVIDIA GeForce RTX 3070").reasons


def test_hunyuan_without_time_shows_no_data():
    e = build(w=A.BUILTIN["3d-hunyuan3d2"])
    assert e.recommended is None and all(r.sec_per_result is None for r in e.rows)
    assert any("measure one" in n for n in e.notes)


@pytest.mark.parametrize("wid,repo,gb,gated", [
    ("music-musicgen-large", "facebook/musicgen-large", 13.72, False),
    ("sfx-stable-audio-open", "stabilityai/stable-audio-open-1.0", 5.30, True),
])
def test_audio_workloads_issue9(wid, repo, gb, gated):
    w = A.BUILTIN[wid]
    assert w.model == repo and w.model_gb.value == gb and repo in w.model_gb.source and "2026-12-09" in w.model_gb.source
    assert w.sec_per_result == {} and w.startup_sec is None  # no published time: "no data", never a guess
    assert A.PLACEHOLDER_ISSUE9 in w.min_vram_gb.source and w.min_vram_gb.tag == "assumed"
    assert w.model_include and ("--hf-secret" in w.notes) == gated
    e = build(w=w)
    assert e.recommended is None and all(r.sec_per_result is None for r in e.rows)
    assert any("timing import" in n for n in e.notes)


@pytest.mark.parametrize("wid,repo,gb,vram,sec", [
    ("sfx-stable-audio-3-small", "stabilityai/stable-audio-3-small-sfx", 3.49, 1.89, 0.46),
    ("music-stable-audio-3-small", "stabilityai/stable-audio-3-small-music", 3.49, 2.40, 0.45),
    ("music-stable-audio-3-medium", "stabilityai/stable-audio-3-medium", 10.45, 6.52, 1.31),
])
def test_stable_audio_3_workloads_issue9(wid, repo, gb, vram, sec):
    w = A.BUILTIN[wid]
    assert w.model == repo and w.model_gb.value == gb and repo in w.model_gb.source and "2026-12-09" in w.model_gb.source
    assert w.min_vram_gb.value == vram and "stable-audio-3" in w.min_vram_gb.source and "H200" in w.min_vram_gb.source
    h200 = w.sec_per_result["NVIDIA H200"]
    assert h200.value == sec and h200.tag == "assumed" and "not stated" in h200.source
    assert "--hf-secret" in w.notes and "44.1 kHz stereo" in w.notes and "not diffusers" in w.notes
    assert ("Flash Attention 2" in w.notes) == (wid == "music-stable-audio-3-medium")
    assert w.model_include == ("model.safetensors", "model_config.json", "t5gemma-b-b-ul2/*", "LICENSE.md",
                               "LICENSE_GEMMA.md", "NOTICE")
    s = A.sec_per_result(w, A40, [])  # scaled from the published H200 figure, tagged as such
    assert s.tag == "assumed" and "scaled from" in s.source


def test_stable_audio_3_include_selects_model_and_encoder_only():
    from moni_pod.prefetch import ModelFiles
    mf = ModelFiles("stabilityai/stable-audio-3-small-sfx", [
        ("model.safetensors", 2270384940), ("model_config.json", 1), ("t5gemma-b-b-ul2/model.safetensors", 1183022944),
        ("t5gemma-b-b-ul2/tokenizer.json", 1), ("LICENSE.md", 1), ("LICENSE_GEMMA.md", 1), ("NOTICE", 1),
        ("README.md", 1), ("Stable_Audio_3.0_Thumbnail_1x1.png", 1462873), (".gitattributes", 1)], gated=True)
    got = {p for p, _ in mf.select(list(A.BUILTIN["sfx-stable-audio-3-small"].model_include))}
    assert got == {"model.safetensors", "model_config.json", "t5gemma-b-b-ul2/model.safetensors",
                   "t5gemma-b-b-ul2/tokenizer.json", "LICENSE.md", "LICENSE_GEMMA.md", "NOTICE"}


def test_audio_include_patterns_select_the_documented_files():
    from moni_pod.prefetch import ModelFiles
    mg = ModelFiles("facebook/musicgen-large", [
        ("config.json", 1), ("pytorch_model-00001-of-00002.bin", 9987827539),
        ("pytorch_model-00002-of-00002.bin", 3731608779), ("spiece.model", 1), ("state_dict.bin", 6514108999),
        ("compression_state_dict.bin", 236001935), ("README.md", 1)], gated=False)
    assert {p for p, _ in mg.select(list(A.BUILTIN["music-musicgen-large"].model_include))} == {
        "config.json", "pytorch_model-00001-of-00002.bin", "pytorch_model-00002-of-00002.bin", "spiece.model"}
    sa = ModelFiles("stabilityai/stable-audio-open-1.0", [
        ("model_index.json", 1), ("transformer/diffusion_pytorch_model.safetensors", 4227806200),
        ("vae/diffusion_pytorch_model.safetensors", 1), ("model.ckpt", 4853997287), ("model.safetensors", 1),
        ("vae_model.ckpt", 1), ("freesound_dataset_attribution2.csv", 1)], gated=True)
    assert {p for p, _ in sa.select(list(A.BUILTIN["sfx-stable-audio-open"].model_include))} == {
        "model_index.json", "transformer/diffusion_pytorch_model.safetensors", "vae/diffusion_pytorch_model.safetensors"}


# ---- one session budget for RunPod and Modal rows (user decision 2026-12-09) ---------------

def test_session_budget_applies_to_runpod_rows():
    e = build(w=WAN, offers=WAN_OFFERS, count=3, session_budget=2.0)  # A100 >= $5.21, H200 more
    a100 = row(e, A100P)
    assert a100.within_budget is False and not a100.eligible
    assert a100.reasons == [f"over session budget $2.00 (${a100.total_usd:.2f})"]
    assert e.recommended is None
    assert e.cheapest_over_budget is a100
    assert e.budget_needed == pytest.approx(math.ceil(a100.total_usd * 100) / 100)
    note = next(n for n in e.notes if "nothing fits" in n)
    assert "the session budget $2.00 (RunPod and Modal share it)" in note and A100P in note
    assert f"needs --budget >={e.budget_needed:.2f}" in note
    text = estimate.render(e)
    assert "Recommended:" not in text
    assert f"No recommendation within the budget. Cheapest option: {A100P} SECURE" in text
    assert "session budget: $2.00" in text
    d = e.to_dict()
    assert d["budget_needed_usd"] == e.budget_needed and d["cheapest_over_budget"]["gpu"] == A100P


def test_explicit_budget_overrides_session_budget_for_runpod():
    e = build(w=WAN, offers=WAN_OFFERS, count=3, session_budget=2.0, budget=10)
    assert e.recommended.gpu == A100P and e.budget_needed is None
    e = build(w=WAN, offers=WAN_OFFERS, count=3, session_budget=50, budget=1)
    assert e.recommended is None and "$1.00" in next(n for n in e.notes if "nothing fits" in n)
    assert row(e, A100P).reasons[0].endswith("> budget $1.00")


def test_session_budget_same_rule_for_both_backends():
    e = build(w=WAN, offers=WAN_OFFERS, count=3, backend="all", session_budget=2.0)
    assert all(r.within_budget is False for r in e.rows if r.total_usd is not None)
    assert e.recommended is None and e.cheapest_over_budget.gpu == A100P  # cheapest across RunPod and Modal
    e = build(w=WAN, offers=WAN_OFFERS, count=3, backend="all", session_budget=6.0)  # A100 ~$5.21 fits
    assert e.recommended.gpu == A100P
    assert row(e, "Modal H100").within_budget is False  # ~$6.39 still over


def test_other_limits_are_not_reported_as_budget():
    w = A.workload_from_dict({"id": "x", "min_vram_gb": 20, "startup_sec": 0, "sec_per_result": {L4: 30}}, "t")
    e = build(w=w, offers=[offer(L4, 24, secure=0.4)], max_wait=5, session_budget=0.0001)
    assert e.cheapest_over_budget is None and any("no GPU meets every limit" in n for n in e.notes)


def test_unknown_startup_gives_lower_bounds():
    w = A.workload_from_dict({"id": "x", "min_vram_gb": 20, "model_gb": 10, "sec_per_result": {L4: 10}}, "t")
    e = build(w=w, offers=[offer(L4, 24, secure=0.4)])
    r = row(e, L4)
    assert r.first_result_sec is None and r.first_result_min_sec == pytest.approx(110)
    assert ">=" in estimate.render(e)


def test_user_workloads_file_overrides(isolated_home):
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "workloads.json").write_text(json.dumps({"workloads": [
        {"id": "image-flux-dev-1024", "min_vram_gb": 24, "sec_per_result": {L4: {"value": 9, "source": "my run"}}},
        {"id": "music-mine", "unit": "track", "min_vram_gb": 16, "sec_per_result": {L4: 40}}]}))
    ws = A.load_workloads()
    assert ws["image-flux-dev-1024"].min_vram_gb.value == 24
    assert ws["image-flux-dev-1024"].sec_per_result[L4].source == "my run"
    assert ws["music-mine"].sec_per_result[L4].source == "user file workloads.json"


def test_break_even_hand_values():
    # issue 8's numbers: 140 GB, 15 min download on a $0.69/h A6000
    s = estimate.storage_tradeoff(0.69, A.assumed(140, "t"), A.assumed(900, "t"), sessions_per_month=10)
    assert s["redownload_usd_per_session"] == pytest.approx(0.1725)
    assert s["volume_usd_per_month"] == pytest.approx(9.8)
    assert s["break_even_sessions_per_month"] == pytest.approx(56.8)
    assert s["redownload_usd_per_month"] == pytest.approx(1.725, abs=0.006) and s["cheaper"] == "re-download"
    assert estimate.storage_tradeoff(0.69, A.assumed(140, "t"), A.assumed(900, "t"), 60)["cheaper"] == "network volume"
    assert A.network_volume_rate(1200).value == 0.05


def test_interactive_tradeoff_hand_values():
    i = estimate.interactive_tradeoff(2.0, A.assumed(600, "t"), 500)
    assert i["cold_start_usd"] == pytest.approx(0.3333, abs=1e-4)
    assert i["break_even_idle_sec"] == 600 and i["suggested_idle_stop_min"] == 10
    assert not i["cold_start_is_lower_bound"]
    lb = estimate.interactive_tradeoff(2.0, None, 125)
    assert lb["cold_start_is_lower_bound"] and lb["suggested_idle_stop_min"] == 3


def test_interactive_mode_output():
    e = build(mode="interactive", sessions_per_month=4)
    assert e.interactive["gpu"] == R4090
    assert e.interactive["cold_start_sec"] == pytest.approx(160)
    text = estimate.render(e)
    assert "keep warm while idle: $0.70/h" in text and "break-even idle gap" in text
    assert "issues/4" in text
    assert "Model storage" in text and "at 4 sessions/month" in text


def test_cloud_filter_and_unchecked_stock():
    offers = [offer(L4, 24, secure=0.40, community=0.30)]
    assert {r.cloud for r in build(offers=offers).rows} == {"SECURE", "COMMUNITY"}
    assert {r.cloud for r in build(offers=offers, cloud="COMMUNITY").rows} == {"COMMUNITY"}
    e = estimate.build(W, [offer(A40, 48, secure=0.5, s_stock="NONE")], False, count=1, items=[])
    assert len(e.rows) == 1 and e.rows[0].stock is None  # stock not checked: priced anyway


class FakeClient:
    def list_gpu_types(self, cloud=None, count=1):
        rows = [{"id": L4, "memory": 24, "price": {"secure": 0.40, "community": None}, "community": False},
                {"id": R4090, "memory": 24, "price": {"secure": 0.70, "community": None}, "community": False}]
        for r in rows:
            r["availability"] = "HIGH" if cloud == "SECURE" else "NONE"
        return rows

    def list_datacenters(self):
        return [{"id": "EU-RO-1", "gpuAvailability": [{"id": L4, "availability": "NONE"},
                                                      {"id": R4090, "availability": "LOW"}]},
                {"id": "US-KS-2", "gpuAvailability": []}]


def test_datacenter_stock_filter():
    dc = estimate.datacenter_stock(FakeClient(), "EU-RO-1")
    e = build(dc_stock=dc, datacenter="EU-RO-1")
    assert [r.gpu for r in e.rows] == [R4090] and e.rows[0].stock == "LOW"
    assert any("data center EU-RO-1" in n for n in e.notes)
    with pytest.raises(estimate.EstimateError):
        estimate.datacenter_stock(FakeClient(), "nowhere")


def test_cli_estimate(isolated_home, capsys):
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "workloads.json").write_text(json.dumps({"workloads": [
        {"id": "img-test", "min_vram_gb": 20, "model_gb": 10, "startup_sec": 60,
         "sec_per_result": {L4: 100, R4090: 20}}]}))
    args = cli.build_parser().parse_args(["estimate", "--workload", "img-test", "--count", "10", "--max-wait", "50",
                                          "--json"])
    assert cli.cmd_estimate(args, client=FakeClient()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["recommended"] == {"gpu": R4090, "cloud": "SECURE"}
    assert {r["gpu"] for r in out["rows"]} == {L4, R4090}
    args = cli.build_parser().parse_args(["estimate", "--workload", "img-test", "--datacenter", "EU-RO-1"])
    assert cli.cmd_estimate(args, client=FakeClient()) == 0
    assert "data center EU-RO-1" in capsys.readouterr().out
    assert cli.cmd_estimate(cli.build_parser().parse_args(["estimate"])) == 0  # lists workloads, no client needed
    assert "video-wan21-i2v-14b-720p" in capsys.readouterr().out


# ---- precision: no bf16 GPUs for bf16 workloads (issue 19) ---------------------------------

V100 = "Tesla V100-SXM2-16GB"
BF_OFFERS = [offer(V100, 16, community=0.23), offer(R4090, 24, community=0.70), offer(ODD, 24, community=0.30)]
BF_SPR = {V100: 10, R4090: 10, ODD: 10}


def _bf_workload(**extra):
    return A.workload_from_dict({"id": "img-bf", "unit": "image", "min_vram_gb": 13, "model_gb": 10,
                                 "startup_sec": 60, "sec_per_result": BF_SPR, **extra}, "test")


def test_bf16_workload_does_not_recommend_v100_and_shows_reason():
    w = _bf_workload()  # no dtype in the file: default bf16
    assert w.dtype == "bf16" and w.needs_bf16
    e = build(w=w, offers=BF_OFFERS)
    v = row(e, V100)
    assert "no bf16 (Volta)" in v.reasons and not v.eligible and v.bf16 == "no"
    assert e.recommended is not None and e.recommended.gpu != V100
    assert not any(V100 in n and "cheapest" in n for n in e.notes)  # not offered as the cheapest option either
    text = estimate.render(e)
    v_line = next(line for line in text.splitlines() if line[1:].startswith(V100))
    assert "no bf16 (Volta)" in v_line and not v_line.startswith(">")
    d = e.to_dict()
    vd = next(r for r in d["rows"] if r["gpu"] == V100)
    assert "no bf16 (Volta)" in vd["reasons"] and vd["bf16_support"] == "no" and vd["eligible"] is False
    assert d["workload"]["dtype"] == "bf16"


def test_bf16_unknown_gpu_is_not_excluded():
    e = build(w=_bf_workload(), offers=BF_OFFERS)
    odd = row(e, ODD)
    assert odd.bf16 == "unknown" and odd.eligible and "bf16 support unknown" in odd.remarks
    assert e.recommended.gpu == ODD  # cheapest eligible: $0.30/h beats the 4090
    odd_line = next(line for line in estimate.render(e).splitlines() if line[1:].startswith(ODD))
    assert "bf16 support unknown" in odd_line


def test_fp16_override_workload_keeps_v100():
    w = _bf_workload(dtype="fp16")
    assert not w.needs_bf16
    e = build(w=w, offers=BF_OFFERS)
    v = row(e, V100)
    assert v.eligible and v.bf16 is None and e.recommended.gpu == V100
    assert not any("bf16" in n for n in e.notes)


def test_dtype_read_from_workloads_json(isolated_home):
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "workloads.json").write_text(json.dumps({"workloads": [
        {"id": "image-flux2-klein-4b-1024", "min_vram_gb": 13, "dtype": "fp16"}]}))
    ws = A.load_workloads(isolated_home)
    assert ws["image-flux2-klein-4b-1024"].dtype == "fp16"
    assert ws["image-flux-dev-1024"].dtype == "bf16"


def test_builtin_workloads_state_precision_with_source():
    for w in A.BUILTIN.values():
        assert w.dtype in ("bf16", "fp16", "fp32") and w.dtype_source, w.id
    assert A.BUILTIN["image-flux2-klein-4b-1024"].needs_bf16


@pytest.mark.parametrize("gpu,status,arch", [
    ("Tesla V100-SXM2-16GB", "no", "Volta"), ("Tesla V100-PCIE-16GB", "no", "Volta"),
    ("Tesla T4", "no", "Turing"), ("NVIDIA GeForce RTX 2080 Ti", "no", "Turing"),
    ("Quadro RTX 6000", "no", "Turing"), ("Tesla P100-PCIE-16GB", "no", "Pascal"),
    ("NVIDIA GeForce RTX 3090", "yes", "Ampere"), ("NVIDIA RTX A4000", "yes", "Ampere"),
    ("NVIDIA A40", "yes", "Ampere"), ("NVIDIA A100-SXM4-80GB", "yes", "Ampere"), ("NVIDIA A30", "yes", "Ampere"),
    ("NVIDIA GeForce RTX 4090", "yes", "Ada"), ("NVIDIA RTX 2000 Ada Generation", "yes", "Ada"),
    ("NVIDIA L4", "yes", "Ada"), ("NVIDIA L40S", "yes", "Ada"), ("NVIDIA H100 80GB HBM3", "yes", "Hopper"),
    ("NVIDIA H200 NVL", "yes", "Hopper"), ("NVIDIA GeForce RTX 5090", "yes", "Blackwell"),
    ("NVIDIA RTX PRO 6000 Blackwell Server Edition", "yes", "Blackwell"), ("NVIDIA B300 SXM6 AC", "yes", "Blackwell"),
    ("AMD Instinct MI300X OAM", "yes", "CDNA3"), ("AMD Instinct MI350 OAM", "yes", "CDNA4"),
    ("A10", "yes", "Ampere"), ("A100 40GB", "yes", "Ampere"), ("T4", "no", "Turing"),
    ("Some GPU Not In The Table", "unknown", None),
])
def test_bf16_support_table(gpu, status, arch):
    s = A.bf16_support(gpu)
    assert (s.status, s.arch) == (status, arch) and s.source


def test_every_rule_has_a_source_url():
    for _, _, _, source in A._BF16_RULES:
        assert "https://" in source


def test_modal_rows_use_bf16_table(monkeypatch):
    monkeypatch.setattr(A, "MODAL_GPUS", [A.ModalGpu("T4", "T4", A.assumed(0.0001, "test"), A.assumed(16, "test"),
                                                     "NVIDIA L4")])
    w = A.workload_from_dict({"id": "img-m", "min_vram_gb": 13, "model_gb": 10, "startup_sec": 60,
                              "sec_per_result": {L4: 10}}, "test")
    e = build(w=w, backend="modal")
    m = row(e, "Modal T4")
    assert "no bf16 (Turing)" in m.reasons and e.recommended is None


def test_real_modal_table_excludes_t4_for_bf16_and_keeps_blackwell():
    w = A.workload_from_dict({"id": "img-m", "min_vram_gb": 13, "model_gb": 10, "startup_sec": 60,
                              "sec_per_result": {L4: 10}}, "test")
    e = build(w=w, backend="modal")
    t4, pro, b300 = row(e, "Modal T4"), row(e, "Modal RTX PRO 6000"), row(e, "Modal B300")
    assert t4.fits and "no bf16 (Turing)" in t4.reasons and not t4.eligible
    assert pro.bf16 == "yes" and "no data" in pro.reasons  # no TFLOPS figure to scale from
    assert b300.bf16 == "yes" and b300.sec_per_result is not None and b300.fits
    assert e.recommended is not None and e.recommended.gpu != "Modal T4"
    assert any("1 TiB/month" in n for n in e.notes)  # Volume pricing note
