"""Issue 5: a command's `!` pre-run aborts the whole command unless a permission rule allows it.

Every command file with a `!` line must
- pin `shell: powershell` (with Git Bash installed the default is Bash, which Windows setups often deny), and
- pre-approve each `!` command with a narrow `allowed-tools` rule for both Bash and PowerShell.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest

COMMANDS = Path(__file__).resolve().parent.parent / "commands"
PRE_RUN = re.compile(r"^!`([^`]+)`", re.MULTILINE)
RULE = re.compile(r"(Bash|PowerShell)\(([^)]*)\)")


def frontmatter(text: str) -> dict[str, str]:
    assert text.startswith("---\n"), "command file must start with frontmatter"
    block = text.split("---\n", 2)[1]
    out = {}
    for line in block.splitlines():
        if line.strip().startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        out[k.strip()] = v.strip()
    return out


def files_with_pre_run() -> list[Path]:
    return [p for p in sorted(COMMANDS.glob("*.md")) if PRE_RUN.search(p.read_text(encoding="utf-8"))]


def test_some_commands_use_pre_run():
    names = {p.name for p in files_with_pre_run()}
    assert {"gpu-status.md", "gpu-stop.md", "gpu-extend.md"} <= names


@pytest.mark.parametrize("path", files_with_pre_run(), ids=lambda p: p.name)
def test_pre_run_is_pre_approved_for_both_shells(path: Path):
    text = path.read_text(encoding="utf-8")
    fm = frontmatter(text)
    assert fm.get("shell") == "powershell"
    rules = RULE.findall(fm.get("allowed-tools", ""))
    tools = {t for t, _ in rules}
    assert tools == {"Bash", "PowerShell"}
    for cmd in PRE_RUN.findall(text):
        # Claude Code substitutes ${CLAUDE_PLUGIN_ROOT} / ${CLAUDE_SESSION_ID} before the permission check.
        cmd = cmd.replace("${CLAUDE_PLUGIN_ROOT}", "E:/x/moni_pod").replace("${CLAUDE_SESSION_ID}", "sid")
        for tool in ("Bash", "PowerShell"):
            assert any(fnmatch.fnmatchcase(cmd, pat) for t, pat in rules if t == tool), (tool, cmd)


@pytest.mark.parametrize("path", files_with_pre_run(), ids=lambda p: p.name)
def test_allowed_tools_stay_read_only(path: Path):
    """The grant lasts the whole turn; it must never cover start/stop/extend/terminate."""
    for _, pat in RULE.findall(frontmatter(path.read_text(encoding="utf-8")).get("allowed-tools", "")):
        assert " moni-pod status " in pat
        for spend in ("start", "stop --", "extend --", "terminate", "quote"):
            assert not fnmatch.fnmatchcase(f'uv run --quiet --project "p" moni-pod {spend} x', pat)
