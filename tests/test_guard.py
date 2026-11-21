from datetime import timedelta

import pytest

from moni_pod import guard
from moni_pod.ledger import parse_iso

NOW = parse_iso("2026-10-06T10:00:00Z")


def expansion(cmd="moni-pod:gpu-start", session="sess-A", source="plugin", etype="slash_command"):
    return {"session_id": session, "hook_event_name": "UserPromptExpansion", "expansion_type": etype,
            "command_name": cmd, "command_args": "4090 2h", "command_source": source,
            "prompt": f"/{cmd} 4090 2h"}


def test_user_typed_command_mints_token():
    out = guard.handle_user_prompt_expansion(expansion(), now=NOW)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    tok = guard.find_valid("start", "sess-A", now=NOW)
    assert tok and tok.id in ctx and tok.args == "4090 2h"
    assert tok.expires == "2026-10-06T10:15:00Z"


@pytest.mark.parametrize("event", [
    expansion(cmd="moni-pod:gpu-status"),
    expansion(cmd="other:gpu-start"),
    expansion(source="user"),
    expansion(etype="mcp_prompt"),
])
def test_other_expansions_mint_nothing(event):
    assert guard.handle_user_prompt_expansion(event, now=NOW) is None
    assert guard.find_valid("start", "sess-A", now=NOW) is None


def test_token_single_use():
    guard.mint("start", "sess-A", now=NOW)
    guard.consume("start", "sess-A", now=NOW)
    with pytest.raises(guard.TokenError, match="must type /moni-pod:gpu-start"):
        guard.consume("start", "sess-A", now=NOW)


def test_token_bound_to_session_and_kind():
    guard.mint("start", "sess-A", now=NOW)
    with pytest.raises(guard.TokenError):
        guard.consume("start", "sess-B", now=NOW)
    with pytest.raises(guard.TokenError):
        guard.consume("stop", "sess-A", now=NOW)
    assert guard.consume("start", "sess-A", now=NOW)


def test_token_expires():
    guard.mint("start", "sess-A", now=NOW)
    with pytest.raises(guard.TokenError):
        guard.consume("start", "sess-A", now=NOW + timedelta(minutes=16))


def test_consume_specific_id():
    a = guard.mint("start", "sess-A", now=NOW)
    b = guard.mint("start", "sess-A", now=NOW)
    assert guard.consume("start", "sess-A", token_id=a.id, now=NOW).id == a.id
    assert guard.consume("start", "sess-A", now=NOW).id == b.id


def test_mint_requires_session():
    with pytest.raises(ValueError):
        guard.mint("start", "", now=NOW)


def test_hook_cli_roundtrip(monkeypatch, capsys):
    import io, json
    from moni_pod import cli
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(expansion())))
    assert cli.main(["hook", "user-prompt-expansion"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptExpansion"
    assert guard.find_valid("start", "sess-A") is not None


# ---- issue 2: Korean args on Windows broke minting ---------------------------------------------------

KOREAN_ARGS = '"NVIDIA A40" SECURE 1개, 최대 3시간, 컨테이너 디스크 80GB, 볼륨 0, 예산 $5'


def windows_stdin(payload: bytes):
    """What Python gave the hook on the reporter's PC: UTF-8 bytes behind a cp949 text layer."""
    import io
    return io.TextIOWrapper(io.BytesIO(payload), encoding="cp949", errors="surrogateescape")


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])  # PowerShell 5.1 pipes add a BOM
def test_hook_reads_utf8_stdin_whatever_the_locale(monkeypatch, capsys, bom):
    import json
    from moni_pod import cli
    ev = dict(expansion(), command_args=KOREAN_ARGS)
    monkeypatch.setattr("sys.stdin", windows_stdin(bom + json.dumps(ev, ensure_ascii=False).encode("utf-8")))
    assert cli.main(["hook", "user-prompt-expansion"]) == 0
    assert "approval token" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert guard.find_valid("start", "sess-A").args == KOREAN_ARGS


def test_mint_survives_lone_surrogates():
    tok = guard.mint("start", "sess-A", args="1\udc9c개", now=NOW)
    assert "\udc9c" not in tok.args and guard.find_valid("start", "sess-A", now=NOW) is not None


def test_mint_failure_is_reported_not_silent(monkeypatch, isolated_home):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(guard, "write_json_atomic", boom)
    out = guard.handle_user_prompt_expansion(expansion(), now=NOW)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "NOT issued" in ctx and "OSError" in ctx and "disk full" in ctx
    assert "moni_pod approval hook failed" in out["systemMessage"]


def test_write_json_atomic_leaves_no_tmp_on_failure(tmp_path):
    from moni_pod.fsutil import write_json_atomic
    target = tmp_path / "tokens.json"
    with pytest.raises(UnicodeEncodeError):
        write_json_atomic(target, {"x": "\udc9c"})
    assert not (tmp_path / "tokens.json.tmp").exists() and not target.exists()


@pytest.mark.parametrize("content", ["{}", "[]", "not json", '{"tokens": "x"}', '{"tokens": [1, 2]}'])
def test_tampered_token_file_fails_closed(isolated_home, content):
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "tokens.json").write_text(content)
    assert guard.find_valid("start", "sess-A", now=NOW) is None
    with pytest.raises(guard.TokenError):
        guard.consume("start", "sess-A", now=NOW)
    guard.mint("start", "sess-A", now=NOW)  # minting repairs the file
    assert guard.find_valid("start", "sess-A", now=NOW) is not None
