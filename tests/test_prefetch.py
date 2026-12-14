"""Issue 8: model prefetch at /gpu-start. Mocks only (no HF download, no pod)."""

import json
import subprocess

import pytest

from moni_pod import cli, guard, prefetch, start, status, timings
from moni_pod.ledger import Ledger, parse_iso
from tests.conftest import make_record
from tests.test_start import IMAGES, NOW, SETTINGS, FakeClient

GB = 10**9
REPO = "org/model"
FILES = [("transformer/a.safetensors", 8 * GB), ("text_encoder/b.safetensors", 2 * GB), ("model_index.json", 1000),
         ("single.safetensors", 9 * GB), ("old.bin", 5 * GB)]


def files(gated=False, fs=FILES):
    return lambda repo: prefetch.ModelFiles(repo, list(fs), gated)


def q(spec, client=None, model_files=None):
    return start.quote(spec, client=client or FakeClient(), settings=SETTINGS, session_id="sess-A", now=NOW,
                       image_command=lambda i: IMAGES[i], model_files=model_files or files())


def spec(**kw):
    base = dict(gpu="NVIDIA GeForce RTX 4090", cloud="COMMUNITY", template="runpod-torch-v280", hours=2,
                model=REPO, model_include=["transformer/*", "text_encoder/*", "*.json"])
    base.update(kw)
    return start.Spec(**base)


def test_select_include_patterns():
    mf = files()(REPO)
    assert [p for p, _ in mf.select(["*.json"])] == ["model_index.json"]
    assert len(mf.select(None)) == len(FILES)
    assert mf.total_bytes == 24 * GB + 1000


def test_quote_with_model_fits_and_prices_download():
    qt = q(spec())
    assert qt.ok, qt.problems
    pf = qt.prefetch
    assert pf["files"] == 3 and pf["selected_gb"] == pytest.approx(10.0) and pf["repo_gb"] == pytest.approx(24.0)
    # 10 GB / 0.1 GB/s (assumed placeholder) = 100 s at ($0.34 + disk) per hour
    rate = qt.compute_per_hr + qt.running_disk_per_hr
    assert pf["download_sec_est"] == 100 and pf["speed_tag"] == "assumed"
    assert pf["download_usd_est"] == pytest.approx(round(rate * 100 / 3600, 4))
    assert pf["network_volume_month_usd"] == pytest.approx(0.70)  # 10 GB x $0.07
    assert pf["break_even_sessions_per_month"] == pytest.approx(round(0.70 / (rate * 100 / 3600), 1), abs=0.11)
    env = qt.body["env"]
    assert env[prefetch.MODEL_ENV] == REPO and env[prefetch.DIR_ENV] == "/workspace/models/org/model"
    assert env[prefetch.INCLUDE_ENV] == "transformer/*\ntext_encoder/*\n*.json"
    assert env[prefetch.SCRIPT_ENV] == prefetch.PREFETCH_SH and env["HF_XET_HIGH_PERFORMANCE"] == "1"
    assert "HF_TOKEN" not in env
    assert "HF_HUB_ENABLE_HF_TRANSFER" not in env and "[hf_xet]" not in prefetch.PREFETCH_SH  # deprecated / extra
    # the TTL wrapper is untouched: same entrypoint, the watchdog still wraps the original command
    assert qt.body["entrypoint"] == ["/bin/sh", "-c", 'eval "$MONI_POD_TTL_SCRIPT"', "moni-pod-ttl"]
    assert "huggingface" not in " ".join(qt.body["entrypoint"])


def test_quote_render_and_explain_spend_mention_prefetch(monkeypatch):
    text = cli._render_quote(q(spec()))
    assert "Model:      org/model" in text and "10 GB of 24 GB" in text
    assert "network volume holding it costs $0.70/month" in text
    monkeypatch.setattr(cli, "_client", lambda: FakeClient())
    # explain_spend calls quote() with its defaults (registry + Hugging Face): swap those for fakes
    monkeypatch.setattr(start.quote, "__kwdefaults__", {**start.quote.__kwdefaults__,
                                                        "image_command": lambda i: IMAGES[i],
                                                        "model_files": files()})
    msg = cli.explain_spend("start", ["--session", "sess-A", "--gpu", "NVIDIA GeForce RTX 4090", "--cloud",
                                      "COMMUNITY", "--template", "runpod-torch-v280", "--hours", "1",
                                      "--model", REPO, "--include", "transformer/*,*.json",
                                      "--no-local-ssh-key"], "sess-A")
    assert "Downloads model org/model (8 GB" in msg


