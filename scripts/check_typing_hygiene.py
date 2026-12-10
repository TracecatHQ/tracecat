#!/usr/bin/env python3
"""Fast AST + diff typing hygiene checker for Python files.

Enforces ``tracecat/AGENTS.md`` typing rules not covered by Ruff or ty:

1. ``bare-ignore``: require ``# reason: ...`` or ``-- ...`` on type/ty/pyright ignores.
2. ``unjustified-cast`` / ``unjustified-getattr``: require a nearby comment on
   ``typing.cast(...)`` and ``getattr(...)`` in non-test code.
3. ``sqlalchemy-mappings``: block SQLAlchemy ``.mappings()`` in non-test code.
4. ``error-string-control-flow``: block error/exception string checks in conditionals.
5. ``pydantic-positional-default``: require ``Field(default=...)`` on Pydantic fields.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import io
import re
import subprocess
import sys
import tokenize
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal

_IGNORE_DIRECTIVE_RE = re.compile(
    r"\b(?:type|ty|pyright):\s*ignore(?:\[[^\]]*\])?", re.IGNORECASE
)
_STRIP_DIRECTIVES_RE = re.compile(
    r"(?:#\s*)?(?:"
    r"(?:type|ty|pyright):\s*ignore(?:\[[^\]]*\])?"
    r"|noqa(?::\s*[A-Z0-9,\s]+)?"
    r"|fmt:\s*(?:off|on|skip)"
    r"|pylint:\s*[a-z0-9=,\-\s]+"
    r"|typing-hygiene:\s*ignore\[[^\]]+\]"
    r")",
    re.IGNORECASE,
)
_INLINE_REASON_RE = re.compile(r"(?:#\s*reason:\s*\S|--\s*\S)", re.IGNORECASE)
_HYGIENE_IGNORE_RE = re.compile(
    r"typing-hygiene:\s*ignore\[(?P<rules>[^\]]+)\].*?(?:#\s*reason:\s*\S|--\s*\S)",
    re.IGNORECASE,
)
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_GIT_ESCAPE_RE = re.compile(r'\\([0-7]{3}|[abfnrtv"\\])')
_GIT_SIMPLE_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    '"': '"',
    "\\": "\\",
}

_BUILTIN_EXCEPTION_NAMES = frozenset(
    name
    for name, obj in vars(builtins).items()
    if isinstance(obj, type) and issubclass(obj, BaseException)
)
_PYDANTIC_BASES = frozenset(
    {"BaseModel", "BaseSettings", "RootModel", "Schema", "Variant"}
)
_NON_PYDANTIC_BASES = frozenset(
    {
        "DeclarativeBase",
        "Enum",
        "Exception",
        "Flag",
        "IntEnum",
        "IntFlag",
        "NamedTuple",
        "Protocol",
        "StrEnum",
        "TypedDict",
    }
)
_ERR_STR_VARS = frozenset({"e", "err", "exc", "error"})
_EXPLICIT_ERR_MSG_VARS = frozenset({"err_msg", "error_msg", "error_message", "exc_msg"})
_ERR_STR_ANNOTATED_VARS = _EXPLICIT_ERR_MSG_VARS | {"err"}
_STR_NORMALIZERS = frozenset({"lower", "upper", "casefold", "strip"})
_STR_MATCH_METHODS = frozenset({"startswith", "endswith", "find"})
_ERR_FLOW_MSG = (
    "Do not inspect exception/error strings in conditionals; "
    "match on typed exceptions or structured error codes (see tracecat/AGENTS.md)."
)


class _Sym(StrEnum):
    """Lexical symbol kinds tracked as a may-set per binding."""

    TYPING_MOD = "typing_mod"
    TYPING_CAST = "typing_cast"
    TYPING_ANNOTATED = "typing_annotated"
    TYPING_CLASSVAR = "typing_classvar"
    PYDANTIC_MOD = "pydantic_mod"
    PYDANTIC_BASE = "pydantic_base"
    PYDANTIC_FIELD = "pydantic_field"
    PYDANTIC_PRIVATE_ATTR = "pydantic_private_attr"
    EXCEPTION_CLS = "exception_cls"
    BASE_EXCEPTION_CLS = "base_exception_cls"
    BUILTINS_MOD = "builtins_mod"
    CONTEXTLIB_MOD = "contextlib_mod"
    SUPPRESS_CM = "suppress_cm"
    NON_EXCEPTION_CLS = "non_exception_cls"
    EXC_VAR = "exc_var"
    ERR_STR_VAR = "err_str_var"
    OTHER = "other"


_ScopeKind = Literal["module", "func", "class", "comp"]
_Frame = dict[str, frozenset[_Sym]]


def _sanitize_path_display(path: Path) -> str:
    """Escape non-printable control characters before printing a path to logs."""
    return "".join(ch if ch.isprintable() else f"\\x{ord(ch):02x}" for ch in str(path))


@dataclass(frozen=True, slots=True)
class Violation:
    """Single typing-hygiene violation."""

    path: Path
    lineno: int
    rule: str
    message: str

    def format(self) -> str:
        """Render as ``path:line: [rule] message``."""
        return f"{_sanitize_path_display(self.path)}:{self.lineno}: [{self.rule}] {self.message}"


@dataclass(slots=True)
class _LoopChannels:
    """Abrupt loop-control exit frames for the innermost enclosing loop."""

    breaks: list[_Frame] = field(default_factory=list)
    continues: list[_Frame] = field(default_factory=list)


@dataclass(slots=True)
class _TryChannels:
    """Abrupt exit and throw-point frames for an enclosing ``try`` block."""

    has_finally: bool
    body_throws: list[_Frame] = field(default_factory=list)
    unhandled_throws: list[_Frame] = field(default_factory=list)
    returns: list[_Frame] = field(default_factory=list)
    capturing_throws: bool = True


@dataclass(slots=True)
class _DeferredCallable:
    """Nested function/lambda body deferred until its enclosing scope converges."""

    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
    param_frame: _Frame
    frames: list[_Frame]
    kinds: list[_ScopeKind]


class _ScopeTable:
    """Python-LEGB lexical scope table storing may-sets of ``_Sym`` per name."""

    def __init__(self) -> None:
        base: _Frame = {
            name: frozenset({_Sym.EXCEPTION_CLS}) for name in _BUILTIN_EXCEPTION_NAMES
        }
        base["BaseException"] = frozenset({_Sym.BASE_EXCEPTION_CLS})
        for name in _PYDANTIC_BASES:
            base[name] = frozenset({_Sym.PYDANTIC_BASE})
        base["Field"] = frozenset({_Sym.PYDANTIC_FIELD})
        base["PrivateAttr"] = frozenset({_Sym.PYDANTIC_PRIVATE_ATTR})
        base["Annotated"] = frozenset({_Sym.TYPING_ANNOTATED})
        base["ClassVar"] = frozenset({_Sym.TYPING_CLASSVAR})
        base["Final"] = frozenset({_Sym.TYPING_CLASSVAR})
        self._frames: list[_Frame] = [base]
        self._kinds: list[_ScopeKind] = ["module"]

    def push(self, kind: _ScopeKind, initial: _Frame | None = None) -> None:
        self._frames.append(dict(initial) if initial else {})
        self._kinds.append(kind)

    def pop(self) -> tuple[_ScopeKind, _Frame]:
        return self._kinds.pop(), self._frames.pop()

    def bind(self, name: str, sym: _Sym) -> None:
        self._frames[-1][name] = frozenset({sym})

    def in_current_frame(self, name: str) -> bool:
        return name in self._frames[-1]

    def walrus_target_index(self) -> int:
        for idx in range(len(self._frames) - 1, -1, -1):
            if self._kinds[idx] != "comp":
                return idx
        return len(self._frames) - 1

    def bind_walrus(self, name: str, sym: _Sym) -> None:
        self._frames[self.walrus_target_index()][name] = frozenset({sym})

    def snapshot_at(self, idx: int) -> _Frame:
        return dict(self._frames[idx])

    def set_at(self, idx: int, frame: _Frame) -> None:
        self._frames[idx] = dict(frame)

    def merge_at(self, idx: int, frames: Sequence[_Frame]) -> None:
        if not frames:
            return
        merged: _Frame = {}
        all_keys: set[str] = set()
        for frame in frames:
            all_keys.update(frame)
        for key in all_keys:
            present = [frame[key] for frame in frames if key in frame]
            if len(present) < len(frames):
                enclosing = self._resolve_below(idx, key)
                if enclosing is not None:
                    present.append(enclosing)
            if present:
                merged[key] = frozenset().union(*present)
        self._frames[idx] = merged

    def resolve(self, name: str) -> frozenset[_Sym] | None:
        """Resolve ``name`` using Python LEGB (skipping enclosing class bodies)."""
        top_idx = len(self._frames) - 1
        for idx in range(top_idx, -1, -1):
            if idx != top_idx and self._kinds[idx] == "class":
                continue
            syms = self._frames[idx].get(name)
            if syms is not None:
                return syms
        return None

    def _resolve_below(self, frame_idx: int, name: str) -> frozenset[_Sym] | None:
        for idx in range(frame_idx - 1, -1, -1):
            if self._kinds[idx] == "class":
                continue
            syms = self._frames[idx].get(name)
            if syms is not None:
                return syms
        return None

    def has(self, name: str, sym: _Sym) -> bool:
        syms = self.resolve(name)
        return syms is not None and sym in syms

    def snapshot(self) -> _Frame:
        return dict(self._frames[-1])

    def set_current(self, frame: _Frame) -> None:
        self._frames[-1] = dict(frame)

    def merge_into_current(self, frames: Sequence[_Frame]) -> None:
        self.merge_at(len(self._frames) - 1, frames)

    def snapshot_stack(self) -> tuple[list[_Frame], list[_ScopeKind]]:
        return [dict(f) for f in self._frames], list(self._kinds)

    def restore_stack(self, frames: list[_Frame], kinds: list[_ScopeKind]) -> None:
        self._frames = [dict(f) for f in frames]
        self._kinds = list(kinds)


def _is_test_file(path: Path) -> bool:
    name = path.name
    return (
        "tests" in path.parts
        or name == "conftest.py"
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _extract_comments(source: str) -> tuple[dict[int, str], set[int]]:
    comments: dict[int, str] = {}
    code_lines: set[int] = set()
    non_code = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                comments[tok.start[0]] = tok.string
            elif tok.type not in non_code:
                code_lines.add(tok.start[0])
    except tokenize.TokenError:
        pass
    return comments, set(comments) - code_lines


def _has_justification_text(comment: str) -> bool:
    stripped = re.sub(r"[#\-:\s]+", " ", _STRIP_DIRECTIVES_RE.sub("", comment)).strip()
    return sum(ch.isalnum() for ch in stripped) >= 3


def _candidate_lines(start: int, end: int, comment_only: set[int]) -> list[int]:
    lines = list(range(start, end + 1))
    if (start - 1) in comment_only:
        lines.append(start - 1)
    return lines


def _has_hygiene_ignore(
    rule: str, start: int, end: int, comments: dict[int, str], comment_only: set[int]
) -> bool:
    for lineno in _candidate_lines(start, end, comment_only):
        match = _HYGIENE_IGNORE_RE.search(comments.get(lineno, ""))
        if match and rule in {r.strip() for r in match.group("rules").split(",")}:
            return True
    return False


def _has_nearby_justification(
    start: int, end: int, comments: dict[int, str], comment_only: set[int]
) -> bool:
    return any(
        _has_justification_text(comments.get(lineno, ""))
        for lineno in _candidate_lines(start, end, comment_only)
    )


def _in_scope(start: int, end: int, changed: set[int] | None) -> bool:
    return changed is None or any(line in changed for line in range(start, end + 1))


def _check_bare_ignores(
    path: Path, comments: dict[int, str], changed: set[int] | None
) -> list[Violation]:
    violations: list[Violation] = []
    for lineno, comment in sorted(comments.items()):
        if changed is not None and lineno not in changed:
            continue
        if not _IGNORE_DIRECTIVE_RE.search(comment):
            continue
        if not _INLINE_REASON_RE.search(_STRIP_DIRECTIVES_RE.sub("", comment)):
            violations.append(
                Violation(
                    path=path,
                    lineno=lineno,
                    rule="bare-ignore",
                    message=(
                        "Type ignore comment requires an inline justification "
                        "(`# reason: ...` or `-- ...`)."
                    ),
                )
            )
    return violations


def _iter_target_names(target: ast.expr) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _iter_target_names(elt)
    elif isinstance(target, ast.Starred):
        yield from _iter_target_names(target.value)


def _iter_pattern_names(pattern: ast.pattern) -> Iterator[str]:
    if isinstance(pattern, ast.MatchAs):
        if pattern.name:
            yield pattern.name
        if pattern.pattern is not None:
            yield from _iter_pattern_names(pattern.pattern)
    elif isinstance(pattern, ast.MatchStar):
        if pattern.name:
            yield pattern.name
    elif isinstance(pattern, ast.MatchSequence):
        for pat in pattern.patterns:
            yield from _iter_pattern_names(pat)
    elif isinstance(pattern, ast.MatchMapping):
        for pat in pattern.patterns:
            yield from _iter_pattern_names(pat)
        if pattern.rest:
            yield pattern.rest
    elif isinstance(pattern, ast.MatchClass):
        for pat in pattern.patterns:
            yield from _iter_pattern_names(pat)
        for pat in pattern.kwd_patterns:
            yield from _iter_pattern_names(pat)
    elif isinstance(pattern, ast.MatchOr):
        for pat in pattern.patterns:
            yield from _iter_pattern_names(pat)


def _base_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Subscript):
        return _base_name(expr.value)
    return None


def _looks_like_external_exception_name(name: str) -> bool:
    return (
        name in _BUILTIN_EXCEPTION_NAMES
        or name.endswith("Exception")
        or (
            name.endswith("Error")
            and not name.endswith(
                ("ErrorDict", "ErrorCode", "ErrorSchema", "ErrorResponse", "ErrorInfo")
            )
        )
    )


def _annotation_is_str(annotation: ast.expr | None) -> bool:
    if annotation is None:
        return False
    if isinstance(annotation, ast.Name):
        return annotation.id == "str"
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        return annotation.value.strip() in {"str", "str | None", "None | str"}
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        parts = [annotation.left, annotation.right]
        return any(_annotation_is_str(p) for p in parts) and all(
            _annotation_is_str(p) or (isinstance(p, ast.Constant) and p.value is None)
            for p in parts
        )
    if (
        isinstance(annotation, ast.Subscript)
        and _base_name(annotation.value) == "Optional"
    ):
        return _annotation_is_str(annotation.slice)
    return False


def _unwrap_normalizers(expr: ast.expr) -> ast.expr:
    """Strip walrus expressions and chained string normalizers (``.lower()`` etc.)."""
    cur = expr
    while True:
        if isinstance(cur, ast.NamedExpr):
            cur = cur.value
            continue
        if (
            isinstance(cur, ast.Call)
            and not cur.args
            and not cur.keywords
            and isinstance(cur.func, ast.Attribute)
            and cur.func.attr in _STR_NORMALIZERS
        ):
            cur = cur.func.value
            continue
        return cur


def _is_nonempty_str_operand(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, str) and expr.value != ""
    return isinstance(expr, ast.JoinedStr)


def _is_non_null_non_empty_operand(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return expr.value is not None and expr.value != ""
    return True


def _stmt_may_raise(stmt: ast.stmt) -> bool:
    """Return False for statements that cannot raise synchronously before sub-blocks."""
    if isinstance(stmt, (ast.Pass, ast.Break, ast.Continue, ast.Try, ast.TryStar)):
        return False
    if isinstance(stmt, ast.Return):
        return stmt.value is not None and not isinstance(stmt.value, ast.Constant)
    if isinstance(stmt, ast.Assign):
        return not (
            all(isinstance(t, ast.Name) for t in stmt.targets)
            and isinstance(stmt.value, ast.Constant)
        )
    if isinstance(stmt, ast.AnnAssign):
        return not (
            isinstance(stmt.target, ast.Name)
            and (stmt.value is None or isinstance(stmt.value, ast.Constant))
        )
    return True


class _HygieneVisitor(ast.NodeVisitor):
    """AST checker for Rules 2-5 with explicit control-flow exit channels."""

    def __init__(
        self,
        *,
        path: Path,
        comments: dict[int, str],
        comment_only: set[int],
        changed: set[int] | None,
    ) -> None:
        self._path = path
        self._comments = comments
        self._comment_only = comment_only
        self._changed = changed
        self._sym = _ScopeTable()
        self._imports_pydantic = False
        self._in_cond_depth = 0
        self._terminated = False
        self._loop_stack: list[_LoopChannels] = []
        self._try_stack: list[_TryChannels] = []
        self._loop_in: dict[tuple[tuple[str, ...], int], _Frame] = {}
        self._loop_dirty = False
        self._channel_path: tuple[str, ...] = ()
        self._deferred_callables: dict[
            tuple[tuple[str, ...], int], _DeferredCallable
        ] = {}
        self._gen_effects: dict[str, _Frame] = {}
        self._last_gen_effect: _Frame | None = None
        self._eager_gen = False
        self._seen_violations: set[Violation] = set()
        self.violations: list[Violation] = []

    def _run_fixpoint_scope(
        self, initial_frame: _Frame, body_fn: Callable[[], None]
    ) -> None:
        """Iterate a lexical scope until all loops converge, then analyze nested callables once."""
        saved = (
            self._loop_in,
            self._loop_dirty,
            self._channel_path,
            self._deferred_callables,
            self._gen_effects,
        )
        self._loop_in = {}
        self._loop_dirty = False
        self._channel_path = ()
        self._deferred_callables = {}
        self._gen_effects = {}
        try:
            while True:
                self._sym.set_current(initial_frame)
                self._loop_dirty = False
                self._gen_effects = {}
                body_fn()
                if not self._loop_dirty:
                    break
            deferred = list(self._deferred_callables.values())
        finally:
            (
                self._loop_in,
                self._loop_dirty,
                self._channel_path,
                self._deferred_callables,
                self._gen_effects,
            ) = saved

        if not deferred:
            return
        saved_stack = self._sym.snapshot_stack()
        saved_state = (
            self._in_cond_depth,
            self._terminated,
            self._loop_stack,
            self._try_stack,
        )
        try:
            for item in deferred:
                self._sym.restore_stack(item.frames, item.kinds)
                self._in_cond_depth = 0
                self._terminated = False
                self._loop_stack = []
                self._try_stack = []
                self._sym.push("func", item.param_frame)
                try:
                    if isinstance(item.node, ast.Lambda):
                        lam = item.node

                        def _run_lambda(n: ast.Lambda = lam) -> None:
                            self.visit(n.body)

                        self._run_fixpoint_scope(item.param_frame, _run_lambda)
                    else:
                        fn_body = item.node.body

                        def _run_fn(stmts: Sequence[ast.stmt] = fn_body) -> None:
                            self._visit_block(stmts)

                        self._run_fixpoint_scope(item.param_frame, _run_fn)
                finally:
                    self._sym.pop()
        finally:
            self._sym.restore_stack(*saved_stack)
            (
                self._in_cond_depth,
                self._terminated,
                self._loop_stack,
                self._try_stack,
            ) = saved_state

    def visit_Module(self, node: ast.Module) -> None:
        initial_frame = self._sym.snapshot()
        initial_pydantic = self._imports_pydantic

        def _body() -> None:
            self._imports_pydantic = initial_pydantic
            self._visit_block(node.body)

        self._run_fixpoint_scope(initial_frame, _body)

    def _add(self, node: ast.stmt | ast.expr, rule: str, message: str) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        if not _in_scope(start, end, self._changed):
            return
        if _has_hygiene_ignore(rule, start, end, self._comments, self._comment_only):
            return
        violation = Violation(path=self._path, lineno=start, rule=rule, message=message)
        if violation not in self._seen_violations:
            self._seen_violations.add(violation)
            self.violations.append(violation)

    def _record_throw_point(self, frame: _Frame | None = None) -> None:
        if not self._try_stack:
            return
        snap = (
            self._sym.snapshot_at(self._sym.walrus_target_index())
            if frame is None
            else frame
        )
        ctx = self._try_stack[-1]
        if ctx.capturing_throws:
            ctx.body_throws.append(snap)
        else:
            ctx.unhandled_throws.append(snap)

    def _record_return_exit(self, frame: _Frame | None = None) -> None:
        snap = self._sym.snapshot() if frame is None else frame
        for ctx in reversed(self._try_stack):
            if ctx.has_finally:
                ctx.returns.append(snap)
                return

    def _visit_block(self, stmts: Sequence[ast.stmt]) -> bool:
        """Visit ``stmts`` sequentially; return True if control falls through."""
        terminated = False
        for stmt in stmts:
            self._terminated = False
            if not terminated and _stmt_may_raise(stmt):
                self._record_throw_point()
            self.visit(stmt)
            if self._terminated:
                terminated = True
        self._terminated = terminated
        return not terminated

    def _is_mod_attr(self, expr: ast.expr, mod_sym: _Sym, attr: str) -> bool:
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == attr
            and isinstance(expr.value, ast.Name)
            and self._sym.has(expr.value.id, mod_sym)
        )

    def _is_typing_cast_call(self, node: ast.Call) -> bool:
        if isinstance(node.func, ast.Name):
            return self._sym.has(node.func.id, _Sym.TYPING_CAST)
        return self._is_mod_attr(node.func, _Sym.TYPING_MOD, "cast")

    def _is_pydantic_field_call(self, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        if isinstance(expr.func, ast.Name):
            return self._sym.has(expr.func.id, _Sym.PYDANTIC_FIELD)
        return self._is_mod_attr(expr.func, _Sym.PYDANTIC_MOD, "Field")

    def _is_private_attr_call(self, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        if isinstance(expr.func, ast.Name):
            return self._sym.has(expr.func.id, _Sym.PYDANTIC_PRIVATE_ATTR)
        return self._is_mod_attr(expr.func, _Sym.PYDANTIC_MOD, "PrivateAttr")

    def _is_annotated_subscript(self, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Subscript):
            return False
        if isinstance(expr.value, ast.Name):
            return self._sym.has(expr.value.id, _Sym.TYPING_ANNOTATED)
        return self._is_mod_attr(expr.value, _Sym.TYPING_MOD, "Annotated")

    def _is_classvar_or_final_annotation(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            try:
                parsed = ast.parse(expr.value, mode="eval").body
            except SyntaxError:
                return False
            return self._is_classvar_or_final_annotation(parsed)
        target = expr.value if isinstance(expr, ast.Subscript) else expr
        if isinstance(target, ast.Name):
            return self._sym.has(target.id, _Sym.TYPING_CLASSVAR)
        return self._is_mod_attr(target, _Sym.TYPING_MOD, "ClassVar") or (
            self._is_mod_attr(target, _Sym.TYPING_MOD, "Final")
        )

    def _is_pydantic_base_expr(self, expr: ast.expr) -> bool:
        unwrapped = expr.value if isinstance(expr, ast.Subscript) else expr
        if isinstance(unwrapped, ast.Name):
            syms = self._sym.resolve(unwrapped.id)
            if syms is not None:
                return _Sym.PYDANTIC_BASE in syms
            return self._imports_pydantic and unwrapped.id.endswith(
                ("Schema", "BaseModel", "BaseSettings")
            )
        if isinstance(unwrapped, ast.Attribute):
            if isinstance(unwrapped.value, ast.Name) and self._sym.has(
                unwrapped.value.id, _Sym.PYDANTIC_MOD
            ):
                return unwrapped.attr in _PYDANTIC_BASES
            return self._imports_pydantic and unwrapped.attr.endswith(
                ("Schema", "BaseModel", "BaseSettings")
            )
        return False

    def _is_pydantic_class(self, cls: ast.ClassDef) -> bool:
        if any(
            _base_name(d.func if isinstance(d, ast.Call) else d) == "dataclass"
            for d in cls.decorator_list
        ):
            return False
        base_names = [name for b in cls.bases if (name := _base_name(b)) is not None]
        if any(name in _NON_PYDANTIC_BASES for name in base_names):
            return False
        return any(self._is_pydantic_base_expr(b) for b in cls.bases)

    def _annotation_is_exception(self, annotation: ast.expr | None) -> bool:
        if annotation is None:
            return False
        if isinstance(annotation, ast.Name):
            syms = self._sym.resolve(annotation.id)
            if syms is not None:
                return _Sym.EXCEPTION_CLS in syms or _Sym.BASE_EXCEPTION_CLS in syms
            return _looks_like_external_exception_name(annotation.id)
        if isinstance(annotation, ast.Attribute):
            return _looks_like_external_exception_name(annotation.attr)
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            parts = [p.strip() for p in annotation.value.split("|")]
            non_none = [p for p in parts if p and p != "None"]
            if not non_none:
                return False
            for part in non_none:
                leaf = part.rsplit(".", 1)[-1]
                syms = self._sym.resolve(leaf)
                if syms is not None:
                    if (
                        _Sym.EXCEPTION_CLS not in syms
                        and _Sym.BASE_EXCEPTION_CLS not in syms
                    ):
                        return False
                elif not _looks_like_external_exception_name(leaf):
                    return False
            return True
        if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
            parts = [annotation.left, annotation.right]
            return any(self._annotation_is_exception(p) for p in parts) and all(
                self._annotation_is_exception(p)
                or (isinstance(p, ast.Constant) and p.value is None)
                for p in parts
            )
        if (
            isinstance(annotation, ast.Subscript)
            and _base_name(annotation.value) == "Optional"
        ):
            return self._annotation_is_exception(annotation.slice)
        return False

    def _is_str_of_exc(self, expr: ast.expr) -> bool:
        cur = _unwrap_normalizers(expr)
        if not (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Name)
            and cur.func.id == "str"
            and len(cur.args) == 1
            and not cur.keywords
            and isinstance(cur.args[0], ast.Name)
        ):
            return False
        name = cur.args[0].id
        syms = self._sym.resolve(name)
        if syms is not None:
            return _Sym.EXC_VAR in syms
        return name in _ERR_STR_VARS

    def _is_error_string_expr(
        self, expr: ast.expr, *, allow_untyped_err: bool = False
    ) -> bool:
        if self._is_str_of_exc(expr):
            return True
        cur = _unwrap_normalizers(expr)
        if not isinstance(cur, ast.Name):
            return False
        name = cur.id
        syms = self._sym.resolve(name)
        if syms is not None:
            return _Sym.ERR_STR_VAR in syms
        if name in _EXPLICIT_ERR_MSG_VARS:
            return True
        return allow_untyped_err and name == "err"

    def _classify_param(self, name: str, annotation: ast.expr | None) -> _Sym:
        if annotation is not None:
            if self._annotation_is_exception(annotation):
                return _Sym.EXC_VAR
            if name in _ERR_STR_ANNOTATED_VARS and _annotation_is_str(annotation):
                return _Sym.ERR_STR_VAR
            return _Sym.OTHER
        if name in {"e", "exc"}:
            return _Sym.EXC_VAR
        if name in _EXPLICIT_ERR_MSG_VARS:
            return _Sym.ERR_STR_VAR
        return _Sym.OTHER

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            if alias.name in {"typing", "typing_extensions"}:
                self._sym.bind(local, _Sym.TYPING_MOD)
            elif alias.name == "builtins":
                self._sym.bind(local, _Sym.BUILTINS_MOD)
            elif alias.name == "contextlib":
                self._sym.bind(local, _Sym.CONTEXTLIB_MOD)
            elif alias.name.startswith(
                ("pydantic", "pydantic_settings", "tracecat.core.schemas")
            ):
                self._sym.bind(local, _Sym.PYDANTIC_MOD)
                self._imports_pydantic = True
            else:
                self._sym.bind(local, _Sym.OTHER)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        is_typing = mod in {"typing", "typing_extensions"}
        is_builtins = mod == "builtins"
        is_contextlib = mod == "contextlib"
        is_pydantic_mod = mod.startswith(
            ("pydantic", "pydantic_settings", "tracecat.core.schemas")
        )
        is_schema_mod = is_pydantic_mod or mod.endswith(".schemas") or mod == "schemas"
        if is_schema_mod:
            self._imports_pydantic = True
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            if is_typing and alias.name == "cast":
                self._sym.bind(local, _Sym.TYPING_CAST)
            elif is_typing and alias.name == "Annotated":
                self._sym.bind(local, _Sym.TYPING_ANNOTATED)
            elif is_typing and alias.name in {"ClassVar", "Final"}:
                self._sym.bind(local, _Sym.TYPING_CLASSVAR)
            elif is_builtins and alias.name == "BaseException":
                self._sym.bind(local, _Sym.BASE_EXCEPTION_CLS)
            elif is_contextlib and alias.name == "suppress":
                self._sym.bind(local, _Sym.SUPPRESS_CM)
            elif is_pydantic_mod and alias.name in _PYDANTIC_BASES:
                self._sym.bind(local, _Sym.PYDANTIC_BASE)
            elif is_pydantic_mod and alias.name == "Field":
                self._sym.bind(local, _Sym.PYDANTIC_FIELD)
            elif is_pydantic_mod and alias.name == "PrivateAttr":
                self._sym.bind(local, _Sym.PYDANTIC_PRIVATE_ATTR)
            elif is_schema_mod and alias.name.endswith(
                ("Schema", "BaseModel", "BaseSettings")
            ):
                self._sym.bind(local, _Sym.PYDANTIC_BASE)
            elif _looks_like_external_exception_name(alias.name):
                self._sym.bind(local, _Sym.EXCEPTION_CLS)
            else:
                self._sym.bind(local, _Sym.OTHER)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._sym.bind(node.name, _Sym.OTHER)
        for dec in node.decorator_list:
            self.visit(dec)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        if node.returns is not None:
            self.visit(node.returns)

        param_frame: _Frame = {}
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                self.visit(arg.annotation)
            param_frame[arg.arg] = frozenset(
                {self._classify_param(arg.arg, arg.annotation)}
            )
        if node.args.vararg:
            if node.args.vararg.annotation is not None:
                self.visit(node.args.vararg.annotation)
            param_frame[node.args.vararg.arg] = frozenset({_Sym.OTHER})
        if node.args.kwarg:
            if node.args.kwarg.annotation is not None:
                self.visit(node.args.kwarg.annotation)
            param_frame[node.args.kwarg.arg] = frozenset({_Sym.OTHER})

        frames, kinds = self._sym.snapshot_stack()
        self._deferred_callables[(self._channel_path, id(node))] = _DeferredCallable(
            node=node,
            param_frame=param_frame,
            frames=frames,
            kinds=kinds,
        )

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        param_frame: _Frame = {
            arg.arg: frozenset({self._classify_param(arg.arg, None)})
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        }
        if node.args.vararg:
            param_frame[node.args.vararg.arg] = frozenset({_Sym.OTHER})
        if node.args.kwarg:
            param_frame[node.args.kwarg.arg] = frozenset({_Sym.OTHER})

        frames, kinds = self._sym.snapshot_stack()
        self._deferred_callables[(self._channel_path, id(node))] = _DeferredCallable(
            node=node,
            param_frame=param_frame,
            frames=frames,
            kinds=kinds,
        )

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        """Short-circuiting ``and``/``or``: later operands may be skipped."""
        if not node.values:
            return
        idx = self._sym.walrus_target_index()
        self.visit(node.values[0])
        frames: list[_Frame] = [self._sym.snapshot_at(idx)]
        for val in node.values[1:]:
            self.visit(val)
            frames.append(self._sym.snapshot_at(idx))
        if len(frames) > 1:
            self._sym.merge_at(idx, frames)

    def _is_suppress_cm_expr(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return self._sym.has(expr.id, _Sym.SUPPRESS_CM)
        return self._is_mod_attr(expr, _Sym.CONTEXTLIB_MOD, "suppress")

    def _classify_rhs(self, expr: ast.expr) -> _Sym:
        if self._is_error_string_expr(expr):
            return _Sym.ERR_STR_VAR
        if self._expr_catches_base_exception(expr):
            return _Sym.BASE_EXCEPTION_CLS
        if self._is_suppress_cm_expr(expr):
            return _Sym.SUPPRESS_CM
        if isinstance(expr, ast.Name):
            syms = self._sym.resolve(expr.id)
            if syms == frozenset({_Sym.BUILTINS_MOD}):
                return _Sym.BUILTINS_MOD
            if syms == frozenset({_Sym.CONTEXTLIB_MOD}):
                return _Sym.CONTEXTLIB_MOD
        return _Sym.OTHER

    def _update_gen_effect_binding(
        self, name: str, value: ast.expr, gen_effect: _Frame | None
    ) -> None:
        if isinstance(value, ast.GeneratorExp):
            if gen_effect is not None:
                self._gen_effects[name] = gen_effect
            else:
                self._gen_effects.pop(name, None)
        elif isinstance(value, ast.Name) and value.id in self._gen_effects:
            self._gen_effects[name] = self._gen_effects[value.id]
        else:
            self._gen_effects.pop(name, None)

    def _consume_expr(self, expr: ast.expr) -> None:
        if isinstance(expr, ast.GeneratorExp):
            prev = self._eager_gen
            self._eager_gen = True
            try:
                self.visit(expr)
            finally:
                self._eager_gen = prev
            return
        self.visit(expr)
        if isinstance(expr, ast.Name) and expr.id in self._gen_effects:
            idx = self._sym.walrus_target_index()
            cur = self._sym.snapshot_at(idx)
            self._sym.merge_at(idx, (cur, self._gen_effects[expr.id]))

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._last_gen_effect = None
        self.visit(node.value)
        gen_effect = self._last_gen_effect
        self._sym.bind_walrus(node.target.id, self._classify_rhs(node.value))
        self._update_gen_effect_binding(node.target.id, node.value, gen_effect)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._last_gen_effect = None
        self.visit(node.value)
        gen_effect = self._last_gen_effect
        rhs_sym = self._classify_rhs(node.value)
        bound_any = False
        for target in node.targets:
            if bound_any and not isinstance(target, ast.Name):
                self._record_throw_point()
            self.visit(target)
            if isinstance(target, ast.Name):
                self._sym.bind(target.id, rhs_sym)
                self._update_gen_effect_binding(target.id, node.value, gen_effect)
                bound_any = True
            else:
                for name in _iter_target_names(target):
                    self._sym.bind(name, _Sym.OTHER)
                    self._gen_effects.pop(name, None)
                    bound_any = True

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.annotation)
        self._last_gen_effect = None
        if node.value is not None:
            self.visit(node.value)
        gen_effect = self._last_gen_effect
        self.visit(node.target)
        if not isinstance(node.target, ast.Name):
            return
        name = node.target.id
        if node.value is None:
            # Bare `msg: str` does not overwrite an existing runtime binding.
            if self._sym.in_current_frame(name):
                return
            if self._annotation_is_exception(node.annotation):
                self._sym.bind(name, _Sym.EXC_VAR)
            elif name in _ERR_STR_ANNOTATED_VARS and _annotation_is_str(
                node.annotation
            ):
                self._sym.bind(name, _Sym.ERR_STR_VAR)
            return
        rhs_sym = self._classify_rhs(node.value)
        if rhs_sym != _Sym.OTHER:
            self._sym.bind(name, rhs_sym)
        elif self._annotation_is_exception(node.annotation):
            self._sym.bind(name, _Sym.EXC_VAR)
        elif name in _ERR_STR_ANNOTATED_VARS and _annotation_is_str(node.annotation):
            self._sym.bind(name, _Sym.ERR_STR_VAR)
        else:
            self._sym.bind(name, _Sym.OTHER)
        self._update_gen_effect_binding(name, node.value, gen_effect)

    def visit_Return(self, node: ast.Return) -> None:
        if node.value is not None:
            self.visit(node.value)
        self._record_return_exit()
        self._terminated = True

    def visit_Raise(self, node: ast.Raise) -> None:
        if node.exc is not None:
            self.visit(node.exc)
        if node.cause is not None:
            self.visit(node.cause)
        self._record_throw_point()
        self._terminated = True

    def visit_Break(self, node: ast.Break) -> None:
        if self._loop_stack:
            self._loop_stack[-1].breaks.append(self._sym.snapshot())
        self._terminated = True

    def visit_Continue(self, node: ast.Continue) -> None:
        if self._loop_stack:
            self._loop_stack[-1].continues.append(self._sym.snapshot())
        self._terminated = True

    def _visit_loop(
        self,
        node: ast.For | ast.AsyncFor | ast.While,
        body: Sequence[ast.stmt],
        orelse: Sequence[ast.stmt],
        *,
        target: ast.expr | None = None,
        test: ast.expr | None = None,
    ) -> None:
        key = (self._channel_path, id(node))
        prev = self._loop_in.get(key)
        cur = self._sym.snapshot()
        if prev is not None:
            self._sym.merge_into_current((prev, cur))
        entry = self._sym.snapshot()

        if test is not None:
            self._in_cond_depth += 1
            try:
                self.visit(test)
            finally:
                self._in_cond_depth -= 1
            after_test = self._sym.snapshot()
        else:
            after_test = entry

        channels = _LoopChannels()
        self._loop_stack.append(channels)
        try:
            if target is not None:
                self.visit(target)
                for name in _iter_target_names(target):
                    self._sym.bind(name, _Sym.OTHER)
            body_falls_through = self._visit_block(body)
            after_body = self._sym.snapshot()
        finally:
            self._loop_stack.pop()

        loop_back: list[_Frame] = [entry, *channels.continues]
        if body_falls_through:
            loop_back.append(after_body)
        self._sym.merge_into_current(loop_back)
        next_entry = self._sym.snapshot()

        if prev is None:
            if next_entry != cur:
                self._loop_in[key] = next_entry
                self._loop_dirty = True
        elif next_entry != prev:
            self._loop_in[key] = next_entry
            self._loop_dirty = True

        # Paths completing the loop normally (0 iterations, fallthrough, or continue).
        normal_exit: list[_Frame] = [after_test] if test is not None else [next_entry]

        if orelse:
            self._sym.merge_into_current(normal_exit)
            else_falls_through = self._visit_block(orelse)
            post_loop: list[_Frame] = [*channels.breaks]
            if else_falls_through:
                post_loop.append(self._sym.snapshot())
            if post_loop:
                self._sym.merge_into_current(post_loop)
                self._terminated = False
            else:
                self._terminated = True
        else:
            post_loop = [*normal_exit, *channels.breaks]
            self._sym.merge_into_current(post_loop)
            self._terminated = False

    def visit_For(self, node: ast.For) -> None:
        self._consume_expr(node.iter)
        self._visit_loop(node, node.body, node.orelse, target=node.target)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._consume_expr(node.iter)
        self._visit_loop(node, node.body, node.orelse, target=node.target)

    def visit_While(self, node: ast.While) -> None:
        self._visit_loop(node, node.body, node.orelse, test=node.test)

    def _with_item_suppress_kind(
        self, expr: ast.expr
    ) -> Literal["none", "partial", "catchall"]:
        if not isinstance(expr, ast.Call) or not self._is_suppress_cm_expr(expr.func):
            return "none"
        if any(self._expr_catches_base_exception(arg) for arg in expr.args):
            return "catchall"
        return "partial"

    def _visit_with(self, node: ast.With | ast.AsyncWith) -> None:
        suppress_kind: Literal["none", "partial", "catchall"] = "none"
        for item in node.items:
            kind = self._with_item_suppress_kind(item.context_expr)
            if kind == "catchall" or (kind == "partial" and suppress_kind == "none"):
                suppress_kind = kind
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self.visit(item.optional_vars)
                for name in _iter_target_names(item.optional_vars):
                    self._sym.bind(name, _Sym.OTHER)
        if suppress_kind == "none":
            self._visit_block(node.body)
            return

        ctx = _TryChannels(has_finally=False)
        self._try_stack.append(ctx)
        try:
            body_ok = self._visit_block(node.body)
            after_body = self._sym.snapshot()
        finally:
            self._try_stack.pop()

        if suppress_kind != "catchall":
            for frame in ctx.body_throws:
                self._record_throw_point(frame)

        live: list[_Frame] = [*ctx.body_throws]
        if body_ok:
            live.append(after_body)
        if live:
            self._sym.merge_into_current(live)
            self._terminated = False
        else:
            self._terminated = True

    def visit_With(self, node: ast.With) -> None:
        self._visit_with(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._visit_with(node)

    def _visit_comprehension_expr(
        self,
        node: ast.AST,
        generators: Sequence[ast.comprehension],
        elts: Sequence[ast.expr],
        *,
        eager: bool = True,
    ) -> None:
        if generators:
            self._consume_expr(generators[0].iter)
        walrus_idx = self._sym.walrus_target_index()
        cur = self._sym.snapshot_at(walrus_idx)

        if not eager:
            # Lazy generator construction evaluates only the first iterable immediately;
            # check its body for violations without mutating the enclosing scope or
            # recording synthetic throw points in an enclosing `try`.
            saved_try = self._try_stack
            self._try_stack = []
            self._sym.push("comp")
            try:
                for idx, gen in enumerate(generators):
                    if idx > 0:
                        self._consume_expr(gen.iter)
                    self.visit(gen.target)
                    for name in _iter_target_names(gen.target):
                        self._sym.bind(name, _Sym.OTHER)
                    for cond in gen.ifs:
                        self._in_cond_depth += 1
                        try:
                            self.visit(cond)
                        finally:
                            self._in_cond_depth -= 1
                for elt in elts:
                    self.visit(elt)
            finally:
                self._sym.pop()
                self._try_stack = saved_try
            after_lazy = self._sym.snapshot_at(walrus_idx)
            self._sym.set_at(walrus_idx, cur)
            self._last_gen_effect = after_lazy if after_lazy != cur else None
            return

        key = (self._channel_path, id(node))
        prev = self._loop_in.get(key)
        if prev is not None:
            self._sym.merge_at(walrus_idx, (prev, cur))
        entry = self._sym.snapshot_at(walrus_idx)

        self._sym.push("comp")
        try:
            for idx, gen in enumerate(generators):
                if idx > 0:
                    self._consume_expr(gen.iter)
                self.visit(gen.target)
                for name in _iter_target_names(gen.target):
                    self._sym.bind(name, _Sym.OTHER)
                for cond in gen.ifs:
                    self._in_cond_depth += 1
                    try:
                        self.visit(cond)
                    finally:
                        self._in_cond_depth -= 1
            for elt in elts:
                self.visit(elt)
        finally:
            self._sym.pop()

        after = self._sym.snapshot_at(walrus_idx)
        self._sym.merge_at(walrus_idx, (entry, after))
        next_entry = self._sym.snapshot_at(walrus_idx)
        if prev is None:
            if next_entry != cur:
                self._loop_in[key] = next_entry
                self._loop_dirty = True
        elif next_entry != prev:
            self._loop_in[key] = next_entry
            self._loop_dirty = True

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension_expr(node, node.generators, (node.elt,))

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension_expr(node, node.generators, (node.elt,))

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension_expr(
            node, node.generators, (node.elt,), eager=self._eager_gen
        )

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension_expr(node, node.generators, (node.key, node.value))

    def visit_Starred(self, node: ast.Starred) -> None:
        self._consume_expr(node.value)

    def visit_YieldFrom(self, node: ast.YieldFrom) -> None:
        self._consume_expr(node.value)
        self._record_throw_point()

    def _visit_handler(self, node: ast.ExceptHandler) -> bool:
        if node.type is not None:
            self.visit(node.type)
        before = self._sym.snapshot()
        prev = before.get(node.name) if node.name else None
        if node.name:
            self._sym.bind(node.name, _Sym.EXC_VAR)
        try:
            falls_through = self._visit_block(node.body)
        finally:
            if node.name:
                cur = self._sym.snapshot()
                if prev is not None:
                    cur[node.name] = prev
                else:
                    cur.pop(node.name, None)
                self._sym.set_current(cur)
        return falls_through

    def _compare_flags_error_string(self, sub: ast.Compare) -> bool:
        left = sub.left
        for op, comp in zip(sub.ops, sub.comparators, strict=False):
            if isinstance(op, (ast.In, ast.NotIn)) and (
                self._is_error_string_expr(comp) or self._is_error_string_expr(left)
            ):
                return True
            if isinstance(op, (ast.Eq, ast.NotEq)):
                if (
                    self._is_str_of_exc(left) and _is_non_null_non_empty_operand(comp)
                ) or (
                    self._is_str_of_exc(comp) and _is_non_null_non_empty_operand(left)
                ):
                    return True
                if (
                    self._is_error_string_expr(left) and _is_nonempty_str_operand(comp)
                ) or (
                    self._is_error_string_expr(comp) and _is_nonempty_str_operand(left)
                ):
                    return True
            left = comp
        return False

    def visit_Compare(self, node: ast.Compare) -> None:
        if self._in_cond_depth > 0 and self._compare_flags_error_string(node):
            self._add(node, "error-string-control-flow", _ERR_FLOW_MSG)
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self._in_cond_depth += 1
        try:
            self.visit(node.test)
        finally:
            self._in_cond_depth -= 1

        before = self._sym.snapshot()
        body_ok = self._visit_block(node.body)
        after_body = self._sym.snapshot()

        self._sym.set_current(before)
        else_ok = self._visit_block(node.orelse)
        after_else = self._sym.snapshot()

        live: list[_Frame] = []
        if body_ok:
            live.append(after_body)
        if else_ok:
            live.append(after_else)
        if live:
            self._sym.merge_into_current(live)
            self._terminated = False
        else:
            self._terminated = True

    def _expr_catches_base_exception(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return self._sym.resolve(expr.id) == frozenset({_Sym.BASE_EXCEPTION_CLS})
        if isinstance(expr, ast.Attribute):
            return (
                expr.attr == "BaseException"
                and isinstance(expr.value, ast.Name)
                and self._sym.resolve(expr.value.id) == frozenset({_Sym.BUILTINS_MOD})
            )
        if isinstance(expr, ast.Tuple):
            return any(self._expr_catches_base_exception(elt) for elt in expr.elts)
        return False

    def _is_catchall_handler(self, handler: ast.ExceptHandler) -> bool:
        return handler.type is None or self._expr_catches_base_exception(handler.type)

    def _run_finally_channel(
        self, channel: str, finalbody: Sequence[ast.stmt], frames: Sequence[_Frame]
    ) -> tuple[bool, _Frame]:
        prev_path = self._channel_path
        self._channel_path = (*prev_path, channel)
        try:
            self._sym.merge_into_current(frames)
            ok = self._visit_block(finalbody)
            return ok, self._sym.snapshot()
        finally:
            self._channel_path = prev_path

    def _visit_try(self, node: ast.Try | ast.TryStar) -> None:
        before = self._sym.snapshot()
        has_finally = bool(node.finalbody)
        ctx = _TryChannels(has_finally=has_finally)
        try_loop: _LoopChannels | None = (
            _LoopChannels() if has_finally and self._loop_stack else None
        )
        self._try_stack.append(ctx)
        if try_loop is not None:
            self._loop_stack.append(try_loop)
        try:
            try_ok = self._visit_block(node.body)
            after_try = self._sym.snapshot()
            ctx.capturing_throws = False

            live: list[_Frame] = []
            if node.orelse:
                if try_ok:
                    self._sym.set_current(after_try)
                    else_ok = self._visit_block(node.orelse)
                    if else_ok:
                        live.append(self._sym.snapshot())
            elif try_ok:
                live.append(after_try)

            self._sym.merge_into_current(ctx.body_throws or [before])
            handler_entry = self._sym.snapshot()
            has_catchall = False
            if isinstance(node, ast.TryStar):
                # Multiple `except*` handlers can run sequentially on one ExceptionGroup,
                # even when an earlier handler raises.
                cur_entry = handler_entry
                for handler in node.handlers:
                    self._sym.set_current(cur_entry)
                    if self._is_catchall_handler(handler):
                        has_catchall = True
                    falls_through = self._visit_handler(handler)
                    after_h = self._sym.snapshot()
                    if falls_through:
                        live.append(after_h)
                    self._sym.merge_into_current((cur_entry, after_h))
                    cur_entry = self._sym.snapshot()
            else:
                for handler in node.handlers:
                    self._sym.set_current(handler_entry)
                    if self._is_catchall_handler(handler):
                        has_catchall = True
                    if self._visit_handler(handler):
                        live.append(self._sym.snapshot())
        finally:
            if try_loop is not None:
                self._loop_stack.pop()
            self._try_stack.pop()

        escaping_throws: list[_Frame] = [*ctx.unhandled_throws]
        if not has_catchall:
            escaping_throws.extend(ctx.body_throws)

        if not has_finally:
            for frame in escaping_throws:
                self._record_throw_point(frame)
            if live:
                self._sym.merge_into_current(live)
                self._terminated = False
            else:
                self._terminated = True
            return

        # Run ``finally`` per exit channel so abrupt/throw provenance never leaks
        # into normal continuation while loop exits and outer ``try`` blocks see
        # assignments performed inside ``finally``.
        normal_ok = False
        normal_after: _Frame | None = None
        if live:
            normal_ok, normal_after = self._run_finally_channel(
                "normal", node.finalbody, live
            )

        if try_loop is not None:
            if try_loop.breaks:
                break_ok, break_after = self._run_finally_channel(
                    "break", node.finalbody, try_loop.breaks
                )
                if break_ok:
                    self._loop_stack[-1].breaks.append(break_after)
            if try_loop.continues:
                cont_ok, cont_after = self._run_finally_channel(
                    "continue", node.finalbody, try_loop.continues
                )
                if cont_ok:
                    self._loop_stack[-1].continues.append(cont_after)

        if self._try_stack:
            if ctx.returns:
                ret_ok, ret_after = self._run_finally_channel(
                    "return", node.finalbody, ctx.returns
                )
                if ret_ok:
                    self._record_return_exit(ret_after)
            if escaping_throws:
                throw_ok, throw_after = self._run_finally_channel(
                    "throw", node.finalbody, escaping_throws
                )
                if throw_ok:
                    self._record_throw_point(throw_after)
        else:
            abrupt = [*ctx.returns, *escaping_throws]
            if abrupt:
                self._run_finally_channel("abrupt", node.finalbody, abrupt)

        if normal_ok and normal_after is not None:
            self._sym.set_current(normal_after)
            self._terminated = False
        else:
            self._terminated = True

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_try(node)

    def visit_TryStar(self, node: ast.TryStar) -> None:
        self._visit_try(node)

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        fallthrough = self._sym.snapshot()
        live: list[_Frame] = []
        has_irrefutable = False
        for case in node.cases:
            self._sym.set_current(fallthrough)
            self.visit(case.pattern)
            for name in _iter_pattern_names(case.pattern):
                self._sym.bind(name, _Sym.OTHER)
            pattern_irrefutable = (
                isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None
            )
            after_guard: _Frame | None = None
            if case.guard is not None:
                self._in_cond_depth += 1
                try:
                    self.visit(case.guard)
                finally:
                    self._in_cond_depth -= 1
                after_guard = self._sym.snapshot()
            if self._visit_block(case.body):
                live.append(self._sym.snapshot())
            if case.guard is not None and after_guard is not None:
                if pattern_irrefutable:
                    fallthrough = after_guard
                else:
                    self._sym.merge_into_current((fallthrough, after_guard))
                    fallthrough = self._sym.snapshot()
            elif pattern_irrefutable:
                has_irrefutable = True
        if not has_irrefutable:
            live.append(fallthrough)
        if live:
            self._sym.merge_into_current(live)
            self._terminated = False
        else:
            self._terminated = True

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._in_cond_depth += 1
        try:
            self.visit(node.test)
        finally:
            self._in_cond_depth -= 1
        idx = self._sym.walrus_target_index()
        before = self._sym.snapshot_at(idx)
        self.visit(node.body)
        after_body = self._sym.snapshot_at(idx)
        self._sym.set_at(idx, before)
        self.visit(node.orelse)
        after_else = self._sym.snapshot_at(idx)
        self._sym.merge_at(idx, (after_body, after_else))

    def visit_Call(self, node: ast.Call) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        if (
            self._in_cond_depth > 0
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _STR_MATCH_METHODS
            and self._is_error_string_expr(node.func.value, allow_untyped_err=True)
        ):
            self._add(node, "error-string-control-flow", _ERR_FLOW_MSG)
        if _in_scope(start, end, self._changed):
            if self._is_typing_cast_call(node):
                if not _has_nearby_justification(
                    start, end, self._comments, self._comment_only
                ):
                    self._add(
                        node,
                        "unjustified-cast",
                        "typing.cast(...) requires an inline or immediately preceding justification comment.",
                    )
            elif isinstance(node.func, ast.Name) and node.func.id == "getattr":
                if not _has_nearby_justification(
                    start, end, self._comments, self._comment_only
                ):
                    self._add(
                        node,
                        "unjustified-getattr",
                        "getattr(...) requires an inline or immediately preceding justification comment (see tracecat/AGENTS.md).",
                    )
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "mappings"
                and not node.args
                and not node.keywords
            ):
                self._add(
                    node,
                    "sqlalchemy-mappings",
                    "Avoid SQLAlchemy .mappings(); use .tuples().all() instead (see tracecat/AGENTS.md).",
                )
        self.visit(node.func)
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.attr in {"__next__", "send"}
            and node.func.value.id in self._gen_effects
        ):
            idx = self._sym.walrus_target_index()
            cur = self._sym.snapshot_at(idx)
            self._sym.merge_at(idx, (cur, self._gen_effects[node.func.value.id]))
        for arg in node.args:
            self._consume_expr(arg)
        for kw in node.keywords:
            self._consume_expr(kw.value)
        self._record_throw_point()

    def visit_BinOp(self, node: ast.BinOp) -> None:
        self.generic_visit(node)
        self._record_throw_point()

    def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
        self.generic_visit(node)
        self._record_throw_point()

    def visit_Subscript(self, node: ast.Subscript) -> None:
        self.generic_visit(node)
        self._record_throw_point()

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.generic_visit(node)
        self._record_throw_point()

    def visit_Await(self, node: ast.Await) -> None:
        self.generic_visit(node)
        self._record_throw_point()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)

        is_pydantic = self._is_pydantic_class(node)
        is_exc = any(self._annotation_is_exception(base) for base in node.bases)
        if is_pydantic:
            self._sym.bind(node.name, _Sym.PYDANTIC_BASE)
        elif is_exc:
            self._sym.bind(node.name, _Sym.EXCEPTION_CLS)
        else:
            self._sym.bind(node.name, _Sym.NON_EXCEPTION_CLS)

        saved = (
            self._in_cond_depth,
            self._terminated,
            self._loop_stack,
            self._try_stack,
        )
        self._in_cond_depth = 0
        self._terminated = False
        self._loop_stack = []
        self._try_stack = []

        def _class_body() -> None:
            for stmt in node.body:
                if is_pydantic and isinstance(stmt, ast.AnnAssign):
                    self._check_pydantic_field(stmt)
                self.visit(stmt)

        self._sym.push("class")
        try:
            self._run_fixpoint_scope({}, _class_body)
        finally:
            self._sym.pop()
            (
                self._in_cond_depth,
                self._terminated,
                self._loop_stack,
                self._try_stack,
            ) = saved

    def _has_positional_field_default(self, expr: ast.expr) -> bool:
        if not self._is_pydantic_field_call(expr):
            return False
        if not isinstance(expr, ast.Call) or not expr.args:
            return False
        return not (
            len(expr.args) == 1
            and isinstance(expr.args[0], ast.Constant)
            and expr.args[0].value is Ellipsis
        )

    def _check_annotated_field_metadata(self, stmt: ast.AnnAssign, name: str) -> bool:
        ann = stmt.annotation
        if not (
            self._is_annotated_subscript(ann)
            and isinstance(ann, ast.Subscript)
            and isinstance(ann.slice, ast.Tuple)
        ):
            return False
        for meta in ann.slice.elts[1:]:
            if self._has_positional_field_default(meta):
                self._add(
                    stmt,
                    "pydantic-positional-default",
                    f"Pydantic field `{name}` uses a positional default in Annotated[..., Field(...)]; "
                    "use Field(default=...) instead (see tracecat/AGENTS.md).",
                )
                return True
        return False

    def _check_pydantic_field(self, stmt: ast.AnnAssign) -> None:
        if not isinstance(stmt.target, ast.Name):
            return
        name = stmt.target.id
        if (
            name == "model_config"
            or name.startswith("_")
            or self._is_classvar_or_final_annotation(stmt.annotation)
        ):
            return
        if self._check_annotated_field_metadata(stmt, name):
            return
        if stmt.value is None or self._is_private_attr_call(stmt.value):
            return
        if self._is_pydantic_field_call(stmt.value):
            if self._has_positional_field_default(stmt.value):
                self._add(
                    stmt,
                    "pydantic-positional-default",
                    f"Pydantic field `{name}` uses a positional default in Field(...); "
                    "use Field(default=...) instead (see tracecat/AGENTS.md).",
                )
            return
        self._add(
            stmt,
            "pydantic-positional-default",
            f"Pydantic field `{name}` uses a bare default; "
            "use Field(default=...) or Field(default_factory=...) instead "
            "(see tracecat/AGENTS.md).",
        )


def check_source(
    path: Path, source: str, changed_lines: set[int] | None = None
) -> list[Violation]:
    """Check Python ``source`` at ``path``, optionally scoped to ``changed_lines``."""
    comments, comment_only = _extract_comments(source)
    violations = _check_bare_ignores(path, comments, changed_lines)
    if _is_test_file(path):
        return violations
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return violations
    visitor = _HygieneVisitor(
        path=path,
        comments=comments,
        comment_only=comment_only,
        changed=changed_lines,
    )
    visitor.visit(tree)
    violations.extend(visitor.violations)
    violations.sort(key=lambda v: (v.lineno, v.rule))
    return violations


def _unquote_git_path(raw: str) -> str:
    """Decode git C-quoted diff paths (e.g. ``"b/foo\\"bar.py"`` -> ``b/foo"bar.py``)."""
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        inner = raw[1:-1]
        buf = bytearray()
        pos = 0
        for match in _GIT_ESCAPE_RE.finditer(inner):
            buf.extend(inner[pos : match.start()].encode("utf-8"))
            esc = match.group(1)
            if esc in _GIT_SIMPLE_ESCAPES:
                buf.extend(_GIT_SIMPLE_ESCAPES[esc].encode("utf-8"))
            else:
                buf.append(int(esc, 8))
            pos = match.end()
        buf.extend(inner[pos:].encode("utf-8"))
        return buf.decode("utf-8")
    return raw


def parse_unified_diff(diff_text: str) -> dict[Path, set[int]]:
    """Parse ``git diff --unified=0`` output into ``{path: added_line_numbers}``.

    Splits strictly on LF (never ``str.splitlines()``) and tracks file-header vs
    hunk-body state with line counts so added source lines containing ``++ ``,
    ``\\f``, ``\\r``, or U+2028/U+2029 cannot spoof Git diff headers.
    """
    changed: dict[Path, set[int]] = {}
    current: Path | None = None
    in_header = False
    rem_old = 0
    rem_new = 0

    for raw_line in diff_text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if rem_old > 0 or rem_new > 0:
            if line.startswith("+"):
                rem_new = max(0, rem_new - 1)
            elif line.startswith("-"):
                rem_old = max(0, rem_old - 1)
            elif line.startswith(" "):
                rem_old = max(0, rem_old - 1)
                rem_new = max(0, rem_new - 1)
            continue

        if line.startswith("diff --git "):
            current = None
            in_header = True
            continue
        if not in_header and current is None and line.startswith("--- "):
            in_header = True
            continue
        if in_header:
            if line.startswith("+++ "):
                target = _unquote_git_path(line[4:].strip())
                if target == "/dev/null":
                    current = None
                else:
                    current = Path(target[2:] if target.startswith("b/") else target)
                    changed.setdefault(current, set())
                continue
            if line.startswith("@@ "):
                in_header = False
            else:
                continue

        if current is not None and line.startswith("@@ "):
            match = _HUNK_HEADER_RE.match(line)
            if match:
                old_count = int(match.group(2)) if match.group(2) is not None else 1
                new_start = int(match.group(3))
                new_count = int(match.group(4)) if match.group(4) is not None else 1
                rem_old = old_count
                rem_new = new_count
                if new_count > 0:
                    changed[current].update(range(new_start, new_start + new_count))
    return changed


def _run_git(args: Sequence[str], *, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, check=True
    ).stdout.decode("utf-8")


def _repo_root() -> Path:
    return Path(_run_git(["rev-parse", "--show-toplevel"]).strip())


def _changed_lines_from_diff(revspec: str) -> tuple[Path, dict[Path, set[int]]]:
    if revspec.startswith("-"):
        raise ValueError(f"Invalid git diff revision spec: {revspec!r}")
    root = _repo_root()
    diff = _run_git(
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--text",
            "--unified=0",
            "--no-color",
            "--diff-filter=ACMRT",
            revspec,
            "--",
            "*.py",
        ],
        cwd=root,
    )
    return root, parse_unified_diff(diff)


def _changed_lines_for_staged_files(
    paths: Sequence[Path],
) -> tuple[Path, dict[Path, set[int]]]:
    py_paths = [str(p) for p in paths if p.suffix == ".py"]
    root = _repo_root()
    if not py_paths:
        return root, {}
    diff = _run_git(
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--cached",
            "--text",
            "--unified=0",
            "--no-color",
            "--diff-filter=ACMRT",
            "--",
            *py_paths,
        ],
        cwd=root,
    )
    return root, parse_unified_diff(diff)


def _check_file(
    path: Path, changed_lines: set[int] | None, *, root: Path | None = None
) -> list[Violation]:
    if path.suffix != ".py" or (changed_lines is not None and not changed_lines):
        return []
    disk = path if path.is_absolute() or root is None else root / path
    if not disk.is_file():
        return []
    return check_source(
        path, disk.read_text(encoding="utf-8"), changed_lines=changed_lines
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(
        description="Check Python typing hygiene rules on files or git diffs."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--files", nargs="+", type=Path, help="Check given Python files.")
    mode.add_argument("--diff", metavar="REVSPEC", help="Check `git diff REVSPEC`.")
    mode.add_argument("--all", action="store_true", help="Check all tracked .py files.")
    parser.add_argument(
        "--staged", action="store_true", help="Scope --files to staged lines."
    )
    args = parser.parse_args(argv)
    if args.staged and args.files is None:
        parser.error("--staged can only be used with --files")

    violations: list[Violation] = []
    if args.diff is not None:
        root, by_file = _changed_lines_from_diff(args.diff)
        for path, lines in sorted(by_file.items()):
            violations.extend(_check_file(path, lines, root=root))
    elif args.all:
        root = _repo_root()
        tracked = _run_git(
            ["-c", "core.quotepath=false", "ls-files", "*.py"], cwd=root
        ).split("\n")
        for rel in tracked:
            if rel.strip():
                violations.extend(_check_file(Path(rel), None, root=root))
    elif args.staged:
        root, by_file = _changed_lines_for_staged_files(args.files)
        for path, lines in sorted(by_file.items()):
            violations.extend(_check_file(path, lines, root=root))
    else:
        for path in args.files:
            violations.extend(_check_file(path, None))

    for violation in violations:
        print(violation.format())
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
