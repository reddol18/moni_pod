"""`moni-pod timing import file.jsonl` (dogfood issues 9 and 10): numbers and ids only, all or nothing."""

import json

import pytest

from moni_pod import assumptions as A
from moni_pod import cli, timings
from moni_pod.ledger import Ledger
from tests.conftest import make_record

A40 = "NVIDIA A40"


def write(tmp_path, lines, name="t.jsonl"):
    p = tmp_path / name
    p.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return str(p)


def run(argv, capsys):
    rc = cli.main(argv)
    return rc, capsys.readouterr().out


def test_import_with_options_and_counts(tmp_path, capsys):
    f = write(tmp_path, [
        "# cold first, then warm",
        {"phase": "startup", "seconds": 95.5},
        {"phase": "generate", "seconds": 41.0, "warm": False, "note": "1024px 28 steps"},
        {"phase": "generate", "seconds": 84.0, "results": 2, "warm": True},
        "",
        {"phase": "download", "seconds": 300, "gb": 33.75, "model": "black-forest-labs/FLUX.1-dev"},
    ])
    rc, out = run(["timing", "import", f, "--gpu", A40, "--workload", "image-flux-dev-1024"], capsys)
    assert rc == 0
    assert "IMPORTED 4 timing(s): 1 download, 1 generate cold, 1 generate warm, 1 startup" in out
    items = timings.Timings().load()
    assert len(items) == 4 and {t.gpu for t in items} == {A40}
    gen = [t for t in items if t.phase == "generate"]
    assert {t.workload for t in gen} == {"image-flux-dev-1024"}
    # estimate now sees a measured warm figure: 84 s / 2 = 42 s per image on the A40
    s = A.sec_per_result(A.BUILTIN["image-flux-dev-1024"], A40, items)
    assert s.tag == "measured" and s.value == pytest.approx(42)
    assert A.startup(A.BUILTIN["image-flux-dev-1024"], items).value == 95.5


def test_import_fills_gpu_from_pod(tmp_path, capsys):
    Ledger().upsert(make_record(pod_id="pod-9", hw_id=A40))
    f = write(tmp_path, [{"phase": "generate", "seconds": 12, "workload": "music-musicgen-large", "warm": True},
                        {"phase": "generate", "seconds": 30, "workload": "music-musicgen-large",
                         "gpu": "NVIDIA L4"}])  # a line's own gpu wins
    rc, out = run(["timing", "import", f, "--pod", "pod-9"], capsys)
    assert rc == 0
    items = timings.Timings().load()
    assert [t.gpu for t in items] == [A40, "NVIDIA L4"] and {t.pod_id for t in items} == {"pod-9"}
    rc, out = run(["timing", "import", f, "--pod", "nope"], capsys)
    assert rc == 2 and "not in the moni_pod ledger" in out


@pytest.mark.parametrize("bad,why", [
    ({"phase": "generate", "seconds": 5, "prompt": "a knight on a horse"}, "fields not allowed: prompt"),
    ({"phase": "generate", "seconds": 5, "output": "/workspace/out.png"}, "fields not allowed: output"),
    ({"phase": "generate", "seconds": "5"}, "wrong type for seconds"),
    ({"phase": "generate", "seconds": 5, "warm": "yes"}, "wrong type for warm"),
    ({"phase": "generate", "seconds": 5, "results": True}, "wrong type for results"),
    ({"phase": "generate", "seconds": 5, "note": "x" * 121}, "note longer than 120"),
    ({"seconds": 5}, "needs phase and seconds"),
    ({"phase": "render", "seconds": 5}, "phase must be one of"),
    ({"phase": "generate", "seconds": 0}, "seconds must be positive"),
    ({"phase": "download", "seconds": 5}, "needs its size"),
    ("not json", "not JSON"),
    ("[1, 2]", "not a JSON object"),
])
def test_bad_line_refuses_the_whole_file(tmp_path, capsys, bad, why):
    f = write(tmp_path, [{"phase": "generate", "seconds": 5}, bad])
    rc, out = run(["timing", "import", f, "--gpu", A40, "--workload", "w"], capsys)
    assert rc == 2 and "NOT IMPORTED: 1 line(s) refused, nothing recorded (1 line(s) were valid)" in out
    assert "line 2:" in out and why in out
    assert timings.Timings().load() == []  # all or nothing
    assert "a knight" not in out  # the refused content is not echoed back