def test_quote_refuses_when_model_does_not_fit():
    qt = q(spec(model_include=None, volume_gb=20))  # 24 GB > 20 GB volume
    assert not qt.ok and any("model needs ~24.0 GB but the /workspace volume is 20 GB - pass --volume" in p
                             for p in qt.problems)


def test_quote_model_on_container_disk_without_volume():
    qt = q(spec(volume_gb=0, disk_gb=8))
    assert any("container disk is 8 GB - pass --volume" in p for p in qt.problems)
    ok = q(spec(volume_gb=0, disk_gb=40))
    assert ok.ok and ok.prefetch["dir"] == "/workspace/models/org/model"


def test_quote_include_matches_nothing():
    qt = q(spec(model_include=["*.gguf"]))
    assert not qt.ok and any("matches no file" in p for p in qt.problems)
    assert prefetch.MODEL_ENV not in qt.body["env"]


def test_gated_model_warns_without_secret():
    qt = q(spec(), model_files=files(gated=True))
    assert qt.ok and any("is gated" in w and "--hf-secret" in w for w in qt.warnings)


def test_hf_secret_is_a_reference_never_a_value():
    qt = q(spec(hf_secret="hf_read"), model_files=files(gated=True))
    assert qt.body["env"]["HF_TOKEN"] == "{{ RUNPOD_SECRET_hf_read }}"
    assert not any("is gated" in w for w in qt.warnings)
    assert any("not yet verified" in w for w in qt.warnings)
    assert qt.prefetch["hf_secret"] == "hf_read"
    assert json.dumps(qt.body).count("RUNPOD_SECRET_hf_read") == 1  # only the env reference, no value anywhere


def test_bad_secret_name_refused():
    qt = q(spec(hf_secret="x; rm -rf /"))
    assert not qt.ok and any("--hf-secret" in p for p in qt.problems)


def test_unreadable_model_refused():
    def boom(repo):
        raise OSError("404")
    qt = q(spec(), model_files=boom)
    assert any("cannot read model org/model" in p for p in qt.problems)


def test_download_longer_than_ttl_warns():
    big = files(fs=[("a.safetensors", 40 * GB)])
    qt = q(spec(model_include=None, hours=0.05, volume_gb=60), model_files=big)  # 400 s > 180 s
    assert any("longer than the max run time" in w for w in qt.warnings)


def test_execute_records_prefetch_in_ledger():
    client = FakeClient()
    qt = q(spec(), client=client)
    guard.mint("start", "sess-A", now=NOW)
    start.execute(qt, client=client, session_id="sess-A", now=NOW)
    pf = Ledger().get("pod-new-1").prefetch
    assert pf["model"] == REPO and pf["state"] == "requested" and pf["requested_at"] == "2026-10-06T10:00:00Z"
    assert pf["selected_gb"] == pytest.approx(10.0) and pf["status_file"].endswith(".moni_pod_prefetch.json")
    assert client.created[0]["env"][prefetch.MODEL_ENV] == REPO


def test_quote_without_model_has_no_prefetch():
    qt = q(spec(model=None, model_include=None))
    assert qt.prefetch is None and prefetch.SCRIPT_ENV not in qt.body["env"]


# ---- status from the pod -------------------------------------------------------------------------

T0 = parse_iso("2026-10-06T10:00:00Z").timestamp()


def test_parse_status():
    assert prefetch.parse_status("") is None
    assert prefetch.parse_status("garbage") is None
    assert prefetch.parse_status('noise\n{"state": "done"}') == {"state": "done"}


