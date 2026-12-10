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
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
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
    """Unified lexical symbol kind for imports, classes, and local variables."""

    TYPING_MOD = "typing_mod"
    TYPING_CAST = "typing_cast"
    TYPING_ANNOTATED = "typing_annotated"
    TYPING_CLASSVAR = "typing_classvar"
    PYDANTIC_MOD = "pydantic_mod"
    PYDANTIC_BASE = "pydantic_base"
    PYDANTIC_FIELD = "pydantic_field"
    PYDANTIC_PRIVATE_ATTR = "pydantic_private_attr"
    EXCEPTION_CLS = "exception_cls"
    NON_EXCEPTION_CLS = "non_exception_cls"
    EXC_VAR = "exc_var"
    ERR_STR_VAR = "err_str_var"
    OTHER = "other"


_ScopeKind = Literal["module", "func", "class", "comp"]
_TAINT_PRIORITY = {_Sym.ERR_STR_VAR: 2, _Sym.EXC_VAR: 1}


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


def _default_module_symbols() -> dict[str, _Sym]:
    """Built-in and conventional default bindings at module entry."""
    syms: dict[str, _Sym] = dict.fromkeys(_BUILTIN_EXCEPTION_NAMES, _Sym.EXCEPTION_CLS)
    for name in _PYDANTIC_BASES:
        syms[name] = _Sym.PYDANTIC_BASE
    syms["Field"] = _Sym.PYDANTIC_FIELD
    syms["PrivateAttr"] = _Sym.PYDANTIC_PRIVATE_ATTR
    syms["Annotated"] = _Sym.TYPING_ANNOTATED
    syms["ClassVar"] = _Sym.TYPING_CLASSVAR
    syms["Final"] = _Sym.TYPING_CLASSVAR
    return syms


def _merge_branch_frames(
    frames: Sequence[dict[str, _Sym]],
) -> dict[str, _Sym]:
    """Conservatively merge variable/binding states across control-flow branches."""
    merged: dict[str, _Sym] = {}
    all_keys: set[str] = set()
    for frame in frames:
        all_keys.update(frame)
    for key in all_keys:
        vals = [frame[key] for frame in frames if key in frame]
        if not vals:
            continue
        tainted = [v for v in vals if v in _TAINT_PRIORITY]
        if tainted:
            merged[key] = max(tainted, key=lambda v: _TAINT_PRIORITY[v])
        else:
            merged[key] = vals[-1]
    return merged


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
    """Yield every variable name captured by a ``match``/``case`` pattern."""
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
    cur = expr
    while (
        isinstance(cur, ast.Call)
        and not cur.args
        and not cur.keywords
        and isinstance(cur.func, ast.Attribute)
        and cur.func.attr in _STR_NORMALIZERS
    ):
        cur = cur.func.value
    return cur


def _is_nonempty_str_operand(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, str) and expr.value != ""
    return isinstance(expr, ast.JoinedStr)


