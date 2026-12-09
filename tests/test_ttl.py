import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from moni_pod import ttl


def test_original_argv_image_default():
    # runpod/pytorch: ENTRYPOINT nvidia_entrypoint.sh, CMD /start.sh
    img = (["/opt/nvidia/nvidia_entrypoint.sh"], ["/start.sh"])
    assert ttl.original_argv({"args": "", "entrypoint": None, "cmd": None}, img) == \
        ["/opt/nvidia/nvidia_entrypoint.sh", "/start.sh"]
    assert ttl.original_argv(None, ([], ["/start.sh"])) == ["/start.sh"]


def test_original_argv_template_args_override_cmd_keep_entrypoint():
    img = (["/opt/nvidia/nvidia_entrypoint.sh"], ["/start.sh"])
    assert ttl.original_argv({"args": "bash -c 'sleep 5'"}, img) == \
        ["/opt/nvidia/nvidia_entrypoint.sh", "bash", "-c", "sleep 5"]


def test_original_argv_template_entrypoint_drops_image_cmd():
    img = (["/ep"], ["/start.sh"])
    assert ttl.original_argv({"entrypoint": ["/my"], "cmd": None}, img) == ["/my"]
    assert ttl.original_argv({"entrypoint": ["/my"], "cmd": ["x"]}, img) == ["/my", "x"]


def test_wrap_structure():
    w = ttl.wrap(["/start.sh"], 600)
    assert w["entrypoint"][:2] == ["/bin/sh", "-c"] and w["entrypoint"][3] == "moni-pod-ttl"
    assert w["cmd"] == ["/start.sh"]
    assert w["env"] == {"MONI_POD_TTL_SEC": "600", "MONI_POD_TTL_SCRIPT": ttl.WATCHDOG}
    assert "terminate" not in w["env"]["MONI_POD_TTL_SCRIPT"]  # stop only
    with pytest.raises(ValueError):
        ttl.wrap(["/start.sh"], 0)


@pytest.mark.parametrize("pattern", ["curl", "wget", "python", "runpodctl", "RUNPOD_API_KEY", "action"])
def test_watchdog_command_line_dodges_pkill_f(pattern):
    """Issue 6: `pkill -f curl` matched the watchdog's command line (the script text) and killed it."""
    w = ttl.wrap(["/start.sh"], 600)
    cmdline = " ".join(w["entrypoint"])  # what /proc/<pid>/cmdline shows for the watchdog sh
    assert pattern not in cmdline
    assert w["entrypoint"] == ["/bin/sh", "-c", 'eval "$MONI_POD_TTL_SCRIPT"', "moni-pod-ttl"]


@pytest.mark.parametrize("argv", [[], ["/bin/bash"], ["bash"]])
def test_bare_shell_becomes_keep_alive(argv):
    assert ttl.wrap(argv, 60)["cmd"] == []