def test_merge_status_hand_values():
    st = {"state": "done", "started": T0, "download_started": T0 + 20, "finished": T0 + 320, "bytes": 12 * GB}
    pf = prefetch.merge_status({"model": REPO}, st, rate_per_hr=0.72)
    assert pf["install_sec"] == 20 and pf["download_sec"] == 300 and pf["gb"] == 12
    assert pf["download_usd"] == pytest.approx(0.06)
    assert pf["download_started"] == "2026-10-06T10:00:20Z" and pf["finished"] == "2026-10-06T10:05:20Z"


def _pod_with_prefetch():
    rec = make_record(pod_id="p1", cost_per_hr=0.70, runs=[{"start": "2026-10-06T10:00:00Z"}],
                      deadline="2026-10-06T12:00:00Z")
    rec.running_disk_per_hr = 0.02
    rec.prefetch = {"model": REPO, "include": ["*.json"], "selected_gb": 12.0, "dir": "/workspace/models/org/model",
                    "status_file": "/workspace/models/org/model/.moni_pod_prefetch.json", "download_sec_est": 120,
                    "download_usd_est": 0.024, "requested_at": "2026-10-06T10:00:00Z", "state": "requested"}
    Ledger().upsert(rec)


class PodClient:
    def get_pod(self, pid):
        return {"id": pid, "ssh": {"direct": {"host": "1.2.3.4", "port": 22022, "username": "root"}}}


def fake_ssh(stdout, rc=0):
    calls = []

    def run(host, port, user, command):
        calls.append((host, port, user, command))
        return subprocess.CompletedProcess([], rc, stdout=stdout, stderr="")
    run.calls = calls
    return run


def test_check_records_ledger_and_one_timing():
    _pod_with_prefetch()
    st = json.dumps({"state": "done", "model": REPO, "started": T0, "download_started": T0 + 10,
                     "finished": T0 + 250, "bytes": 12 * GB})
    ssh = fake_ssh(st + "\n")
    pf = prefetch.check("p1", client=PodClient(), ssh=ssh)
    assert ssh.calls[0][:3] == ("1.2.3.4", 22022, "root")
    assert ssh.calls[0][3] == "cat '/workspace/models/org/model/.moni_pod_prefetch.json' 2>/dev/null || true"
    assert pf["state"] == "done" and pf["download_sec"] == 240
    assert pf["download_usd"] == pytest.approx(0.72 * 240 / 3600, abs=1e-4)
    rec = Ledger().get("p1")
    assert rec.prefetch["timing_recorded"] and rec.prefetch["gb"] == 12
    prefetch.check("p1", client=PodClient(), ssh=ssh)  # second check: no duplicate timing
    items = timings.Timings().load()
    assert len(items) == 1
    t = items[0]
    assert t.phase == "download" and t.seconds == 240 and t.gb == 12 and t.gpu == rec.hw_id and t.model == REPO
    line = status.render_text(status.build(NOW, Ledger().load(), None))
    assert "prefetch: model org/model (12 GB selected): done - downloaded 12 GB in 4.0 min" in line
    assert "billed ~$0.048" in line


def test_check_in_progress_and_errors():
    _pod_with_prefetch()
    pf = prefetch.check("p1", client=PodClient(), ssh=fake_ssh(json.dumps(
        {"state": "downloading", "started": T0, "download_started": T0 + 5})))
    assert pf["state"] == "downloading" and "download_sec" not in pf
    assert timings.Timings().load() == []
    pf = prefetch.check("p1", client=PodClient(), ssh=fake_ssh(""))
    assert pf["note"] == "no status file yet"
    with pytest.raises(prefetch.PrefetchStatusError, match="SSH failed"):
        prefetch.check("p1", client=PodClient(), ssh=fake_ssh("", rc=255))
    with pytest.raises(prefetch.PrefetchStatusError, match="not in the moni_pod ledger"):
        prefetch.check("nope", client=PodClient(), ssh=fake_ssh(""))

    class NoSsh:
        def get_pod(self, pid):
            return {"id": pid}
    with pytest.raises(prefetch.PrefetchStatusError, match="no direct SSH"):
        prefetch.check("p1", client=NoSsh(), ssh=fake_ssh(""))


