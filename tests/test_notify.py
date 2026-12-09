import json

import pytest

from moni_pod import cli, notify, status
from moni_pod.ledger import EXITED, Ledger, parse_iso
from moni_pod.settings import Settings
from tests.conftest import make_record

NOW = parse_iso("2026-10-08T12:00:00Z")


def seed():
    led = Ledger()
    led.upsert(make_record(pod_id="r1", name="runner", cost_per_hr=0.12, running_disk_per_hr=0.007,
                           runs=[{"start": "2026-10-08T11:30:00Z"}], deadline="2026-10-08T12:45:00Z"))
    led.upsert(make_record(pod_id="s1", name="old-stopped", status=EXITED, volume_gb=20, deadline=None,
                           runs=[{"start": "2026-10-06T10:00:00Z", "stop": "2026-10-06T12:00:00Z"}]))  # 48 h
    led.upsert(make_record(pod_id="s2", name="new-stopped", status=EXITED, volume_gb=20, deadline=None,
                           runs=[{"start": "2026-10-08T09:00:00Z", "stop": "2026-10-08T10:00:00Z"}]))  # 2 h
    led.upsert(make_record(pod_id="s3", name="no-volume", status=EXITED, volume_gb=0, deadline=None,
                           runs=[{"start": "2026-10-08T09:00:00Z", "stop": "2026-10-08T10:00:00Z"}]))
    led.upsert(make_record(pod_id="c1", name="closed", status="TERMINATED", closed=True))
    return led


def test_summarize_hand_values():
    lines = notify.summarize(seed(), NOW, Settings())
    texts = [x.text for x in lines]
    assert texts[0].startswith("runner: RUNNING $0.127/h, stops itself in 45 min")
    # 20 GB stopped: 0.0054795 $/h → $0.132/day; 48 h → $0.263
    assert texts[1] == ("!! old-stopped: stopped 2d 0h, 20 GB disk still billing $0.132/day ($0.263 so far) - "
                        "copy results off, then delete with /moni-pod:gpu-stop")
    assert texts[2].startswith("new-stopped: stopped 2h 0m") and "$0.011 so far" in texts[2]
    assert not any("no-volume" in t or "closed" in t for t in texts)
    assert notify.summarize(seed(), NOW, Settings(stale_stopped_hours=72))[1].stale is False


def test_session_start_message_for_user_and_claude():
    seed()
    out = notify.session_start({"source": "startup"}, now=NOW, settings=Settings())
    assert out["systemMessage"].startswith("moni_pod: 1 pod(s) running, 2 stopped pod(s) still billing disk")
    assert "/moni-pod:gpu-status" in out["systemMessage"]
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart" and "Never stop, delete or start" in ctx
    assert notify.ssh_hint() in ctx and "moni-pod status --json" in ctx  # issue 1
    assert notify.TOOLS_CONTEXT in ctx


def test_session_start_points_to_estimate_timing_and_prefetch():
    for kw in ({}, {"seed": True}):
        if kw:
            seed()
        ctx = notify.session_start({}, now=NOW, settings=Settings())["hookSpecificOutput"]["additionalContext"]
        for s in ("moni-pod:gpu-estimate", "moni-pod:gpu-timing", "moni-pod prefetch-status --pod <id>",
                  "cost per result"):
            assert s in ctx, (kw, s)
    assert len(notify.LOOKUP_CONTEXT) < 800  # stays short


def test_session_start_quiet_for_user_when_nothing_bills():
    out = notify.session_start({}, now=NOW, settings=Settings())
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "systemMessage" not in out and ctx == notify.LOOKUP_CONTEXT + " " + notify.ssh_hint()


def test_session_end_notifies_and_records(isolated_home):
    seed()
    sent = []
    r = notify.session_end({"session_id": "s", "reason": "other"}, now=NOW, settings=Settings(),
                           notifier=lambda t, b: sent.append((t, b)) or True)
    assert r == {"notified": True}
    assert sent[0][0] == "moni_pod: GPU still running" and "runner" in sent[0][1]
    rec = json.loads((isolated_home / "last_session_end.json").read_text())
    assert rec["reason"] == "other" and "runner" in rec["message"]


def test_session_end_nothing_to_say():
    called = []
    assert notify.session_end({}, now=NOW, settings=Settings(), notifier=lambda *a: called.append(a)) is None
    assert called == []


# ---- issue 6: a pod that stopped itself at its TTL kept showing as RUNNING ------------------------------

LATER = parse_iso("2026-10-09T01:00:00Z")  # 13 h after NOW; runner's deadline (12:45) long passed


class FakeClient:
    def __init__(self, pods=None, boom=None):
        self.pods, self.boom, self.calls = pods or [], boom, []

    def list_pods(self):
        self.calls.append("list")
        if self.boom:
            raise self.boom
        return self.pods

    def pod_system_log(self, pid, read_seconds=5.0):
        self.calls.append(("log", read_seconds))
        return [{"ts": "2026-10-08T12:45:10Z", "line": "stop container abc"}]


