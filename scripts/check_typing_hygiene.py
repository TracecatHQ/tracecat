#!/usr/bin/env python3
"""Fast AST + diff typing hygiene checker for Python files.

Enforces ``tracecat/AGENTS.md`` rules not covered by Ruff or ty:
1. ``bare-ignore``: require ``# reason: ...`` or ``-- ...`` on type/ty/pyright ignores.
2. ``unjustified-cast`` / ``unjustified-getattr``: require a nearby comment in non-test code.
3. ``sqlalchemy-mappings``: block SQLAlchemy ``.mappings()`` in non-test code.
4. ``error-string-control-flow``: block error/exception string checks in conditionals.
5. ``pydantic-positional-default``: require ``Field(default=...)`` on Pydantic fields.

Scope & limits:
    Syntactic / straight-line typing hygiene guardrail, not a security control
    or Python abstract interpreter. Rule 4 tracks exception bindings,
    error-named ``str`` variables, and straight-line aliases within Python-LEGB
    scopes; flow-sensitive analysis and Python runtime semantics (cross-branch,
    loop, ``finally``, generator, and context-manager execution) are out of scope.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import io
import os
import re
import subprocess
import sys
import tokenize
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_IGNORE_RE = re.compile(r"\b(?:type|ty|pyright):\s*ignore(?:\[[^\]]*\])?", re.I)
_STRIP_RE = re.compile(
    r"(?:#\s*)?(?:(?:type|ty|pyright):\s*ignore(?:\[[^\]]*\])?|noqa(?::\s*[A-Z0-9,\s]+)?"
    r"|fmt:\s*(?:off|on|skip)|pylint:\s*[a-z0-9=,\-\s]+|typing-hygiene:\s*ignore\[[^\]]+\])",
    re.I,
)
_REASON_RE = re.compile(r"(?:#\s*reason:\s*\S|--\s*\S)", re.I)
_WAIVER_RE = re.compile(
    r"typing-hygiene:\s*ignore\[(?P<rules>[^\]]+)\].*?(?:#\s*reason:\s*\S|--\s*\S)",
    re.I,
)
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_GIT_ESC_RE = re.compile(r'\\([0-7]{3}|[abfnrtv"\\])')
_GIT_ESC = dict(zip('abfnrtv"\\', '\a\b\f\n\r\t\v"\\', strict=True))
_PYD_BASES = frozenset("BaseModel BaseSettings Schema Variant".split())
_NON_PYD = frozenset(
    "TypedDict Enum IntEnum StrEnum Flag IntFlag NamedTuple Protocol".split()
)
_BUILTIN_EXCS = frozenset(
    k
    for k, v in vars(builtins).items()
    if isinstance(v, type) and issubclass(v, BaseException)
)
_ERR_VARS = frozenset("e exc err error".split())
_EXPLICIT_MSGS = frozenset("error_msg err_msg error_str err_str error_message".split())
_ERR_PARAMS = frozenset(("err", "error")) | _EXPLICIT_MSGS
_NORMS = frozenset("lower upper strip lstrip rstrip casefold".split())
_MATCH_OPS = frozenset("startswith endswith find rfind".split())
_TYPING_MAP = {
    "cast": "cast",
    "Annotated": "annotated",
    "ClassVar": "classvar",
    "Final": "classvar",
}
_SCHEMA_SFX = ("Schema", "BaseModel", "BaseSettings")
_PYD_PFX = ("pydantic", "pydantic_settings", "tracecat.core.schemas")
_EXC_SKIP = ("ErrorDict", "ErrorCode", "ErrorSchema", "ErrorResponse", "ErrorInfo")
_SKIP_TOKS = {
    tokenize.COMMENT,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.ENCODING,
    tokenize.ENDMARKER,
}
_MSG_IGNORE = "Type ignore comment requires `# reason: ...` or `-- ...`."
_MSG_CAST = "typing.cast(...) requires a justification comment."
_MSG_GETATTR = "getattr(...) requires a justification comment (see tracecat/AGENTS.md)."
_MSG_MAPPINGS = (
    "Avoid SQLAlchemy .mappings(); use .tuples().all() (see tracecat/AGENTS.md)."
)
_MSG_ERR = (
    "Do not inspect exception/error strings in conditionals; "
    "match on typed exceptions or structured error codes (see tracecat/AGENTS.md)."
)


def _safe_path(path: Path) -> str:
    return "".join(
        c if (c.isprintable() and c != ":") else f"\\x{ord(c):02x}" for c in str(path)
    )


@dataclass(frozen=True, slots=True)
class Violation:
    """Single typing-hygiene violation."""

    path: Path
    lineno: int
    rule: str
    message: str

    def format(self) -> str:
        """Render ``path:line: [rule] message`` with escaped control chars/colons."""
        return f"{_safe_path(self.path)}:{self.lineno}: [{self.rule}] {self.message}"


def _extract_comments(source: str) -> tuple[dict[int, str], set[int]]:
    comments: dict[int, str] = {}
    code_lines: set[int] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                comments[tok.start[0]] = tok.string
            elif tok.type not in _SKIP_TOKS:
                code_lines.add(tok.start[0])
    except tokenize.TokenError:
        pass
    return comments, set(comments) - code_lines


def _base_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return _base_name(expr.value) if isinstance(expr, ast.Subscript) else None


def _ann_leaves(ann: ast.expr | None) -> list[str]:
    if isinstance(ann, ast.Name):
        return [ann.id]
    if isinstance(ann, ast.Attribute):
        return [ann.attr]
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        parts = [p.strip() for p in ann.value.split("|")]
        return [p.rsplit(".", 1)[-1] for p in parts if p not in ("", "None")]
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        return _ann_leaves(ann.left) + _ann_leaves(ann.right)
    if isinstance(ann, ast.Subscript) and _base_name(ann.value) == "Optional":
        return _ann_leaves(ann.slice)
    return []


def _unwrap_norm(expr: ast.expr) -> ast.expr:
    while (
        isinstance(expr, ast.Call)
        and not expr.args
        and not expr.keywords
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr in _NORMS
    ):
        expr = expr.func.value
    return expr


class _HygieneVisitor(ast.NodeVisitor):
    """Syntactic / straight-line AST checker for Rules 2-5."""

    def __init__(
        self,
        path: Path,
        comments: dict[int, str],
        comment_only: set[int],
        changed: set[int] | None,
    ) -> None:
        self._path, self._comments = path, comments
        self._comment_only, self._changed = comment_only, changed
        base: dict[str, str] = {
            **dict.fromkeys(_BUILTIN_EXCS, "exc_cls"),
            **dict.fromkeys(_PYD_BASES, "model"),
            "Field": "field",
            "PrivateAttr": "private",
            "Annotated": "annotated",
            "ClassVar": "classvar",
            "Final": "classvar",
        }
        self._frames: list[dict[str, str]] = [base]
        self._kinds: list[str] = ["module"]
        self._imports_pyd = False
        self._cond_depth = 0
        self._seen: set[Violation] = set()
        self.violations: list[Violation] = []

    def _resolve(self, name: str) -> str | None:
        top = len(self._frames) - 1
        for i in range(top, -1, -1):
            if i != top and self._kinds[i] == "class":
                continue
            if name in self._frames[i]:
                return self._frames[i][name]
        return None

    def _is_sym(self, expr: ast.expr, sym: str, mod: str, attr: str) -> bool:
        if isinstance(expr, ast.Name):
            return self._resolve(expr.id) == sym
        if isinstance(expr, ast.Attribute) and expr.attr == attr:
            return (
                isinstance(expr.value, ast.Name) and self._resolve(expr.value.id) == mod
            )
        return False

    def _cand_lines(self, start: int, end: int) -> list[int]:
        lines = list(range(start, end + 1))
        if (start - 1) in self._comment_only:
            lines.append(start - 1)
        return lines

    def _add(self, node: ast.stmt | ast.expr, rule: str, message: str) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        if self._changed is not None and not any(
            ln in self._changed for ln in range(start, end + 1)
        ):
            return
        for ln in self._cand_lines(start, end):
            m = _WAIVER_RE.search(self._comments.get(ln, ""))
            if m and rule in {r.strip() for r in m.group("rules").split(",")}:
                return
        v = Violation(self._path, start, rule, message)
        if v not in self._seen:
            self._seen.add(v)
            self.violations.append(v)

    def _has_reason(self, start: int, end: int) -> bool:
        for ln in self._cand_lines(start, end):
            raw = _STRIP_RE.sub("", self._comments.get(ln, ""))
            if sum(c.isalnum() for c in re.sub(r"[#\-:\s]+", " ", raw)) >= 3:
                return True
        return False

    def _is_classvar(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            try:
                return self._is_classvar(ast.parse(expr.value, mode="eval").body)
            except SyntaxError:
                return False
        t = expr.value if isinstance(expr, ast.Subscript) else expr
        return self._is_sym(t, "classvar", "typing", "ClassVar") or self._is_sym(
            t, "classvar", "typing", "Final"
        )

    def _is_pyd_base(self, expr: ast.expr) -> bool:
        u = expr.value if isinstance(expr, ast.Subscript) else expr
        if isinstance(u, ast.Name):
            sym = self._resolve(u.id)
            return (
                sym == "model"
                if sym is not None
                else (self._imports_pyd and u.id.endswith(_SCHEMA_SFX))
            )
        if isinstance(u, ast.Attribute):
            if (
                isinstance(u.value, ast.Name)
                and self._resolve(u.value.id) == "pydantic"
            ):
                return u.attr in _PYD_BASES
            return self._imports_pyd and u.attr.endswith(_SCHEMA_SFX)
        return False

    def _ann_is_exc(self, ann: ast.expr | None) -> bool:
        leaves = _ann_leaves(ann)
        if not leaves:
            return False
        for leaf in leaves:
            s = self._resolve(leaf)
            is_ext = (
                leaf in _BUILTIN_EXCS
                or leaf.endswith("Exception")
                or (leaf.endswith("Error") and not leaf.endswith(_EXC_SKIP))
            )
            if (s != "exc_cls") if s is not None else not is_ext:
                return False
        return True

    def _is_str_of_exc(self, expr: ast.expr) -> bool:
        c = _unwrap_norm(expr)
        if not (isinstance(c, ast.Call) and isinstance(c.func, ast.Name)):
            return False
        if c.func.id != "str" or len(c.args) != 1 or c.keywords:
            return False
        if not isinstance(c.args[0], ast.Name):
            return False
        sym = self._resolve(c.args[0].id)
        return sym == "exc" if sym is not None else c.args[0].id in _ERR_VARS

    def _is_err_str(self, expr: ast.expr, *, allow_err: bool = False) -> bool:
        if self._is_str_of_exc(expr):
            return True
        c = _unwrap_norm(expr)
        if not isinstance(c, ast.Name):
            return False
        sym = self._resolve(c.id)
        if sym is not None:
            return sym == "err_str"
        return c.id in _EXPLICIT_MSGS or (allow_err and c.id == "err")

    def _classify_param(self, name: str, ann: ast.expr | None) -> str:
        if ann is not None:
            if self._ann_is_exc(ann):
                return "exc"
            if name in _ERR_PARAMS and _ann_leaves(ann) == ["str"]:
                return "err_str"
            return "other"
        if name in ("e", "exc"):
            return "exc"
        return "err_str" if name in _EXPLICIT_MSGS else "other"

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            local = a.asname or a.name.split(".")[0]
            if a.name in ("typing", "typing_extensions"):
                self._frames[-1][local] = "typing"
            elif a.name.startswith(_PYD_PFX):
                self._frames[-1][local] = "pydantic"
                self._imports_pyd = True
            else:
                self._frames[-1][local] = "other"

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        is_t, is_p = mod in ("typing", "typing_extensions"), mod.startswith(_PYD_PFX)
        is_s = is_p or mod.endswith(".schemas") or mod == "schemas"
        self._imports_pyd = self._imports_pyd or is_s
        for a in node.names:
            if a.name == "*":
                continue
            local = a.asname or a.name
            is_ext = (
                a.name in _BUILTIN_EXCS
                or a.name.endswith("Exception")
                or (a.name.endswith("Error") and not a.name.endswith(_EXC_SKIP))
            )
            if is_t and a.name in _TYPING_MAP:
                sym = _TYPING_MAP[a.name]
            elif (is_p and a.name in _PYD_BASES) or (
                is_s and a.name.endswith(_SCHEMA_SFX)
            ):
                sym = "model"
            elif is_p and a.name in ("Field", "PrivateAttr"):
                sym = "field" if a.name == "Field" else "private"
            else:
                sym = "exc_cls" if is_ext else "other"
            self._frames[-1][local] = sym

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._frames[-1][node.name] = "other"
        hdr = (
            *node.decorator_list,
            *node.args.defaults,
            *node.args.kw_defaults,
            node.returns,
        )
        for e in hdr:
            if e is not None:
                self.visit(e)
        args = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        params = {a.arg: self._classify_param(a.arg, a.annotation) for a in args}
        for extra in (node.args.vararg, node.args.kwarg):
            if extra is not None:
                params[extra.arg] = "other"
        saved, self._cond_depth = self._cond_depth, 0
        self._frames.append(params)
        self._kinds.append("func")
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._frames.pop()
            self._kinds.pop()
            self._cond_depth = saved

    visit_FunctionDef = visit_AsyncFunctionDef = _visit_fn

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        sym = "err_str" if self._is_err_str(node.value) else "other"
        for target in node.targets:
            self.visit(target)
            if isinstance(target, ast.Name):
                self._frames[-1][target.id] = sym
            else:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name):
                        self._frames[-1][sub.id] = "other"

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if not isinstance(node.target, ast.Name):
            return
        name = node.target.id
        if node.value is None and name in self._frames[-1]:
            return
        if node.value is not None and self._is_err_str(node.value):
            self._frames[-1][name] = "err_str"
        elif self._ann_is_exc(node.annotation):
            self._frames[-1][name] = "exc"
        elif name in _ERR_PARAMS and _ann_leaves(node.annotation) == ["str"]:
            self._frames[-1][name] = "err_str"
        elif node.value is not None:
            self._frames[-1][name] = "other"

    def _in_cond(self, expr: ast.expr) -> None:
        self._cond_depth += 1
        try:
            self.visit(expr)
        finally:
            self._cond_depth -= 1

    def visit_If(self, node: ast.If) -> None:
        self._in_cond(node.test)
        before = dict(self._frames[-1])
        for stmt in node.body:
            self.visit(stmt)
        if node.orelse:
            self._frames[-1] = before
            for stmt in node.orelse:
                self.visit(stmt)

    def visit_While(self, node: ast.While) -> None:
        self._in_cond(node.test)
        for stmt in (*node.body, *node.orelse):
            self.visit(stmt)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._in_cond(node.test)
        self.visit(node.body)
        self.visit(node.orelse)

    def _visit_for(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        for sub in ast.walk(node.target):
            if isinstance(sub, ast.Name):
                self._frames[-1][sub.id] = "other"
        for stmt in (*node.body, *node.orelse):
            self.visit(stmt)

    visit_For = visit_AsyncFor = _visit_for

    def _visit_comp(
        self, gens: Sequence[ast.comprehension], elts: Sequence[ast.expr]
    ) -> None:
        if gens:
            self.visit(gens[0].iter)
        self._frames.append({})
        self._kinds.append("comp")
        try:
            for i, gen in enumerate(gens):
                if i > 0:
                    self.visit(gen.iter)
                for sub in ast.walk(gen.target):
                    if isinstance(sub, ast.Name):
                        self._frames[-1][sub.id] = "other"
                for cond in gen.ifs:
                    self._in_cond(cond)
            for elt in elts:
                self.visit(elt)
        finally:
            self._frames.pop()
            self._kinds.pop()

    def _visit_seq(self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp) -> None:
        self._visit_comp(node.generators, (node.elt,))

    visit_ListComp = visit_SetComp = visit_GeneratorExp = _visit_seq

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comp(node.generators, (node.key, node.value))

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        prev = self._frames[-1].get(node.name) if node.name else None
        if node.name:
            self._frames[-1][node.name] = "exc"
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            if node.name:
                if prev is not None:
                    self._frames[-1][node.name] = prev
                else:
                    self._frames[-1].pop(node.name, None)

    def visit_Compare(self, node: ast.Compare) -> None:
        if self._cond_depth > 0:
            left = node.left
            for op, comp in zip(node.ops, node.comparators, strict=False):
                flagged = False
                if isinstance(op, (ast.In, ast.NotIn)):
                    flagged = self._is_err_str(comp) or self._is_err_str(left)
                elif isinstance(op, (ast.Eq, ast.NotEq)):
                    for a, b in ((left, comp), (comp, left)):
                        empty = isinstance(b, ast.Constant) and b.value in (None, "")
                        nonempty = isinstance(b, ast.JoinedStr) or (
                            isinstance(b, ast.Constant)
                            and isinstance(b.value, str)
                            and b.value != ""
                        )
                        if (self._is_str_of_exc(a) and not empty) or (
                            self._is_err_str(a) and nonempty
                        ):
                            flagged = True
                if flagged:
                    self._add(node, "error-string-control-flow", _MSG_ERR)
                    break
                left = comp
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        fn = node.func
        if (
            self._cond_depth > 0
            and isinstance(fn, ast.Attribute)
            and fn.attr in _MATCH_OPS
            and self._is_err_str(fn.value, allow_err=True)
        ):
            self._add(node, "error-string-control-flow", _MSG_ERR)
        if self._is_sym(fn, "cast", "typing", "cast"):
            if not self._has_reason(start, end):
                self._add(node, "unjustified-cast", _MSG_CAST)
        elif isinstance(fn, ast.Name) and fn.id == "getattr":
            if not self._has_reason(start, end):
                self._add(node, "unjustified-getattr", _MSG_GETATTR)
        elif (
            isinstance(fn, ast.Attribute)
            and fn.attr == "mappings"
            and not node.args
            and not node.keywords
        ):
            self._add(node, "sqlalchemy-mappings", _MSG_MAPPINGS)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for expr in (*node.decorator_list, *node.bases):
            self.visit(expr)
        has_dc = any(
            _base_name(d.func if isinstance(d, ast.Call) else d) == "dataclass"
            for d in node.decorator_list
        )
        is_pyd = (
            not has_dc
            and not any(_base_name(b) in _NON_PYD for b in node.bases)
            and any(self._is_pyd_base(b) for b in node.bases)
        )
        is_exc = any(self._ann_is_exc(b) for b in node.bases)
        sym = "model" if is_pyd else ("exc_cls" if is_exc else "non_exc")
        self._frames[-1][node.name] = sym
        saved, self._cond_depth = self._cond_depth, 0
        self._frames.append({})
        self._kinds.append("class")
        try:
            for stmt in node.body:
                if is_pyd and isinstance(stmt, ast.AnnAssign):
                    self._check_pydantic_field(stmt)
                self.visit(stmt)
        finally:
            self._frames.pop()
            self._kinds.pop()
            self._cond_depth = saved

    def _has_pos_default(self, expr: ast.expr) -> bool:
        if not (isinstance(expr, ast.Call) and expr.args):
            return False
        if not self._is_sym(expr.func, "field", "pydantic", "Field"):
            return False
        a0 = expr.args[0]
        return not (
            len(expr.args) == 1
            and isinstance(a0, ast.Constant)
            and a0.value is Ellipsis
        )

    def _check_pydantic_field(self, stmt: ast.AnnAssign) -> None:
        if not isinstance(stmt.target, ast.Name):
            return
        name = stmt.target.id
        if (
            name == "model_config"
            or name.startswith("_")
            or self._is_classvar(stmt.annotation)
        ):
            return
        ann, val = stmt.annotation, stmt.value
        pos_msg = f"Pydantic field `{name}` uses positional Field(...); use Field(default=...)."
        if (
            isinstance(ann, ast.Subscript)
            and self._is_sym(ann.value, "annotated", "typing", "Annotated")
            and isinstance(ann.slice, ast.Tuple)
            and any(self._has_pos_default(m) for m in ann.slice.elts[1:])
        ):
            self._add(stmt, "pydantic-positional-default", pos_msg)
            return
        if val is None or (
            isinstance(val, ast.Call)
            and self._is_sym(val.func, "private", "pydantic", "PrivateAttr")
        ):
            return
        if isinstance(val, ast.Call) and self._is_sym(
            val.func, "field", "pydantic", "Field"
        ):
            if self._has_pos_default(val):
                self._add(stmt, "pydantic-positional-default", pos_msg)
            return
        bare_msg = f"Pydantic field `{name}` uses a bare default; use Field(default=...) or Field(default_factory=...)."
        self._add(stmt, "pydantic-positional-default", bare_msg)


def check_source(
    path: Path, source: str, changed_lines: set[int] | None = None
) -> list[Violation]:
    """Check Python ``source`` at ``path``, optionally scoped to ``changed_lines``."""
    comments, comment_only = _extract_comments(source)
    violations = [
        Violation(path, ln, "bare-ignore", _MSG_IGNORE)
        for ln, text in sorted(comments.items())
        if (changed_lines is None or ln in changed_lines)
        and _IGNORE_RE.search(text)
        and not _REASON_RE.search(_STRIP_RE.sub("", text))
    ]
    n = path.name
    if (
        "tests" in path.parts
        or n == "conftest.py"
        or n.startswith("test_")
        or n.endswith("_test.py")
    ):
        return violations
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return violations
    visitor = _HygieneVisitor(path, comments, comment_only, changed_lines)
    visitor.visit(tree)
    violations.extend(visitor.violations)
    violations.sort(key=lambda v: (v.lineno, v.rule))
    return violations


def _unquote_git_path(raw: str) -> str:
    if len(raw) < 2 or raw[0] != '"' or raw[-1] != '"':
        return raw
    inner, buf, pos = raw[1:-1], bytearray(), 0
    for m in _GIT_ESC_RE.finditer(inner):
        buf.extend(inner[pos : m.start()].encode("utf-8"))
        esc = m.group(1)
        if esc in _GIT_ESC:
            buf.extend(_GIT_ESC[esc].encode("utf-8"))
        else:
            buf.append(int(esc, 8))
        pos = m.end()
    buf.extend(inner[pos:].encode("utf-8"))
    return buf.decode("utf-8")


def parse_unified_diff(diff_text: str) -> dict[Path, set[int]]:
    """Parse ``git diff --unified=0`` strictly on LF into ``{path: added_lines}``."""
    changed: dict[Path, set[int]] = {}
    current: Path | None = None
    in_header, rem_old, rem_new = False, 0, 0
    for raw in diff_text.split("\n"):
        line = raw[:-1] if raw.endswith("\r") else raw
        if rem_old > 0 or rem_new > 0:
            if line.startswith("+"):
                rem_new = max(0, rem_new - 1)
            elif line.startswith("-"):
                rem_old = max(0, rem_old - 1)
            elif line.startswith(" "):
                rem_old, rem_new = max(0, rem_old - 1), max(0, rem_new - 1)
            continue
        if line.startswith("diff --git ") or (
            not in_header and current is None and line.startswith("--- ")
        ):
            current, in_header = None, True
            continue
        if in_header:
            if line.startswith("+++ "):
                target = _unquote_git_path(line[4:].strip())
                current = (
                    None
                    if target == "/dev/null"
                    else Path(target[2:] if target.startswith("b/") else target)
                )
                if current is not None:
                    changed.setdefault(current, set())
                continue
            if line.startswith("@@ "):
                in_header = False
            else:
                continue
        if (
            current is not None
            and line.startswith("@@ ")
            and (m := _HUNK_RE.match(line))
        ):
            rem_old = int(m.group(2)) if m.group(2) is not None else 1
            start = int(m.group(3))
            rem_new = int(m.group(4)) if m.group(4) is not None else 1
            if rem_new > 0:
                changed[current].update(range(start, start + rem_new))
    return changed


def _run_git(args: Sequence[str], *, cwd: Path | None = None) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, check=True
        ).stdout.decode("utf-8", errors="replace")
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
        print(err or str(exc), file=sys.stderr)
        sys.exit(2)


def _git_diff_lines(
    extra: Sequence[str], paths: Sequence[str]
) -> tuple[Path, dict[Path, set[int]]]:
    root = Path(_run_git(["rev-parse", "--show-toplevel"]).strip())
    if not paths:
        return root, {}
    cmd = [
        "-c",
        "core.quotepath=false",
        "diff",
        *extra,
        "--text",
        "--unified=0",
        "--no-color",
        "--diff-filter=ACMRT",
        "--",
        *paths,
    ]
    return root, parse_unified_diff(_run_git(cmd, cwd=root))


def _resolve_pr_merge_revspec(revspec: str, root: Path) -> str:
    """Use ``HEAD^1...HEAD`` on GitHub PR merge commits when ``base`` is stale."""
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_EVENT_NAME") != "pull_request"
    ):
        return revspec
    base, sep, head = revspec.partition("...")
    if sep != "..." or head != "HEAD" or not base:
        return revspec
    has_merge = (
        subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD^2"],
            cwd=root,
            capture_output=True,
        ).returncode
        == 0
    )
    if not has_merge:
        return revspec
    is_ancestor = (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", base, "HEAD^1"],
            cwd=root,
            capture_output=True,
        ).returncode
        == 0
    )
    return "HEAD^1...HEAD" if is_ancestor else revspec


def _changed_lines_from_diff(revspec: str) -> tuple[Path, dict[Path, set[int]]]:
    if revspec.startswith("-"):
        raise ValueError(f"Invalid git diff revision spec: {revspec!r}")
    root = Path(_run_git(["rev-parse", "--show-toplevel"]).strip())
    effective = _resolve_pr_merge_revspec(revspec, root)
    return _git_diff_lines((effective,), ("*.py",))


def _check_file(
    path: Path, changed_lines: set[int] | None, *, root: Path | None = None
) -> list[Violation]:
    if path.suffix != ".py" or (changed_lines is not None and not changed_lines):
        return []
    disk = path if path.is_absolute() or root is None else root / path
    if not disk.is_file():
        return []
    raw = disk.read_bytes()
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
        source = raw.decode(encoding)
    except (SyntaxError, LookupError, UnicodeDecodeError):
        print(f"{_safe_path(path)}: skipped (undecodable)", file=sys.stderr)
        return []
    return check_source(path, source, changed_lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(description="Check Python typing hygiene rules.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--files", nargs="+", type=Path, help="Check given Python files.")
    mode.add_argument("--diff", metavar="REVSPEC", help="Check `git diff REVSPEC`.")
    mode.add_argument("--all", action="store_true", help="Check all tracked .py files.")
    parser.add_argument(
        "--staged", action="store_true", help="Scope --files to staged."
    )
    args = parser.parse_args(argv)
    if args.staged and args.files is None:
        parser.error("--staged can only be used with --files")

    violations: list[Violation] = []
    if args.diff is not None:
        root, by_file = _changed_lines_from_diff(args.diff)
        for p, lines in sorted(by_file.items()):
            violations.extend(_check_file(p, lines, root=root))
    elif args.all:
        root = Path(_run_git(["rev-parse", "--show-toplevel"]).strip())
        tracked = _run_git(["-c", "core.quotepath=false", "ls-files", "*.py"], cwd=root)
        for rel in tracked.split("\n"):
            if rel.strip():
                violations.extend(_check_file(Path(rel), None, root=root))
    elif args.staged:
        py_files = [str(p) for p in args.files if p.suffix == ".py"]
        root, by_file = _git_diff_lines(("--cached",), py_files)
        for p, lines in sorted(by_file.items()):
            violations.extend(_check_file(p, lines, root=root))
    else:
        for p in args.files:
            violations.extend(_check_file(p, None))

    for v in violations:
        print(v.format())
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