def test_status_line_before_check():
    _pod_with_prefetch()
    text = status.render_text(status.build(NOW, Ledger().load(), None))
    assert "prefetch: model org/model (12 GB selected): requested - estimate 2 min" in text
    assert "moni-pod prefetch-status --pod p1" in text


def test_cli_prefetch_status(capsys):
    _pod_with_prefetch()
    args = cli.build_parser().parse_args(["prefetch-status", "--pod", "p1"])
    st = json.dumps({"state": "failed", "started": T0, "download_started": T0 + 3, "failed": T0 + 4,
                     "error": "401 Unauthorized"})
    assert cli.cmd_prefetch_status(args, client=PodClient(), ssh=fake_ssh(st)) == 0
    assert "failed - 401 Unauthorized" in capsys.readouterr().out
    args = cli.build_parser().parse_args(["prefetch-status", "--pod", "zzz"])
    assert cli.cmd_prefetch_status(args, client=PodClient(), ssh=fake_ssh("")) == 2


# ---- issue 12: several models ---------------------------------------------------------------------

SFX, MUSIC = "stabilityai/stable-audio-3-small-sfx", "stabilityai/stable-audio-3-medium"
TWO = {SFX: [("model.safetensors", 3 * GB), ("model_config.json", 1000), ("t5gemma-b-b-ul2/t.safetensors", 1 * GB),
             ("extra.ckpt", 5 * GB)],
       MUSIC: [("model.safetensors", 6 * GB), ("model_config.json", 1000), ("t5gemma-b-b-ul2/t.safetensors", 1 * GB)]}
INC = ["model.safetensors", "model_config.json", "t5gemma-b-b-ul2/*"]


def two_files(gated=()):
    return lambda repo: prefetch.ModelFiles(repo, list(TWO[repo]), repo in gated)


def test_quote_two_models_sizes_total_and_env():
    qt = q(spec(model=[SFX, MUSIC], model_include=INC, volume_gb=30), model_files=two_files(gated={MUSIC}))
    assert qt.ok, qt.problems
    pf = qt.prefetch
    a, b = pf["models"]
    assert (a["model"], a["selected_gb"], a["files"], a["repo_gb"]) == (SFX, 4.0, 3, 9.0)
    assert (b["model"], b["selected_gb"], b["files"]) == (MUSIC, 7.0, 3)
    assert pf["selected_gb"] == pytest.approx(11.0) and pf["files"] == 6 and pf["model"] == f"{SFX}, {MUSIC}"
    assert pf["download_sec_est"] == 110 and a["download_sec_est"] == 40 and b["download_sec_est"] == 70  # 0.1 GB/s
    assert pf["network_volume_month_usd"] == pytest.approx(0.77)
    assert a["dir"] == f"/workspace/models/{SFX}" and b["status_file"] == f"/workspace/models/{MUSIC}/.moni_pod_prefetch.json"
    # gated warning per model: only the gated one
    gated = [w for w in qt.warnings if "is gated" in w]
    assert len(gated) == 1 and MUSIC in gated[0]
    env = qt.body["env"]
    assert prefetch.MODEL_ENV not in env and prefetch.DIR_ENV not in env and prefetch.STATUS_ENV not in env
    assert env[prefetch.MODELS_ENV] == "\n".join(f"{r}|/workspace/models/{r}|/workspace/models/{r}/.moni_pod_prefetch.json"
                                                 for r in (SFX, MUSIC))
    assert env[prefetch.INCLUDE_ENV] == "\n".join(INC)  # shared include
    text = cli._render_quote(qt)
    assert "Models:     2" in text and f"  - {SFX} -> /workspace/models/{SFX}: 3 files, 4 GB of 9 GB" in text
    assert "Total:      6 files, 11 GB of 16 GB in the repos" in text and "(gated)" in text