def only_runner():
    led = Ledger()
    led.upsert(make_record(pod_id="r1", name="runner", cost_per_hr=1.09, running_disk_per_hr=0.0, volume_gb=0,
                           runs=[{"start": "2026-10-08T10:45:00Z"}], deadline="2026-10-08T12:45:00Z"))
    return led


def test_unverified_past_deadline_caps_estimate_and_says_so():
    only_runner()
    out = notify.session_start({}, now=LATER, settings=Settings())  # no API key in tests
    msg = out["systemMessage"]
    assert msg.startswith("moni_pod: 1 pod(s) past auto-stop, not verified")
    assert "RUNNING" not in msg and "probably stopped" in msg
    assert "~$2.18 up to then" in msg  # 2 h x $1.09, not 14.25 h x $1.09 = $15.53
    assert "(RunPod not checked (no API key) - ledger only)" in msg


def test_sync_records_ttl_stop_before_showing():
    only_runner()
    fake = FakeClient(pods=[{"id": "r1", "status": "EXITED"}])
    out = notify.session_start({}, now=LATER, settings=Settings(), client_factory=lambda: fake)
    rec = Ledger().get("r1")
    assert rec.status == EXITED and rec.runs[-1].stop.startswith("2026-10-08T12:45:10")  # from the system log
    assert ("log", notify.SYNC_LOG_READ_SEC) in fake.calls
    # stopped with no volume bills nothing -> nothing to show to the user, only the lookup hint for Claude
    assert "systemMessage" not in out


def test_sync_pod_gone_is_terminated():
    only_runner()
    notify.session_start({}, now=LATER, settings=Settings(), client_factory=lambda: FakeClient(pods=[]))
    assert Ledger().get("r1").status == "TERMINATED"


def test_verified_running_past_deadline_is_a_loud_warning():
    only_runner()
    fake = FakeClient(pods=[{"id": "r1", "status": "RUNNING"}])
    out = notify.session_start({}, now=LATER, settings=Settings(), client_factory=lambda: fake)
    msg = out["systemMessage"]
    assert "!! runner: still RUNNING 735 min past its auto-stop time (TTL stop failed?)" in msg
    assert "~$15.53 so far" in msg and "(checked with RunPod)" in msg


def test_sync_failure_falls_back_to_ledger():
    only_runner()
    fake = FakeClient(boom=OSError("offline"))
    out = notify.session_start({}, now=LATER, settings=Settings(), client_factory=lambda: fake)
    assert "RunPod not reachable (OSError) - ledger only" in out["systemMessage"]
    assert "probably stopped" in out["systemMessage"]


def test_no_network_when_nothing_is_open():
    called = []
    notify.session_start({}, now=LATER, settings=Settings(), client_factory=lambda: called.append(1))
    Ledger().upsert(make_record(pod_id="t1", status="TERMINATED", closed=False))  # synced, not settled yet
    notify.session_start({}, now=LATER, settings=Settings(), client_factory=lambda: called.append(1))
    assert called == []


def test_statusline_does_not_bill_past_deadline():
    only_runner()
    assert notify.statusline(now=LATER) == "moni_pod: 1 past auto-stop (unverified)"


REAL_DESKTOP_NOTIFY = notify.desktop_notify  # captured at import, before the conftest guard patches it


def test_desktop_notify_windows_toast_sync(monkeypatch):
    import subprocess
    calls = []

    def run(*a, **k):
        calls.append((a, k))
        return subprocess.CompletedProcess(a, 0)
    monkeypatch.setattr(notify.sys, "platform", "win32")
    assert REAL_DESKTOP_NOTIFY("T", "B", run=run)
    args, kw = calls[0]
    assert args[0][0] == "powershell" and "ToastNotificationManager" in args[0][-1]
    assert kw["timeout"] <= 4.5  # fits the 5 s SessionEnd hook timeout
    assert kw["env"]["MONI_NOTIFY_BODY"] == "B"  # text passed via env, not on the command line


def test_desktop_notify_failure_is_swallowed(monkeypatch):
    def boom(*a, **k):
        raise OSError("no powershell")
    monkeypatch.setattr(notify.sys, "platform", "win32")
    assert REAL_DESKTOP_NOTIFY("T", "B", run=boom) is False


def test_statusline(monkeypatch):
    assert notify.statusline(now=NOW) == ""
    seed()
    line = notify.statusline(now=NOW)
    assert line.startswith("moni_pod: GPU 1 on $0.13/h, next stop 45m | 2 stopped $0.26/day (1 old!)")


def test_hook_cli_session_events(monkeypatch, capsys):
    import io
    seed()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"source": "startup"})))
    assert cli.main(["hook", "session-start"]) == 0
    assert "systemMessage" in json.loads(capsys.readouterr().out)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"reason": "other"})))
    assert cli.main(["hook", "session-end"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "" and "moni_pod:" in captured.err


def test_tests_cannot_reach_real_notifications():
    seed()
    calls = []
    import subprocess
    orig = subprocess.run
    try:
        subprocess.run = lambda *a, **k: calls.append(a) or orig(["cmd", "/c", "exit", "0"])
        notify.session_end({"reason": "other"}, now=NOW, settings=Settings())  # uses the patched notifier
    finally:
        subprocess.run = orig
    assert calls == []
