"""Read `scaledown_window=` and `timeout=` from a Modal app file without running it (issue 22).

Text only: `ast.parse` builds a syntax tree and nothing in the script (or in a sibling module) is imported or
executed. Accepted values, on the keyword arguments of `@app.function(...)`, `@app.cls(...)` and `.with_options(...)`:
- a number literal (`scaledown_window=2`), also `20 * 60`;
- a module-level constant of the same file (`SCALEDOWN = 2` ... `scaledown_window=SCALEDOWN`);
- a constant of a sibling module in the same folder, imported at module level: `import klein_bench as kb` ...
  `kb.SCALEDOWN_SEC`, or `from klein_bench import SCALEDOWN_SEC`.
Anything else (a function call, an env lookup, a parameter) counts as unreadable: the estimate then falls back to
Modal's default and says so.
"""

from __future__ import annotations

import ast
import operator
import re
from dataclasses import dataclass
from pathlib import Path

from . import assumptions as A

MODAL_DEFAULT_TIMEOUT_SEC = 300.0  # Modal's default function timeout (per call)
CALLS = {"function", "cls", "with_options"}  # attribute calls whose keywords configure a Modal function
SCALEDOWN_KW = ("scaledown_window", "container_idle_timeout")  # container_idle_timeout = old name
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_SIBLING_BYTES = 2_000_000
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}
# Fallback when the file does not parse (e.g. a fragment): number literals only.
_LIT = {"scaledown": re.compile(r"\b(?:scaledown_window|container_idle_timeout)\s*=\s*(\d+(?:\.\d+)?)\b(?!\s*[*+\-./(\w])"),
        "timeout": re.compile(r"\btimeout\s*=\s*(\d+(?:\.\d+)?)\b(?!\s*[*+\-./(\w])")}
_KW = {"scaledown": re.compile(r"\b(?:scaledown_window|container_idle_timeout)\s*="),
       "timeout": re.compile(r"\btimeout\s*=")}


@dataclass
class Setting:
    name: str  # "scaledown_window" | "timeout"
    value: float | None  # seconds the estimate uses; None = unknown (timeout only)
    source: str  # "script" | "default" (not set: Modal's default) | "fallback" (set but unreadable)
    detail: str  # what was read, e.g. "kb.SCALEDOWN_SEC = 2 s (klein_bench.py)"

    @property
    def from_script(self) -> bool:
        return self.source == "script"

    def figure(self) -> A.Figure:
        """For estimate: a value set in the script is exact config, tagged measured; defaults are assumed."""
        tag = "measured" if self.from_script else "assumed"
        return A.Figure(self.value if self.value is not None else A.MODAL_SCALEDOWN_SEC.value, tag, self.describe())

    def describe(self) -> str:
        if self.source == "script":
            return f"{self.detail} (from the script)"
        if self.source == "default":
            return f"{self.name} not set in the script: Modal's default {self.value:g} s"
        if self.value is None:
            return f"{self.name} could not be read ({self.detail}): unknown"
        return f"{self.name} could not be read ({self.detail}): fell back to Modal's default {self.value:g} s"


@dataclass
class ScriptSettings:
    scaledown: Setting
    timeout: Setting


def _num(node: ast.AST) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    return None