def test_quote_two_models_disk_check_uses_total():
    qt = q(spec(model=[SFX, MUSIC], model_include=INC, volume_gb=10), model_files=two_files())  # 11 GB > 9.5
    assert not qt.ok and any("2 models need ~11.0 GB in total but the /workspace volume is 10 GB" in p
                             for p in qt.problems)
    each_fits = q(spec(model=[SFX], model_include=INC, volume_gb=10), model_files=two_files())
    assert each_fits.ok  # each model alone would fit; the total does not


def test_quote_two_models_one_unreadable_or_no_match():
    def partial(repo):
        if repo == MUSIC:
            raise OSError("404")
        return two_files()(repo)
    qt = q(spec(model=[SFX, MUSIC], model_include=INC), model_files=partial)
    assert any(f"cannot read model {MUSIC}" in p for p in qt.problems) and qt.prefetch is None
    qt = q(spec(model=[SFX, MUSIC], model_include=["extra.ckpt"]), model_files=two_files())
    assert any(f"matches no file in {MUSIC}" in p for p in qt.problems)


def test_bad_repo_id_refused():
    qt = q(spec(model=["org/ok", "x|y"]))
    assert not qt.ok and any("not a Hugging Face repo id: x|y" in p for p in qt.problems)


def test_cli_model_repeat_and_comma_list():
    p = cli.build_parser()
    base = ["quote", "--session", "s", "--gpu", "G"]
    assert cli._spec(p.parse_args(base + ["--model", "a/b", "--no-local-ssh-key"])).model == "a/b"  # 0.2.0 shape
    s = cli._spec(p.parse_args(base + ["--model", "a/b", "--model", "c/d,a/b", "--no-local-ssh-key"]))
    assert s.model == ["a/b", "c/d"]
    assert cli._spec(p.parse_args(base + ["--no-local-ssh-key"])).model is None


def test_single_model_env_format_unchanged():
    env = prefetch.env("org/m", ["*.json"], root="/workspace/models")
    assert env[prefetch.MODEL_ENV] == "org/m" and env[prefetch.DIR_ENV] == "/workspace/models/org/m"
    assert env[prefetch.STATUS_ENV] == "/workspace/models/org/m/.moni_pod_prefetch.json"
    assert prefetch.MODELS_ENV not in env


def test_execute_records_each_model_in_ledger():
    client = FakeClient()
    qt = q(spec(model=[SFX, MUSIC], model_include=INC, volume_gb=30), client=client, model_files=two_files())
    guard.mint("start", "sess-A", now=NOW)
    start.execute(qt, client=client, session_id="sess-A", now=NOW)
    pf = Ledger().get("pod-new-1").prefetch
    assert [m["model"] for m in pf["models"]] == [SFX, MUSIC]
    assert all(m["state"] == "requested" and m["status_file"].endswith(".moni_pod_prefetch.json") for m in pf["models"])
    assert pf["selected_gb"] == pytest.approx(11.0)


def _pod_with_two():
    rec = make_record(pod_id="p2", cost_per_hr=0.70, runs=[{"start": "2026-10-06T10:00:00Z"}],
                      deadline="2026-10-06T12:00:00Z")
    rec.running_disk_per_hr = 0.02
    rec.prefetch = {"model": f"{SFX}, {MUSIC}", "include": INC, "selected_gb": 11.0, "dir": "/workspace/models",
                    "status_file": None, "download_sec_est": 110, "download_usd_est": 0.02,
                    "requested_at": "2026-10-06T10:00:00Z", "state": "requested",
                    "models": [{"model": r, "selected_gb": g, "dir": f"/workspace/models/{r}",
                                "status_file": f"/workspace/models/{r}/.moni_pod_prefetch.json",
                                "download_sec_est": s, "download_usd_est": 0.01, "state": "requested"}
                               for r, g, s in ((SFX, 4.0, 40), (MUSIC, 7.0, 70))]}
    Ledger().upsert(rec)


def _two_status(a: dict | None, b: dict | None) -> str:
    return "".join((json.dumps(x) if x else "") + "\n" + prefetch.SEP + "\n" for x in (a, b))