GIT_SH = (r"C:\Program Files\Git\usr\bin\sh.exe", r"C:\Program Files\Git\bin\sh.exe")
# Git's usr/bin/sh first: bin/sh.exe is a launcher that puts Git's own dirs ahead of PATH, so the real curl
# beat the fake one in CI and the test called the live RunPod API (401 with the dummy key).
SH = next((p for p in GIT_SH if os.path.exists(p)), None) or shutil.which("sh")


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_watchdog_runs_original_command_and_stops(tmp_path):
    """Run the real wrapper script with a fake runpodctl on PATH."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "stop.log"
    fake = bindir / "runpodctl"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{log.as_posix()}"\nexit 0\n', newline="\n")
    fake.chmod(0o755)
    out = tmp_path / "ran.txt"
    w = ttl.wrap(["sh", "-c", f'echo "orig:$0" > "{out.as_posix()}"; sleep 3', "x"], 1)
    env = dict(os.environ, **w["env"], RUNPOD_POD_ID="pod-fake", RUNPOD_API_KEY="k",
               MONI_POD_DEADLINE_FILE=(tmp_path / "deadline").as_posix(),
               # sh's own dir too: on Windows, Git's usr/bin (sleep, sh) is not always on PATH
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    proc = subprocess.run([SH, "-c", w["entrypoint"][2], w["entrypoint"][3], *w["cmd"]],
                          env=env, capture_output=True, text=True, timeout=30)
    deadline = time.time() + 10
    while time.time() < deadline and not log.exists():
        time.sleep(0.2)
    assert out.read_text().strip() == "orig:x"  # original command ran via exec "$@"
    assert log.read_text().strip() == "pod stop pod-fake"
    assert "TTL reached" in proc.stdout


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_ttl_stop_fires_while_slow_prefetch_still_runs(tmp_path):
    """Issue 8: the prefetch runs in its own background subshell after the watchdog; a download still running at
    the deadline neither delays nor blocks the stop, and the original command still runs."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "stop.log"
    fake = bindir / "runpodctl"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{log.as_posix()}"\nexit 0\n', newline="\n")
    fake.chmod(0o755)
    marker = tmp_path / "prefetch.txt"
    out = tmp_path / "ran.txt"
    slow_prefetch = f'echo started > "{marker.as_posix()}"; sleep 8; echo finished >> "{marker.as_posix()}"'
    w = ttl.wrap(["sh", "-c", f'echo "orig:$0" > "{out.as_posix()}"; sleep 3', "x"], 1)
    env = dict(os.environ, **w["env"], RUNPOD_POD_ID="pod-fake", RUNPOD_API_KEY="k",
               MONI_POD_PREFETCH_SCRIPT=slow_prefetch,
               MONI_POD_PREFETCH_LOG=(tmp_path / "prefetch.log").as_posix(),
               MONI_POD_DEADLINE_FILE=(tmp_path / "deadline").as_posix(),
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    t0 = time.time()
    proc = subprocess.run([SH, "-c", w["entrypoint"][2], w["entrypoint"][3], *w["cmd"]],
                          env=env, capture_output=True, text=True, timeout=30)
    deadline = time.time() + 10
    while time.time() < deadline and not log.exists():
        time.sleep(0.2)
    stopped_after = time.time() - t0
    assert log.read_text().strip() == "pod stop pod-fake"  # TTL stop fired
    assert out.read_text().strip() == "orig:x"  # original command ran via exec "$@"
    assert marker.read_text().strip() == "started"  # prefetch started and was still running at the stop
    assert stopped_after < 8, stopped_after
    assert "TTL reached" in proc.stdout


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_prefetch_script_writes_status(tmp_path):
    """Run the in-pod PREFETCH_SH + PREFETCH_PY for real, with a fake `uv` and a fake huggingface_hub."""
    import json
    import sys
    from moni_pod import prefetch
    bindir, lib = tmp_path / "bin", tmp_path / "lib" / "huggingface_hub"
    bindir.mkdir()
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text(
        "import os, json\n"
        "def snapshot_download(repo_id, allow_patterns=None, local_dir=None):\n"
        "    os.makedirs(os.path.join(local_dir, '.cache'), exist_ok=True)\n"
        "    open(os.path.join(local_dir, '.cache', 'x'), 'wb').write(b'0' * 50)\n"
        "    open(os.path.join(local_dir, 'w.safetensors'), 'wb').write(b'0' * 1000)\n"
        "    json.dump({'repo': repo_id, 'allow': allow_patterns, 'token': os.environ.get('HF_TOKEN')},\n"
        "              open(os.path.join(local_dir, 'call.json'), 'w'))\n")
    uv = bindir / "uv"  # drops `run --no-project ... python3`, runs this test's python with the rest
    uv.write_text('#!/bin/sh\nwhile [ "$1" != "python3" ]; do shift; done; shift\n'
                  f'exec "{Path(sys.executable).as_posix()}" "$@"\n', newline="\n")
    uv.chmod(0o755)
    pf_env = prefetch.env("org/m", ["*.safetensors", "*.json"], root=(tmp_path / "models").as_posix())
    env = dict(os.environ, **pf_env, PYTHONPATH=(tmp_path / "lib").as_posix(),
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    proc = subprocess.run([SH, "-c", 'eval "$MONI_POD_PREFETCH_SCRIPT"'], env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    st = json.loads((tmp_path / "models" / "org" / "m" / ".moni_pod_prefetch.json").read_text())
    assert st["state"] == "done" and st["model"] == "org/m"
    assert st["started"] <= st["download_started"] <= st["finished"]
    call = json.loads((tmp_path / "models" / "org" / "m" / "call.json").read_text())
    assert call == {"repo": "org/m", "allow": ["*.safetensors", "*.json"], "token": None}
    assert st["bytes"] >= 1000 and st["bytes"] < 1050 + 200  # .cache excluded (status file itself may count)


FAKE_HF = "hf_FAKEfakeFAKEfake0123456789"  # not a real token


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_prefetch_saves_hf_token_for_ssh_shells_never_prints_it(tmp_path):
    """Issue 15.1: with HF_TOKEN in the container env, the in-pod script writes it once to the login user's
    Hugging Face token file (where SSH shells' huggingface_hub / hf CLI look) - never to stdout, the log or the
    status JSON, and never over an existing token file."""
    import json
    import stat
    import sys
    from moni_pod import prefetch
    bindir, lib = _fake_hf(tmp_path)
    home = tmp_path / "root"
    home.mkdir()
    pf_env = prefetch.env("org/a", None, root=(tmp_path / "models").as_posix(), hf_secret="hf_read")
    pf_env["HF_TOKEN"] = FAKE_HF  # what RunPod substitutes for {{ RUNPOD_SECRET_hf_read }} at boot
    env = dict(os.environ, **pf_env, HOME=home.as_posix(), PYTHONPATH=lib.as_posix(),
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    env.pop("HF_HOME", None)
    proc = subprocess.run([SH, "-c", 'eval "$MONI_POD_PREFETCH_SCRIPT"'], env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    tf = home / ".cache" / "huggingface" / "token"
    assert tf.read_text() == FAKE_HF  # no newline: huggingface_hub strips it anyway
    if sys.platform != "win32":  # Git for Windows' sh cannot express POSIX modes
        assert stat.S_IMODE(tf.stat().st_mode) == 0o600
    assert "token saved for SSH shells" in proc.stdout
    st = (tmp_path / "models" / "org" / "a" / ".moni_pod_prefetch.json").read_text()
    for text in (proc.stdout, proc.stderr, st):
        assert FAKE_HF not in text
    assert json.loads(st)["state"] == "done"
    # a second run (e.g. after a restart) or a token the user put there by hand is never overwritten
    tf.write_text("user-own-token")
    proc = subprocess.run([SH, "-c", 'eval "$MONI_POD_PREFETCH_SCRIPT"'], env=env, capture_output=True, text=True,
                          timeout=60)
    assert tf.read_text() == "user-own-token" and "left as is" in proc.stdout and FAKE_HF not in proc.stdout


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_prefetch_without_token_writes_no_token_file(tmp_path):
    from moni_pod import prefetch
    bindir, lib = _fake_hf(tmp_path)
    home = tmp_path / "root"
    home.mkdir()
    env = dict(os.environ, **prefetch.env("org/a", None, root=(tmp_path / "models").as_posix()),
               HOME=home.as_posix(), PYTHONPATH=lib.as_posix(),
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    env.pop("HF_TOKEN", None)
    proc = subprocess.run([SH, "-c", 'eval "$MONI_POD_PREFETCH_SCRIPT"'], env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (home / ".cache" / "huggingface" / "token").exists()


def test_hf_token_never_in_script_text_or_command_lines():
    from moni_pod import prefetch
    # the token reaches the file through the shell builtin printf from the env, never as a literal or an argv of
    # an external program (echo/tee/cat would also be builtins or read stdin, but none is used for it)
    assert "printf '%s' \"$HF_TOKEN\" >" in prefetch.PREFETCH_SH
    assert "echo \"$HF_TOKEN" not in prefetch.PREFETCH_SH and "login(" not in prefetch.PREFETCH_SH


def _fake_hf(tmp_path, slow_repo_suffix=None, slow_sec=0):
    """Fake `uv` (runs this test's python) and fake huggingface_hub; a repo ending in `slow_repo_suffix` sleeps."""
    import sys
    bindir, lib = tmp_path / "bin", tmp_path / "lib" / "huggingface_hub"
    bindir.mkdir()
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text(
        "import os, json, time\n"
        "def snapshot_download(repo_id, allow_patterns=None, local_dir=None):\n"
        f"    if {slow_repo_suffix!r} and repo_id.endswith({slow_repo_suffix!r}):\n"
        f"        time.sleep({slow_sec})\n"
        "    open(os.path.join(local_dir, 'w.safetensors'), 'wb').write(b'0' * (1000 if 'a' in repo_id else 3000))\n"
        "    json.dump({'repo': repo_id, 'allow': allow_patterns, 't': time.time()},\n"
        "              open(os.path.join(local_dir, 'call.json'), 'w'))\n")
    uv = bindir / "uv"
    uv.write_text('#!/bin/sh\nwhile [ "$1" != "python3" ]; do shift; done; shift\n'
                  f'exec "{Path(sys.executable).as_posix()}" "$@"\n', newline="\n")
    uv.chmod(0o755)
    return bindir, tmp_path / "lib"


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_prefetch_script_two_models_sequential_status_each(tmp_path):
    """Issue 12: the in-pod script downloads both models one after another, each with its own status JSON."""
    import json
    from moni_pod import prefetch
    bindir, lib = _fake_hf(tmp_path)
    root = (tmp_path / "models").as_posix()
    pf_env = prefetch.env(["org/a", "org/b2"], ["*.safetensors"], root=root)
    env = dict(os.environ, **pf_env, PYTHONPATH=lib.as_posix(),
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    proc = subprocess.run([SH, "-c", 'eval "$MONI_POD_PREFETCH_SCRIPT"'], env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    sts = {r: json.loads((tmp_path / "models" / "org" / r / ".moni_pod_prefetch.json").read_text()) for r in ("a", "b2")}
    calls = {r: json.loads((tmp_path / "models" / "org" / r / "call.json").read_text()) for r in ("a", "b2")}
    assert sts["a"]["state"] == sts["b2"]["state"] == "done"
    assert sts["a"]["model"] == "org/a" and sts["b2"]["model"] == "org/b2"
    assert calls["a"]["allow"] == calls["b2"]["allow"] == ["*.safetensors"]  # shared include
    assert sts["a"]["finished"] <= sts["b2"]["download_started"]  # sequential: b2 starts after a is finished
    assert calls["a"]["t"] <= calls["b2"]["t"]
    assert 1000 <= sts["a"]["bytes"] < 1500 and 3000 <= sts["b2"]["bytes"] < 3500  # each its own directory


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_prefetch_script_first_model_fails_second_still_runs(tmp_path):
    import json
    from moni_pod import prefetch
    bindir, lib = _fake_hf(tmp_path)
    (lib / "huggingface_hub" / "__init__.py").write_text(
        "import os\n"
        "def snapshot_download(repo_id, allow_patterns=None, local_dir=None):\n"
        "    if repo_id == 'org/a': raise RuntimeError('401 Unauthorized')\n"
        "    open(os.path.join(local_dir, 'w.bin'), 'wb').write(b'0' * 10)\n")
    pf_env = prefetch.env(["org/a", "org/b"], None, root=(tmp_path / "models").as_posix())
    env = dict(os.environ, **pf_env, PYTHONPATH=lib.as_posix(),
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    proc = subprocess.run([SH, "-c", 'eval "$MONI_POD_PREFETCH_SCRIPT"'], env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 1
    a = json.loads((tmp_path / "models" / "org" / "a" / ".moni_pod_prefetch.json").read_text())
    b = json.loads((tmp_path / "models" / "org" / "b" / ".moni_pod_prefetch.json").read_text())
    assert a["state"] == "failed" and "401" in a["error"] and b["state"] == "done"


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_ttl_stop_fires_while_second_model_downloads(tmp_path):
    """Issue 12: with two models, the TTL stop fires on time while the second (slow) download is still running."""
    import json
    from moni_pod import prefetch
    bindir, lib = _fake_hf(tmp_path, slow_repo_suffix="slow", slow_sec=10)
    log = tmp_path / "stop.log"
    fake = bindir / "runpodctl"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{log.as_posix()}"\nexit 0\n', newline="\n")
    fake.chmod(0o755)
    models = tmp_path / "models"
    pf_env = prefetch.env(["org/a", "org/slow"], None, root=models.as_posix())
    w = ttl.wrap(["sleep", "4"], 3)
    env = dict(os.environ, **w["env"], **pf_env, RUNPOD_POD_ID="pod-fake", RUNPOD_API_KEY="k",
               PYTHONPATH=lib.as_posix(),
               MONI_POD_PREFETCH_LOG=(tmp_path / "prefetch.log").as_posix(),
               MONI_POD_DEADLINE_FILE=(tmp_path / "deadline").as_posix(),
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    t0 = time.time()
    out_file = tmp_path / "out.txt"
    with open(out_file, "w") as out:
        subprocess.run([SH, "-c", w["entrypoint"][2], w["entrypoint"][3], *w["cmd"]], env=env,
                       stdout=out, stderr=subprocess.STDOUT, timeout=30)
    deadline = time.time() + 15
    while time.time() < deadline and not log.exists():
        time.sleep(0.2)
    stopped_after = time.time() - t0
    assert log.exists(), out_file.read_text()
    a = json.loads((models / "org" / "a" / ".moni_pod_prefetch.json").read_text())
    b = json.loads((models / "org" / "slow" / ".moni_pod_prefetch.json").read_text())
    assert log.read_text().strip() == "pod stop pod-fake"
    assert a["state"] == "done"
    assert b["state"] in ("installing", "downloading"), b  # second download still running at the stop
    assert stopped_after < 10, stopped_after


def test_prefetch_does_not_change_the_watchdog_command_line():
    """Issue 6 still holds with a prefetch: the script texts live in env vars, not on any command line."""
    from moni_pod import prefetch
    w = ttl.wrap(["/start.sh"], 600)
    assert w["entrypoint"] == ["/bin/sh", "-c", 'eval "$MONI_POD_TTL_SCRIPT"', "moni-pod-ttl"]
    assert 'eval "$MONI_POD_PREFETCH_SCRIPT"' in ttl.WATCHDOG  # started by eval, text stays in the env
    env = prefetch.env("org/m", ["*.json"], hf_secret="s")
    for k in (prefetch.SCRIPT_ENV, prefetch.PY_ENV):
        assert k in env
    # the in-pod python reads its code from the env too, so `pkill -f` patterns on its command line see only
    # `python3 -c "import os; exec(os.environ[...])"`, never the token or the repo script
    assert "exec(os.environ[\"MONI_POD_PREFETCH_PY\"])" in prefetch.PREFETCH_SH
    assert "{{ RUNPOD_SECRET_s }}" not in prefetch.PREFETCH_SH + prefetch.PREFETCH_PY


def test_wrap_methods_env():
    assert ttl.wrap(["/start.sh"], 60, ["curl"])["env"]["MONI_POD_TTL_METHODS"] == "curl"
    assert "MONI_POD_TTL_METHODS" not in ttl.wrap(["/start.sh"], 60)["env"]
    with pytest.raises(ValueError):
        ttl.wrap(["/start.sh"], 60, ["rm"])


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_watchdog_methods_restrict_path(tmp_path):
    """With MONI_POD_TTL_METHODS=curl, runpodctl (present) must not be used; curl gets a User-Agent."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    for name in ("runpodctl", "curl"):
        f = bindir / name
        f.write_text(f'#!/bin/sh\necho "{name} $@" >> "{log.as_posix()}"\nexit 0\n', newline="\n")
        f.chmod(0o755)
    w = ttl.wrap([], 1, ["curl"])
    env = dict(os.environ, RUNPOD_POD_ID="pod-fake", RUNPOD_API_KEY="k", **w["env"],
               MONI_POD_DEADLINE_FILE=(tmp_path / "deadline").as_posix(),
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    # Original command outlives the 1 s TTL but ends by itself: with no command the wrapper runs
    # `sleep infinity`, which on Windows survives killing sh and was left running after every test run.
    # Output goes to a file: a pipe stays open while any child holds it.
    out_file = tmp_path / "out.txt"
    with open(out_file, "w") as out:
        subprocess.run([SH, "-c", w["entrypoint"][2], w["entrypoint"][3], "sleep", "4"], env=env,
                       stdout=out, stderr=subprocess.STDOUT, timeout=30)
    deadline = time.time() + 10
    while time.time() < deadline and not log.exists():
        time.sleep(0.2)
    assert log.exists(), f"no stop call logged; sh={SH}\n{out_file.read_text()}"
    calls = log.read_text()
    assert calls.startswith("curl ") and "runpodctl" not in calls
    assert "-A moni-pod-ttl" in calls and "https://api.runpod.io/v2/pods/pod-fake/action" in calls


def test_extend_command_validation():
    assert "/tmp/moni_pod_deadline" in ttl.extend_command(600)
    with pytest.raises(ValueError):
        ttl.extend_command(0)


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_deadline_file_extension_delays_stop(tmp_path):
    """TTL 2 s, extended by 4 s via extend_command → stop no earlier than ~6 s after start."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    f = bindir / "runpodctl"
    f.write_text(f'#!/bin/sh\necho "$@" >> "{log.as_posix()}"\nexit 0\n', newline="\n")
    f.chmod(0o755)
    dl = (tmp_path / "deadline").as_posix()
    w = ttl.wrap([], 2)
    env = dict(os.environ, RUNPOD_POD_ID="pod-fake", RUNPOD_API_KEY="k", **w["env"], MONI_POD_DEADLINE_FILE=dl,
               PATH=os.pathsep.join([bindir.as_posix(), os.path.dirname(SH), os.environ["PATH"]]))
    t0 = time.time()
    # a finite original command, not `sleep infinity` (see test_watchdog_methods_restrict_path)
    proc = subprocess.Popen([SH, "-c", w["entrypoint"][2], w["entrypoint"][3], "sleep", "10"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not os.path.exists(tmp_path / "deadline"):
        time.sleep(0.05)
    before = int((tmp_path / "deadline").read_text())
    out = subprocess.run([SH, "-c", ttl.extend_command(4, dl)], env=env, capture_output=True, text=True)
    assert int(out.stdout.strip()) == before + 4
    while time.time() - t0 < 20 and not log.exists():
        time.sleep(0.2)
    elapsed = time.time() - t0
    proc.kill()
    assert log.exists() and elapsed >= 5.0, elapsed


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_extend_without_deadline_file_fails(tmp_path):
    out = subprocess.run([SH, "-c", ttl.extend_command(60, (tmp_path / "nope").as_posix())],
                         capture_output=True, text=True)
    assert out.returncode == 3