class _Module:
    """Top-level constants and imports of one parsed file."""

    def __init__(self, path: Path, tree: ast.Module, allow_imports: bool):
        self.path = path
        self.consts: dict[str, ast.AST] = {}
        self.mods: dict[str, str] = {}  # alias -> sibling module name
        self.names: dict[str, tuple[str, str]] = {}  # local name -> (sibling module, name there)
        self._siblings: dict[str, _Module | None] = {}
        for st in tree.body:
            if isinstance(st, ast.Assign):
                for t in st.targets:
                    if isinstance(t, ast.Name):
                        self.consts[t.id] = st.value
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                self.consts[st.target.id] = st.value
            elif allow_imports and isinstance(st, ast.Import):
                for a in st.names:
                    if "." not in a.name:
                        self.mods[a.asname or a.name] = a.name
            elif allow_imports and isinstance(st, ast.ImportFrom) and st.level == 0 and st.module \
                    and "." not in st.module:
                for a in st.names:
                    if a.name != "*":
                        self.names[a.asname or a.name] = (st.module, a.name)

    def sibling(self, module: str) -> _Module | None:
        if module not in self._siblings:
            self._siblings[module] = None
            p = self.path.parent / f"{module}.py"
            if IDENT.match(module) and p.is_file():
                try:
                    if p.stat().st_size <= MAX_SIBLING_BYTES:
                        tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"), filename=str(p))
                        self._siblings[module] = _Module(p, tree, allow_imports=False)
                except (OSError, SyntaxError, ValueError):
                    pass
        return self._siblings[module]

    def value(self, node: ast.AST, depth: int = 0) -> tuple[float | None, str]:
        """(seconds or None, file the constant came from or "")."""
        if depth > 8:
            return None, ""
        n = _num(node)
        if n is not None:
            return n, ""
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            v, w = self.value(node.operand, depth + 1)
            return (None if v is None else -v), w
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            a, wa = self.value(node.left, depth + 1)
            b, wb = self.value(node.right, depth + 1)
            if a is None or b is None:
                return None, ""
            return float(_OPS[type(node.op)](a, b)), wa or wb
        if isinstance(node, ast.Name):
            if node.id in self.consts:
                v, w = self.value(self.consts[node.id], depth + 1)
                return v, w or (self.path.name if v is not None else "")
            if node.id in self.names:
                mod, name = self.names[node.id]
                sib = self.sibling(mod)
                if sib is not None and name in sib.consts:
                    v, _ = sib.value(sib.consts[name], depth + 1)
                    return v, sib.path.name if v is not None else ""
            return None, ""
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in self.mods:
            sib = self.sibling(self.mods[node.value.id])
            if sib is not None and node.attr in sib.consts:
                v, _ = sib.value(sib.consts[node.attr], depth + 1)
                return v, sib.path.name if v is not None else ""
        return None, ""


def _settings_from_tree(path: Path, tree: ast.Module) -> dict[str, list[tuple[str, float | None, str]]]:
    mod = _Module(path, tree, allow_imports=True)
    found: dict[str, list[tuple[str, float | None, str]]] = {"scaledown": [], "timeout": []}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in CALLS):
            continue
        for kw in node.keywords:
            key = "scaledown" if kw.arg in SCALEDOWN_KW else "timeout" if kw.arg == "timeout" else None
            if key is None:
                continue
            v, where = mod.value(kw.value)
            found[key].append((ast.unparse(kw.value)[:60], v, where))
    return found


def _settings_from_regex(text: str) -> dict[str, list[tuple[str, float | None, str]]]:
    found: dict[str, list[tuple[str, float | None, str]]] = {"scaledown": [], "timeout": []}
    for key in found:
        lits = [float(x) for x in _LIT[key].findall(text)]
        found[key] = [(f"{x:g}", x, "") for x in lits]
        if len(_KW[key].findall(text)) > len(lits):
            found[key].append(("not a number literal (the file does not parse)", None, ""))
    return found


def _num_text(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


def _combine(name: str, items: list[tuple[str, float | None, str]], default: float, unreadable_value: float | None
             ) -> Setting:
    if not items:
        return Setting(name, default, "default", "")
    bad = [e for e, v, _ in items if v is None]
    good = [(e, v, w) for e, v, w in items if v is not None]
    if bad:
        val = unreadable_value
        if val is not None and good:
            val = max([val] + [v for _, v, _ in good])
        return Setting(name, val, "fallback", f"{name}={bad[0]}")
    e, v, w = max(good, key=lambda x: x[1])  # several functions: the largest one bounds the run
    expr = f"{name}={v:g} s" if _num_text(e) == v else f"{name}={e} = {v:g} s"
    more = f", largest of {len(good)}" if len(good) > 1 else ""
    return Setting(name, v, "script", expr + (f" in {w}" if w else "") + more)


def read_settings(script_file: str | Path, text: str | None = None) -> ScriptSettings:
    """scaledown_window and timeout of the Modal functions in this file. Never imports or runs anything."""
    path = Path(script_file)
    if text is None:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
    try:
        found = _settings_from_tree(path, ast.parse(text, filename=str(path)))
    except (SyntaxError, ValueError):
        found = _settings_from_regex(text)
    sd_default = A.MODAL_SCALEDOWN_SEC.value
    return ScriptSettings(
        scaledown=_combine("scaledown_window", found["scaledown"], sd_default, sd_default),
        timeout=_combine("timeout", found["timeout"], MODAL_DEFAULT_TIMEOUT_SEC, None))
