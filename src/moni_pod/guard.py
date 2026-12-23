"""Gate tokens (ADR-0002, key 1).

A token is minted only by the `UserPromptExpansion` hook, i.e. when the *user types*
`/moni-pod:gpu-start` (or gpu-stop / gpu-extend). The CLI consumes one token per spending action.
Tokens are bound to the Claude Code session, single-use, and expire after TOKEN_TTL_SEC.
"""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from . import config
from .fsutil import file_lock, read_json, write_json_atomic
from .ledger import parse_iso, to_iso, utcnow

TOKEN_TTL_SEC = 15 * 60
KINDS = ("start", "stop", "extend", "modal")
# The slash command that mints each kind (typed by the user; UserPromptExpansion hook).
GATE_COMMAND = {"start": "/moni-pod:gpu-start", "stop": "/moni-pod:gpu-stop", "extend": "/moni-pod:gpu-extend",
                "modal": "/moni-pod:modal-run"}
COMMAND_KIND = {g.lstrip("/"): k for k, g in GATE_COMMAND.items()}


class TokenError(RuntimeError):
    pass


@dataclass
class Token:
    id: str
    kind: str
    session_id: str
    created: str
    expires: str
    used: str | None = None
    args: str = ""
    # Modal runs (issue 21 A): the approval summary (`moni-pod modal-run --dry-run`) binds the token to one run's
    # fingerprint (script + its content + args + GPU + estimate inputs); only that exact run can use it.
    bound: str | None = None


def _paths():
    home = config.home_dir()
    return home / "tokens.json", home / "tokens.lock"


def _load() -> list[Token]:
    """Malformed or tampered content counts as "no approvals" (fail closed), never as an error."""
    path, _ = _paths()
    try:
        raw = read_json(path, {"tokens": []}).get("tokens", [])
        return [Token(**t) for t in raw if isinstance(t, dict)]
    except (ValueError, TypeError, AttributeError):
        return []


def _save(tokens: list[Token], now: datetime) -> None:
    path, _ = _paths()
    keep = [t for t in tokens if parse_iso(t.expires) > now - timedelta(days=1)]  # prune old
    write_json_atomic(path, {"tokens": [asdict(t) for t in keep]})


def mint(kind: str, session_id: str, args: str = "", now: datetime | None = None) -> Token:
    if kind not in KINDS:
        raise ValueError(kind)
    if not session_id:
        raise ValueError("session_id required")
    now = now or utcnow()
    # args are informational; never let an undecodable character (lone surrogate) block the approval (issue 2)
    args = (args or "").encode("utf-8", errors="replace").decode("utf-8")
    tok = Token(id=secrets.token_hex(4), kind=kind, session_id=session_id, created=to_iso(now),
                expires=to_iso(now + timedelta(seconds=TOKEN_TTL_SEC)), args=args)
    _, lock = _paths()
    with file_lock(lock):
        tokens = _load()
        tokens.append(tok)
        _save(tokens, now)
    return tok


def find_valid(kind: str, session_id: str, now: datetime | None = None) -> Token | None:
    now = now or utcnow()
    for t in reversed(_load()):
        if t.kind == kind and t.session_id == session_id and t.used is None and parse_iso(t.expires) > now:
            return t
    return None


def bind(kind: str, session_id: str, fingerprint: str, now: datetime | None = None) -> Token:
    """Tie the newest valid, unused token of this kind to one run (issue 21 A). Idempotent for the same run; a token
    already tied to a different run is not moved (the user types the command again for a different run)."""
    now = now or utcnow()
    _, lock = _paths()
    with file_lock(lock):
        tokens = _load()
        for t in reversed(tokens):
            if t.kind != kind or t.session_id != session_id or t.used is not None or parse_iso(t.expires) <= now:
                continue
            if t.bound not in (None, fingerprint):
                raise TokenError(
                    f"the approval from {GATE_COMMAND[kind]} is already tied to a different run (script, its content, "
                    f"args or GPU changed). For this run the user must type {GATE_COMMAND[kind]} again.")
            if t.bound is None:
                t.bound = fingerprint
                _save(tokens, now)
            return t
    raise TokenError(_missing(kind))


def _missing(kind: str) -> str:
    return (f"no valid '{kind}' approval for this session. The user must type {GATE_COMMAND[kind]} "
            f"(approvals expire after {TOKEN_TTL_SEC // 60} min and work once).")


def consume(kind: str, session_id: str, token_id: str | None = None, now: datetime | None = None,
            fingerprint: str | None = None) -> Token:
    """Mark one valid token used. Raises TokenError with a user-facing reason otherwise.
    With `fingerprint` (Modal runs) only a token bound to exactly that run counts."""
    now = now or utcnow()
    _, lock = _paths()
    other_run = unbound = False
    with file_lock(lock):
        tokens = _load()
        for t in reversed(tokens):
            if t.kind != kind or t.session_id != session_id:
                continue
            if token_id and t.id != token_id:
                continue
            if t.used is not None:
                continue
            if parse_iso(t.expires) <= now:
                continue
            if fingerprint is not None and t.bound != fingerprint:
                other_run |= t.bound is not None
                unbound |= t.bound is None
                continue
            t.used = to_iso(now)
            _save(tokens, now)
            return t
    if other_run:
        raise TokenError(f"the approval is for a different run (script, its content, args or GPU changed since the "
                         f"approval summary). The user must type {GATE_COMMAND[kind]} again for this run.")
    if unbound:
        raise TokenError("the approval is not tied to this run yet: show the user the approval summary first "
                         "(the same command with --dry-run), then run it unchanged.")
    raise TokenError(_missing(kind))


def handle_user_prompt_expansion(event: dict, now: datetime | None = None) -> dict | None:
    """Hook body. Returns the hook JSON output, or None when the event is not ours."""
    if event.get("expansion_type") != "slash_command" or event.get("command_source") != "plugin":
        return None
    kind = COMMAND_KIND.get(event.get("command_name", ""))
    if not kind:
        return None
    try:
        tok = mint(kind, event.get("session_id", ""), event.get("command_args", ""), now)
    except Exception as e:  # noqa: BLE001 - issue 2: a crash here looked like "no approval" later
        reason = f"{type(e).__name__}: {e}"[:300]
        return {
            "systemMessage": f"moni_pod approval hook failed ({reason}). No approval was issued; "
                             f"type {GATE_COMMAND[kind]} again, and report this if it repeats.",
            "hookSpecificOutput": {
                "hookEventName": "UserPromptExpansion",
                "additionalContext": (f"moni_pod: approval for {GATE_COMMAND[kind]} was NOT issued because the "
                                      f"approval hook failed ({reason}). Spending steps will be refused. Tell the "
                                      "user it was a hook failure (not a missing approval) and stop; do not retry "
                                      "another way."),
            }}
    extra = (" It is tied to the first run whose approval summary (--dry-run) is shown, and works for that exact run "
             "only." if kind == "modal" else "")
    return {"hookSpecificOutput": {
        "hookEventName": "UserPromptExpansion",
        "additionalContext": (f"moni_pod: the user typed {GATE_COMMAND[kind]}; one-time approval token "
                              f"{tok.id} issued for this session, valid until {tok.expires}.{extra}"),
    }}