def test_no_gpu_and_empty_file(tmp_path, capsys):
    f = write(tmp_path, [{"phase": "generate", "seconds": 5, "workload": "w"}])
    rc, out = run(["timing", "import", f], capsys)
    assert rc == 2 and "no gpu" in out
    rc, out = run(["timing", "import", write(tmp_path, ["# nothing"], "e.jsonl"), "--gpu", A40], capsys)
    assert rc == 2 and "no timing lines" in out
    rc, out = run(["timing", "import", str(tmp_path / "missing.jsonl"), "--gpu", A40], capsys)
    assert rc == 2 and "cannot read" in out


def test_import_accepts_utf8_bom(tmp_path, capsys):
    p = tmp_path / "bom.jsonl"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps({"phase": "startup", "seconds": 3, "workload": "w"}).encode() + b"\n")
    rc, out = run(["timing", "import", str(p), "--gpu", A40], capsys)
    assert rc == 0 and "IMPORTED 1" in out


def test_unknown_workload_warns_with_closest_ids_but_records(tmp_path, capsys):
    rc, out = run(["timing", "add", "--phase", "generate", "--seconds", "3", "--gpu", A40,
                   "--workload", "sfx-stable-audio-3-smal"], capsys)
    assert rc == 0 and "WARNING: workload 'sfx-stable-audio-3-smal' is not a known workload" in out
    assert "closest: sfx-stable-audio-3-small" in out and "RECORDED generate" in out
    f = write(tmp_path, [{"phase": "generate", "seconds": 5, "workload": "music-stable-audio3-medium"},
                         {"phase": "generate", "seconds": 5, "workload": "music-stable-audio-3-small"}])
    rc, out = run(["timing", "import", f, "--gpu", A40], capsys)
    assert rc == 0 and "IMPORTED 2" in out
    assert "'music-stable-audio3-medium' is not a known workload" in out and "music-stable-audio-3-medium" in out
    assert "'music-stable-audio-3-small' is not" not in out  # a known id is not warned about
    assert len(timings.Timings().load()) == 3


def test_known_workload_has_no_warning_and_download_has_no_workload(capsys):
    rc, out = run(["timing", "add", "--phase", "generate", "--seconds", "3", "--gpu", A40,
                   "--workload", "music-stable-audio-3-medium", "--strict"], capsys)
    assert rc == 0 and "WARNING" not in out
    rc, out = run(["timing", "add", "--phase", "download", "--seconds", "30", "--gb", "3.49", "--gpu", A40,
                   "--model", "stabilityai/stable-audio-3-small-music", "--strict"], capsys)
    assert rc == 0 and "WARNING" not in out and len(timings.Timings().load()) == 2


def test_user_workloads_file_counts_as_known(capsys):
    from moni_pod import config
    config.home_dir().mkdir(parents=True, exist_ok=True)
    (config.home_dir() / "workloads.json").write_text(json.dumps({"workloads": [{"id": "my-own"}]}), encoding="utf-8")
    rc, out = run(["timing", "add", "--phase", "startup", "--seconds", "9", "--gpu", A40, "--workload", "my-own",
                   "--strict"], capsys)
    assert rc == 0 and "WARNING" not in out


def test_strict_refuses_unknown_workload(tmp_path, capsys):
    rc, out = run(["timing", "add", "--phase", "generate", "--seconds", "3", "--gpu", A40,
                   "--workload", "sfx-stable-audio-3-smal", "--strict"], capsys)
    assert rc == 2 and "NOT RECORDED: workload 'sfx-stable-audio-3-smal'" in out and "sfx-stable-audio-3-small" in out
    f = write(tmp_path, [{"phase": "generate", "seconds": 5, "workload": "music-stable-audio-3-small"},
                         {"phase": "generate", "seconds": 5}])
    rc, out = run(["timing", "import", f, "--gpu", A40, "--workload", "nothing-like-it", "--strict"], capsys)
    assert rc == 2 and "NOT IMPORTED: nothing recorded (--strict)" in out and "closest" not in out
    assert timings.Timings().load() == []  # all or nothing


