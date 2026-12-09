"""Issue 11: the --hf-secret name is checked against the account's RunPod secret names. Mocks only."""

import json

import pytest

from moni_pod import cli, guard, lock, start
from moni_pod.runpod_api import RunPodClient, RunPodError
from tests.test_prefetch import files, q, spec
from tests.test_start import IMAGES, NOW, SETTINGS, FakeClient

VALUE = "hf_SUPERSECRETVALUE_never_printed_42"


def secrets_transport(items, status=200, calls=None):
    """Fake REST v2 answer of GET /v2/account/secrets. The items carry value-like fields on purpose: RunPod
    documents the value as write-only, but nothing may leak if a field like that ever shows up."""
    def t(method, url, headers, body):
        if calls is not None:
            calls.append((method, url, body))
        if status >= 400:
            return status, json.dumps({"title": "Forbidden", "status": status}).encode()
        return status, json.dumps({"secrets": items}).encode()
    return t


ITEMS = [{"id": "s1", "name": "hf_token", "description": "HF read token", "createdAt": "2026-12-01T00:00:00Z",
          "valueLastUpdatedAt": "2026-12-01T00:00:00Z", "value": VALUE, "secretValue": VALUE},
         {"id": "s2", "name": "Other", "value": VALUE}]


def client_with(items=ITEMS, status=200, calls=None):
    return RunPodClient("test-key", transport=secrets_transport(items, status, calls))


def test_list_secret_names_returns_names_only():
    calls = []
    names = client_with(calls=calls).list_secret_names()
    assert names == ["hf_token", "Other"]
    assert calls == [("GET", "https://api.runpod.io/v2/account/secrets", None)]  # read-only, no body
    assert VALUE not in repr(names)


def test_list_secret_names_error_is_runpod_error():
    with pytest.raises(RunPodError):
        client_with(status=403).list_secret_names()


class SecretClient(FakeClient):
    """The start test's fake client plus a real RunPodClient secrets lookup on a fake transport."""

    def __init__(self, items=ITEMS, status=200):
        super().__init__()
        self._rp = client_with(items, status)

    def list_secret_names(self):
        return self._rp.list_secret_names()


def test_quote_passes_existing_secret():
    qt = q(spec(hf_secret="hf_token"), client=SecretClient(), model_files=files(gated=True))
    assert qt.ok, qt.problems
    assert not any("could not check" in w or "exactly" in w for w in qt.warnings)
    assert qt.body["env"]["HF_TOKEN"] == "{{ RUNPOD_SECRET_hf_token }}"


def test_quote_refuses_missing_secret_with_how_to_create():
    qt = q(spec(hf_secret="hf_read"), client=SecretClient(), model_files=files(gated=True))
    assert not qt.ok
    p = next(p for p in qt.problems if "no RunPod secret named 'hf_read'" in p)
    assert "https://www.console.runpod.io/user/secrets" in p and "Create Secret" in p
    assert "it has 2: hf_token, Other" in p and "moni-pod secrets" in p


def test_quote_refuses_when_account_has_no_secrets():
    qt = q(spec(hf_secret="hf_token"), client=SecretClient(items=[]))
    assert not qt.ok and any("it has none" in p for p in qt.problems)


def test_case_only_mismatch_warns():
    qt = q(spec(hf_secret="other"), client=SecretClient())
    assert qt.ok and any("'Other' exists" in w for w in qt.warnings)


@pytest.mark.parametrize("client", [SecretClient(status=403), FakeClient()])  # API error / no lookup at all
def test_lookup_failure_is_a_warning_not_a_crash(client):
    qt = q(spec(hf_secret="hf_token"), client=client)
    assert qt.ok, qt.problems
    assert any("could not check that the RunPod secret 'hf_token' exists" in w for w in qt.warnings)


def test_injected_lookup_that_raises():
    def boom():
        raise OSError("network down")
    qt = start.quote(spec(hf_secret="hf_token"), client=FakeClient(), settings=SETTINGS, session_id="s",
                     now=NOW, image_command=lambda i: IMAGES[i], model_files=files(), secret_names=boom)
    assert qt.ok and any("OSError: network down" in w for w in qt.warnings)


def test_no_lookup_without_hf_secret():
    class Counting(SecretClient):
        n = 0

        def list_secret_names(self):
            Counting.n += 1
            return super().list_secret_names()
    q(spec(), client=Counting())
    assert Counting.n == 0


def test_no_secret_value_in_any_output_ledger_or_log(capsys, isolated_home):
    # CLI listing
    args = cli.build_parser().parse_args(["secrets"])
    assert cli.cmd_secrets(args, client=client_with()) == 0
    out = capsys.readouterr().out
    assert "hf_token" in out and "Other" in out and VALUE not in out
    assert cli.cmd_secrets(cli.build_parser().parse_args(["secrets", "--json"]), client=client_with()) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {"names": ["hf_token", "Other"]}
    # quote (text + JSON), refused quote, start -> ledger
    client = SecretClient()
    qt = q(spec(hf_secret="hf_token"), client=client, model_files=files(gated=True))
    bad = q(spec(hf_secret="missing"), client=client)
    texts = [cli._render_quote(qt), json.dumps(qt.to_dict()), json.dumps(qt.body), cli._render_quote(bad)]
    guard.mint("start", "sess-A", now=NOW)
    start.execute(qt, client=client, session_id="sess-A", now=NOW)
    for f in isolated_home.rglob("*"):
        if f.is_file():
            texts.append(f.read_text(encoding="utf-8", errors="replace"))
    assert all(VALUE not in t for t in texts)
    # the error path too: a RunPod error body never carries values, and the client redacts its own key
    assert cli.cmd_secrets(args, client=client_with(status=403)) == 2
    assert VALUE not in capsys.readouterr().out


def test_empty_account_cli_says_how_to_create(capsys):
    assert cli.cmd_secrets(cli.build_parser().parse_args(["secrets"]), client=client_with(items=[])) == 0
    assert "No RunPod secrets" in capsys.readouterr().out


@pytest.mark.parametrize("cmd", ["uv run --quiet moni-pod secrets", "moni-pod secrets --json"])
def test_lock_hook_does_not_block_secrets_read(cmd):
    assert lock.handle_pre_tool_use({"tool_name": "PowerShell", "tool_input": {"command": cmd},
                                     "session_id": "s"}) is None