def _is_non_null_non_empty_operand(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return expr.value is not None and expr.value != ""
    return True


class _HygieneVisitor(ast.NodeVisitor):
    """AST checker for Rules 2-5 using one unified Python-LEGB symbol table."""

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
        self._scopes: list[dict[str, _Sym]] = [_default_module_symbols()]
        self._scope_kinds: list[_ScopeKind] = ["module"]
        self._imports_pydantic = False
        self._in_cond_depth = 0
        self.violations: list[Violation] = []

    def _bind(self, name: str, sym: _Sym) -> None:
        self._scopes[-1][name] = sym

    def _resolve(self, name: str) -> _Sym | None:
        """Resolve ``name`` using Python LEGB (skipping enclosing class bodies)."""
        top_idx = len(self._scopes) - 1
        for idx in range(top_idx, -1, -1):
            if idx != top_idx and self._scope_kinds[idx] == "class":
                continue
            sym = self._scopes[idx].get(name)
            if sym is not None:
                return sym
        return None

    def _add(self, node: ast.stmt | ast.expr, rule: str, message: str) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        if not _in_scope(start, end, self._changed):
            return
        if _has_hygiene_ignore(rule, start, end, self._comments, self._comment_only):
            return
        self.violations.append(
            Violation(path=self._path, lineno=start, rule=rule, message=message)
        )

    def _is_typing_attr(self, expr: ast.expr, attr: str) -> bool:
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == attr
            and isinstance(expr.value, ast.Name)
            and self._resolve(expr.value.id) == _Sym.TYPING_MOD
        )

    def _is_pydantic_attr(self, expr: ast.expr, attr: str) -> bool:
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == attr
            and isinstance(expr.value, ast.Name)
            and self._resolve(expr.value.id) == _Sym.PYDANTIC_MOD
        )

    def _is_typing_cast_call(self, node: ast.Call) -> bool:
        if isinstance(node.func, ast.Name):
            return self._resolve(node.func.id) == _Sym.TYPING_CAST
        return self._is_typing_attr(node.func, "cast")

    def _is_pydantic_field_call(self, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        if isinstance(expr.func, ast.Name):
            return self._resolve(expr.func.id) == _Sym.PYDANTIC_FIELD
        return self._is_pydantic_attr(expr.func, "Field")

    def _is_private_attr_call(self, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        if isinstance(expr.func, ast.Name):
            return self._resolve(expr.func.id) == _Sym.PYDANTIC_PRIVATE_ATTR
        return self._is_pydantic_attr(expr.func, "PrivateAttr")

    def _is_annotated_subscript(self, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Subscript):
            return False
        if isinstance(expr.value, ast.Name):
            return self._resolve(expr.value.id) == _Sym.TYPING_ANNOTATED
        return self._is_typing_attr(expr.value, "Annotated")

    def _is_classvar_or_final_annotation(self, expr: ast.expr) -> bool:
        target = expr.value if isinstance(expr, ast.Subscript) else expr
        if isinstance(target, ast.Name):
            return self._resolve(target.id) == _Sym.TYPING_CLASSVAR
        return self._is_typing_attr(target, "ClassVar") or self._is_typing_attr(
            target, "Final"
        )

    def _is_pydantic_base_expr(self, expr: ast.expr) -> bool:
        unwrapped = expr.value if isinstance(expr, ast.Subscript) else expr
        if isinstance(unwrapped, ast.Name):
            sym = self._resolve(unwrapped.id)
            if sym == _Sym.PYDANTIC_BASE:
                return True
            if sym is not None:
                return False
            return self._imports_pydantic and unwrapped.id.endswith(
                ("Schema", "BaseModel", "BaseSettings")
            )
        if isinstance(unwrapped, ast.Attribute):
            if (
                isinstance(unwrapped.value, ast.Name)
                and self._resolve(unwrapped.value.id) == _Sym.PYDANTIC_MOD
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
            sym = self._resolve(annotation.id)
            if sym == _Sym.EXCEPTION_CLS:
                return True
            if sym == _Sym.NON_EXCEPTION_CLS or sym is not None:
                return False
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
                sym = self._resolve(leaf)
                if sym == _Sym.EXCEPTION_CLS:
                    continue
                if sym is not None or not _looks_like_external_exception_name(leaf):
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

    def _is_exception_class(self, cls: ast.ClassDef) -> bool:
        return any(self._annotation_is_exception(base) for base in cls.bases)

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
        sym = self._resolve(name)
        if sym == _Sym.EXC_VAR:
            return True
        if sym is not None:
            return False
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
        sym = self._resolve(name)
        if sym == _Sym.ERR_STR_VAR:
            return True
        if sym is not None:
            return False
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
                self._bind(local, _Sym.TYPING_MOD)
            elif alias.name.startswith(
                ("pydantic", "pydantic_settings", "tracecat.core.schemas")
            ):
                self._bind(local, _Sym.PYDANTIC_MOD)
                self._imports_pydantic = True
            else:
                self._bind(local, _Sym.OTHER)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        is_typing = mod in {"typing", "typing_extensions"}
        is_pydantic_mod = mod.startswith(
            ("pydantic", "pydantic_settings", "tracecat.core.schemas")
        )
        if is_pydantic_mod or mod.endswith(".schemas") or mod == "schemas":
            self._imports_pydantic = True
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            if is_typing and alias.name == "cast":
                self._bind(local, _Sym.TYPING_CAST)
            elif is_typing and alias.name == "Annotated":
                self._bind(local, _Sym.TYPING_ANNOTATED)
            elif is_typing and alias.name in {"ClassVar", "Final"}:
                self._bind(local, _Sym.TYPING_CLASSVAR)
            elif is_pydantic_mod and alias.name in _PYDANTIC_BASES:
                self._bind(local, _Sym.PYDANTIC_BASE)
            elif is_pydantic_mod and alias.name == "Field":
                self._bind(local, _Sym.PYDANTIC_FIELD)
            elif is_pydantic_mod and alias.name == "PrivateAttr":
                self._bind(local, _Sym.PYDANTIC_PRIVATE_ATTR)
            elif _looks_like_external_exception_name(alias.name):
                self._bind(local, _Sym.EXCEPTION_CLS)
            else:
                self._bind(local, _Sym.OTHER)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._bind(node.name, _Sym.OTHER)
        for dec in node.decorator_list:
            self.visit(dec)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        if node.returns is not None:
            self.visit(node.returns)

        param_scope: dict[str, _Sym] = {}
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                self.visit(arg.annotation)
            param_scope[arg.arg] = self._classify_param(arg.arg, arg.annotation)
        if node.args.vararg:
            if node.args.vararg.annotation is not None:
                self.visit(node.args.vararg.annotation)
            param_scope[node.args.vararg.arg] = _Sym.OTHER
        if node.args.kwarg:
            if node.args.kwarg.annotation is not None:
                self.visit(node.args.kwarg.annotation)
            param_scope[node.args.kwarg.arg] = _Sym.OTHER

        saved_cond_depth = self._in_cond_depth
        self._in_cond_depth = 0
        self._scopes.append(param_scope)
        self._scope_kinds.append("func")
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scope_kinds.pop()
            self._scopes.pop()
            self._in_cond_depth = saved_cond_depth

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        param_scope: dict[str, _Sym] = {
            arg.arg: self._classify_param(arg.arg, None)
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        }
        if node.args.vararg:
            param_scope[node.args.vararg.arg] = _Sym.OTHER
        if node.args.kwarg:
            param_scope[node.args.kwarg.arg] = _Sym.OTHER

        saved_cond_depth = self._in_cond_depth
        self._in_cond_depth = 0
        self._scopes.append(param_scope)
        self._scope_kinds.append("func")
        try:
            self.visit(node.body)
        finally:
            self._scope_kinds.pop()
            self._scopes.pop()
            self._in_cond_depth = saved_cond_depth

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        rhs_is_err_str = self._is_error_string_expr(node.value)
        for target in node.targets:
            self.visit(target)
            if isinstance(target, ast.Name):
                self._bind(
                    target.id, _Sym.ERR_STR_VAR if rhs_is_err_str else _Sym.OTHER
                )
            else:
                for name in _iter_target_names(target):
                    self._bind(name, _Sym.OTHER)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
        self.visit(node.target)
        if isinstance(node.target, ast.Name):
            name = node.target.id
            if node.value is not None and self._is_error_string_expr(node.value):
                self._bind(name, _Sym.ERR_STR_VAR)
            elif self._annotation_is_exception(node.annotation):
                self._bind(name, _Sym.EXC_VAR)
            elif name in _ERR_STR_ANNOTATED_VARS and _annotation_is_str(
                node.annotation
            ):
                self._bind(name, _Sym.ERR_STR_VAR)
            else:
                self._bind(name, _Sym.OTHER)

    def _visit_for(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        self.visit(node.target)
        for name in _iter_target_names(node.target):
            self._bind(name, _Sym.OTHER)
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_For(self, node: ast.For) -> None:
        self._visit_for(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_for(node)

    def _visit_with(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self.visit(item.optional_vars)
                for name in _iter_target_names(item.optional_vars):
                    self._bind(name, _Sym.OTHER)
        for stmt in node.body:
            self.visit(stmt)

    def visit_With(self, node: ast.With) -> None:
        self._visit_with(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._visit_with(node)

    def _visit_comprehension_expr(
        self,
        generators: Sequence[ast.comprehension],
        elts: Sequence[ast.expr],
    ) -> None:
        self._scopes.append({})
        self._scope_kinds.append("comp")
        try:
            for idx, gen in enumerate(generators):
                if idx == 0:
                    cur_kind = self._scope_kinds.pop()
                    cur_scope = self._scopes.pop()
                    try:
                        self.visit(gen.iter)
                    finally:
                        self._scopes.append(cur_scope)
                        self._scope_kinds.append(cur_kind)
                else:
                    self.visit(gen.iter)
                self.visit(gen.target)
                for name in _iter_target_names(gen.target):
                    self._bind(name, _Sym.OTHER)
                for cond in gen.ifs:
                    self._in_cond_depth += 1
                    try:
                        self.visit(cond)
                    finally:
                        self._in_cond_depth -= 1
            for elt in elts:
                self.visit(elt)
        finally:
            self._scope_kinds.pop()
            self._scopes.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension_expr(node.generators, (node.elt,))

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension_expr(node.generators, (node.elt,))

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension_expr(node.generators, (node.elt,))

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension_expr(node.generators, (node.key, node.value))

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        had_prev = False
        prev: _Sym | None = None
        if node.name:
            cur = self._scopes[-1]
            had_prev = node.name in cur
            prev = cur.get(node.name)
            cur[node.name] = _Sym.EXC_VAR
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            if node.name:
                cur = self._scopes[-1]
                if had_prev and prev is not None:
                    cur[node.name] = prev
                else:
                    cur.pop(node.name, None)

    def _compare_flags_error_string(self, sub: ast.Compare) -> bool:
        left = sub.left
        for op, comp in zip(sub.ops, sub.comparators, strict=False):
            if isinstance(op, (ast.In, ast.NotIn)) and self._is_error_string_expr(comp):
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

        before = dict(self._scopes[-1])
        for stmt in node.body:
            self.visit(stmt)
        after_body = dict(self._scopes[-1])

        self._scopes[-1] = dict(before)
        for stmt in node.orelse:
            self.visit(stmt)
        after_else = dict(self._scopes[-1])

        self._scopes[-1] = _merge_branch_frames((after_body, after_else))

    def visit_Try(self, node: ast.Try) -> None:
        before = dict(self._scopes[-1])
        for stmt in node.body:
            self.visit(stmt)
        after_try = dict(self._scopes[-1])

        branch_frames: list[dict[str, _Sym]] = []
        if node.orelse:
            for stmt in node.orelse:
                self.visit(stmt)
            branch_frames.append(dict(self._scopes[-1]))
        else:
            branch_frames.append(after_try)

        handler_base = _merge_branch_frames((before, after_try))
        for handler in node.handlers:
            self._scopes[-1] = dict(handler_base)
            self.visit(handler)
            branch_frames.append(dict(self._scopes[-1]))

        self._scopes[-1] = _merge_branch_frames(branch_frames)
        for stmt in node.finalbody:
            self.visit(stmt)

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        before = dict(self._scopes[-1])
        branch_frames: list[dict[str, _Sym]] = [dict(before)]
        for case in node.cases:
            self._scopes[-1] = dict(before)
            self.visit(case)
            branch_frames.append(dict(self._scopes[-1]))
        self._scopes[-1] = _merge_branch_frames(branch_frames)

    def visit_match_case(self, node: ast.match_case) -> None:
        self.visit(node.pattern)
        for name in _iter_pattern_names(node.pattern):
            self._bind(name, _Sym.OTHER)
        if node.guard is not None:
            self._in_cond_depth += 1
            try:
                self.visit(node.guard)
            finally:
                self._in_cond_depth -= 1
        for stmt in node.body:
            self.visit(stmt)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._in_cond_depth += 1
        try:
            self.visit(node.test)
        finally:
            self._in_cond_depth -= 1
        self.visit(node.body)
        self.visit(node.orelse)

    def visit_While(self, node: ast.While) -> None:
        self._in_cond_depth += 1
        try:
            self.visit(node.test)
        finally:
            self._in_cond_depth -= 1
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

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
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)

        is_pydantic = self._is_pydantic_class(node)
        is_exc = self._is_exception_class(node)
        if is_pydantic:
            self._bind(node.name, _Sym.PYDANTIC_BASE)
        elif is_exc:
            self._bind(node.name, _Sym.EXCEPTION_CLS)
        else:
            self._bind(node.name, _Sym.NON_EXCEPTION_CLS)

        # Class body gets an empty delta frame; LEGB skips enclosing class frames
        # for methods, comprehensions, lambdas, and nested classes inside it.
        self._scopes.append({})
        self._scope_kinds.append("class")
        try:
            if is_pydantic:
                self._check_pydantic_fields(node)
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scope_kinds.pop()
            self._scopes.pop()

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

    def _check_pydantic_fields(self, cls: ast.ClassDef) -> None:
        for stmt in cls.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(
                stmt.target, ast.Name
            ):
                continue
            name = stmt.target.id
            if (
                name == "model_config"
                or name.startswith("_")
                or self._is_classvar_or_final_annotation(stmt.annotation)
            ):
                continue
            if self._check_annotated_field_metadata(stmt, name):
                continue
            if stmt.value is None:
                continue
            if self._is_private_attr_call(stmt.value):
                continue
            if self._is_pydantic_field_call(stmt.value):
                if self._has_positional_field_default(stmt.value):
                    self._add(
                        stmt,
                        "pydantic-positional-default",
                        f"Pydantic field `{name}` uses a positional default in Field(...); "
                        "use Field(default=...) instead (see tracecat/AGENTS.md).",
                    )
                continue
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