def test_only_timing_fields_are_importable():
    allowed = set(timings.IMPORT_FIELDS)
    assert allowed == {"phase", "seconds", "results", "warm", "workload", "gpu", "gb", "mb", "model", "note"}
    assert allowed <= set(timings.Timing.__dataclass_fields__)


# ---- retrieve phase (issue 18, ADR-0013) -------------------------------------------------

def test_import_retrieve_lines_dogfood10_file(capsys):
    """The checked-in dogfood #10 file imports as-is and estimate then uses it as measured."""
    from pathlib import Path
    f = Path(__file__).resolve().parents[1] / "docs" / "reports" / "2026-12-10-dogfood-10-retrieve.jsonl"
    rc, out = run(["timing", "import", str(f), "--strict"], capsys)
    assert rc == 0 and "IMPORTED 2 timing(s): 2 retrieve" in out and "WARNING" not in out
    items = timings.Timings().load()
    assert {t.gpu for t in items} == {A40, "NVIDIA L40S"} and all(t.mb == 56 and t.results == 37 for t in items)
    speed = A.retrieve_speed(items)
    assert speed.tag == "measured" and speed.value == pytest.approx((56 / 105 + 56 / 100.6) / 2)
    size = A.output_mb(A.BUILTIN["image-flux2-klein-4b-1024"], items)
    assert size.tag == "measured" and size.value == pytest.approx(56 / 37)


def test_timing_add_retrieve_with_mb(capsys):
    rc, out = run(["timing", "add", "--phase", "retrieve", "--seconds", "105", "--mb", "56", "--results", "37",
                   "--gpu", A40, "--workload", "image-flux2-klein-4b-1024", "--strict"], capsys)
    assert rc == 0 and "RECORDED retrieve 105 s" in out
    t = timings.Timings().load()[0]
    assert t.phase == "retrieve" and t.mb == 56 and t.results == 37
    rc, out = run(["timing", "list"], capsys)
    assert "retrieve" in out and "56 MB x37" in out
    rc, out = run(["timing", "add", "--phase", "retrieve", "--seconds", "5", "--gpu", A40], capsys)
    assert rc == 2 and "needs its size (mb)" in out  # a retrieve without its size is useless for MB/s


@pytest.mark.parametrize("bad,why", [
    ({"phase": "retrieve", "seconds": 5}, "needs its size (mb)"),
    ({"phase": "retrieve", "seconds": 5, "mb": "56"}, "wrong type for mb"),
    ({"phase": "retrieve", "seconds": 5, "mb": True}, "wrong type for mb"),
    ({"phase": "retrieve", "seconds": 5, "mb": -1}, "mb must be positive"),
    ({"phase": "retrieve", "seconds": 5, "mb": 3, "path": "/workspace/out.zip"}, "fields not allowed: path"),
])
def test_bad_retrieve_line_refuses_the_file(tmp_path, capsys, bad, why):
    f = write(tmp_path, [{"phase": "retrieve", "seconds": 5, "mb": 3}, bad])
    rc, out = run(["timing", "import", f, "--gpu", A40], capsys)
    assert rc == 2 and "line 2:" in out and why in out
    assert timings.Timings().load() == []


def test_retrieve_without_workload_counts_for_speed_only(tmp_path, capsys):
    f = write(tmp_path, [{"phase": "retrieve", "seconds": 20, "mb": 10, "results": 4}])
    rc, out = run(["timing", "import", f, "--gpu", A40], capsys)
    assert rc == 0
    items = timings.Timings().load()
    assert A.retrieve_speed(items).value == pytest.approx(0.5)
    assert A.output_mb(A.BUILTIN["image-flux2-klein-4b-1024"], items).tag == "assumed"  # no workload: not its size