def test_prefetch_status_two_models_one_timing_each():
    _pod_with_two()
    a_done = {"state": "done", "model": SFX, "started": T0, "download_started": T0 + 10, "finished": T0 + 70,
              "bytes": 4 * GB}
    b_dl = {"state": "downloading", "model": MUSIC, "started": T0 + 71, "download_started": T0 + 75}
    ssh = fake_ssh(_two_status(a_done, b_dl))
    pf = prefetch.check("p2", client=PodClient(), ssh=ssh)
    assert len(ssh.calls) == 1  # one SSH call for both status files
    assert all(f"/workspace/models/{r}/.moni_pod_prefetch.json" in ssh.calls[0][3] for r in (SFX, MUSIC))
    assert pf["state"] == "downloading" and pf["models"][0]["download_sec"] == 60
    assert len(timings.Timings().load()) == 1  # only the finished model so far
    assert "2 models (11 GB selected): downloading" in prefetch.summary_line(pf)
    b_done = {**b_dl, "state": "done", "finished": T0 + 195, "bytes": 7 * GB}
    pf = prefetch.check("p2", client=PodClient(), ssh=fake_ssh(_two_status(a_done, b_done)))
    prefetch.check("p2", client=PodClient(), ssh=fake_ssh(_two_status(a_done, b_done)))  # no duplicates
    items = timings.Timings().load()
    assert [(t.model, t.seconds, t.gb, t.phase) for t in items] == [(SFX, 60, 4, "download"),
                                                                    (MUSIC, 120, 7, "download")]
    assert pf["state"] == "done" and pf["download_sec"] == 180 and pf["gb"] == 11 and pf["models_done"] == 2
    line = status.render_text(status.build(NOW, Ledger().load(), None))
    assert "2 models (11 GB selected): done" in line and "total 3.0 min" in line


def test_prefetch_status_two_models_failed_and_missing():
    _pod_with_two()
    pf = prefetch.check("p2", client=PodClient(), ssh=fake_ssh(_two_status(None, None)))
    assert pf["note"] == "no status file yet"
    a_fail = {"state": "failed", "model": SFX, "started": T0, "download_started": T0 + 1, "failed": T0 + 2,
              "error": "401 Unauthorized"}
    b_done = {"state": "done", "model": MUSIC, "started": T0 + 3, "download_started": T0 + 5, "finished": T0 + 65,
              "bytes": 7 * GB}
    pf = prefetch.check("p2", client=PodClient(), ssh=fake_ssh(_two_status(a_fail, b_done)))
    assert pf["state"] == "failed" and "note" not in pf
    assert "401 Unauthorized" in prefetch.summary_line(pf)
    assert [t.model for t in timings.Timings().load()] == [MUSIC]


def test_aggregate_states():
    agg = prefetch.aggregate
    assert agg([{"state": "queued"}, {"state": "queued"}])["state"] == "queued"
    assert agg([{"state": "done"}, {"state": "installing"}])["state"] == "downloading"
    assert agg([{"state": "done"}, {"state": "done"}])["state"] == "done"
    assert agg([{"state": "done"}, {"state": "failed"}])["state"] == "failed"
    assert agg([{}, {}])["state"] == "requested"


# ---- timing CLI ------------------------------------------------------------------------------------

def test_timing_add_and_list(capsys):
    Ledger().upsert(make_record(pod_id="p9", hw_id="NVIDIA L4"))
    assert cli.main(["timing", "add", "--phase", "generate", "--seconds", "42", "--pod", "p9", "--workload",
                     "image-flux-dev-1024", "--results", "3", "--warm", "--note", "1024px 28 steps"]) == 0
    assert cli.main(["timing", "add", "--phase", "download", "--seconds", "10", "--gpu", "NVIDIA L4"]) == 2  # no gb
    assert cli.main(["timing", "add", "--phase", "generate", "--seconds", "5"]) == 2  # no gpu
    capsys.readouterr()
    assert cli.main(["timing", "list", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert len(items) == 1 and items[0]["gpu"] == "NVIDIA L4" and items[0]["warm"] is True
    assert set(items[0]) == {"phase", "seconds", "gpu", "workload", "model", "results", "warm", "gb", "mb", "pod_id",
                             "at", "note"}  # numbers and ids only - no prompt/output fields
