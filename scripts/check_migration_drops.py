#!/usr/bin/env python3
"""Static scan for table/column drops and renames in new Alembic revisions.

Rule 1 (no override): fail if the base branch's ORM source (parsed via ast,
with no imports or database) still maps the dropped or renamed table/column.
Rule 2: every other drop/rename/detach needs a matching entry in
alembic/drops.toml, and entries for new revisions must match a flagged drop.
"""

import argparse
import ast
import configparser
import hashlib
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pglast
from pglast import ast as pg
from pglast import enums

DOCS = 'alembic/AGENTS.md, section "Dropping tables and columns"'
_DYN = "__tc_dyn_"
_DYN_RE = re.compile(rf"{_DYN}\d+__")
_NON_COLS = frozenset(
    {"relationship", "association_proxy", "synonym", "composite", "column_property"}
)
_TABLE_TYPES = frozenset(
    {
        enums.ObjectType.OBJECT_TABLE,
        enums.ObjectType.OBJECT_FOREIGN_TABLE,
        enums.ObjectType.OBJECT_VIEW,
        enums.ObjectType.OBJECT_MATVIEW,
    }
)
_SQL_FALLBACK_RE = re.compile(
    r"\b(DROP\s+TABLE|DROP\s+COLUMN|RENAME\s+COLUMN|RENAME\s+TO|DETACH\s+PARTITION)\b",
    re.I,
)
_PL_KEYS = {
    "PLpgSQL_stmt_execsql": ("exec", "sqlstmt"),
    "PLpgSQL_stmt_dynexecute": ("dyn", "query"),
    "PLpgSQL_stmt_dynfors": ("dyn", "query"),
    "PLpgSQL_stmt_return_query": ("dyn", "dynquery"),
    "PLpgSQL_stmt_open": ("dyn", "dynquery"),
    "PLpgSQL_var": ("var", "default_val"),
    "PLpgSQL_stmt_assign": ("var", "expr"),
}
_BAD_REV_NODES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.ExceptHandler,
    ast.MatchAs,
    ast.MatchStar,
)
_BLOCKS = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    revision: str
    rule: str
    stmt: str
    is_col: bool = False
    table: str | None = None
    column: str | None = None

    @property
    def parsed(self) -> bool:
        return self.table is not None and (not self.is_col or self.column is not None)


def _clean(text: str) -> str:
    return " ".join(text.split())


def _norm(table: str, schema: str | None = None) -> str:
    if schema and schema != "public":
        return f"{schema}.{table}"
    return table.removeprefix("public.")


def _str(e: ast.expr | None) -> str | None:
    return e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None


def _attr(e: ast.expr | None) -> str | None:
    if isinstance(e, ast.Name):
        return e.id
    return e.attr if isinstance(e, ast.Attribute) else None


def _is_none_const(e: ast.expr | None) -> bool:
    return isinstance(e, ast.Constant) and e.value is None


def _dict_lookup(node: ast.expr, name: str) -> tuple[bool, ast.expr | None]:
    if not isinstance(node, ast.Dict):
        return False, None
    found: ast.expr | None = None
    for k, v in zip(node.keys, node.values, strict=True):
        if k is None:
            ok, sub = _dict_lookup(v, name)
            if not ok:
                return False, None
            found = sub if sub is not None else found
        elif (ks := _str(k)) is None:
            return False, None
        elif ks == name:
            found = v
    return True, found


def _arg(call: ast.Call, pos: int | None, name: str) -> tuple[ast.expr | None, bool]:
    if pos is not None and len(call.args) > pos:
        return call.args[pos], False
    found: ast.expr | None = None
    unk = False
    for kw in call.keywords:
        if kw.arg == name:
            found = kw.value
        elif kw.arg is None:
            ok, sub = _dict_lookup(kw.value, name)
            unk = unk or not ok
            found = sub if ok and sub is not None else found
    return found, unk


def _walk(node: ast.AST) -> Iterator[ast.AST]:
    """Yield AST nodes, skipping docstrings and module-level downgrade()."""
    yield node
    if isinstance(node, ast.JoinedStr):
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                yield from _walk(v)
        return
    body = getattr(node, "body", None)
    is_doc = (
        isinstance(node, _BLOCKS)
        and bool(body)
        and isinstance(body[0], ast.Expr)
        and _str(body[0].value) is not None
    )
    doc = body[0] if is_doc else None
    for child in ast.iter_child_nodes(node):
        is_down = (
            isinstance(node, ast.Module)
            and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            and child.name == "downgrade"
        )
        if child is not doc and not is_down:
            yield from _walk(child)


def _assign_pair(stmt: ast.stmt) -> tuple[str, ast.expr | None] | None:
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        tgt, val = stmt.targets[0], stmt.value
    elif isinstance(stmt, ast.AnnAssign):
        tgt, val = stmt.target, stmt.value
    else:
        return None
    return (tgt.id, val) if isinstance(tgt, ast.Name) else None


def parse_orm_sources(sources: Iterable[str]) -> dict[str, set[str]]:
    """Parse SQLAlchemy model sources via ast and return {table: {columns}}."""
    classes: dict[str, tuple[list[str], str | None, str | None, set[str]]] = {}
    for src in sources:
        for node in ast.walk(ast.parse(src)):
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [b for b in (_attr(x) for x in node.bases) if b]
            tn: str | None = None
            schema: str | None = None
            cols: set[str] = set()
            for s in node.body:
                if (pair := _assign_pair(s)) is None:
                    continue
                name, val = pair
                if name == "__tablename__":
                    if val is None or _is_none_const(val):
                        continue
                    if (tn := _str(val)) is None:
                        raise ValueError(
                            f"{node.name}: __tablename__ must be a string literal."
                        )
                elif name == "__table_args__" and val is not None:
                    items = val.elts if isinstance(val, ast.Tuple) else [val]
                    for item in items:
                        if not isinstance(item, ast.Dict):
                            continue
                        for k, v in zip(item.keys, item.values, strict=True):
                            if _str(k) == "schema" and not _is_none_const(v):
                                if (schema := _str(v)) is None:
                                    raise ValueError(
                                        f"{node.name}: __table_args__ schema must be a string literal."
                                    )
                elif not name.startswith("_"):
                    fn = _attr(val.func) if isinstance(val, ast.Call) else None
                    if fn in ("mapped_column", "Column") and isinstance(val, ast.Call):
                        kw_name, _ = _arg(val, None, "name")
                        first = _str(val.args[0]) if val.args else None
                        cols.add(first or _str(kw_name) or name)
                    elif isinstance(s, ast.AnnAssign) and fn not in _NON_COLS:
                        ann = s.annotation
                        ann = ann.value if isinstance(ann, ast.Subscript) else ann
                        if _attr(ann) == "Mapped":
                            cols.add(name)
            prev = classes.get(node.name)
            if prev is None:
                classes[node.name] = (bases, tn, schema, cols)
            else:
                classes[node.name] = (
                    prev[0] + bases,
                    tn or prev[1],
                    schema or prev[2],
                    prev[3] | cols,
                )

    def resolve(cname: str, seen: set[str]) -> set[str]:
        if cname in seen or cname not in classes:
            return set()
        seen.add(cname)
        bases, _, _, own = classes[cname]
        return set(own).union(*(resolve(b, seen) for b in bases))

    mapped: dict[str, set[str]] = {}
    for cname, (_, tn, schema, _) in classes.items():
        if tn:
            mapped.setdefault(_norm(tn, schema), set()).update(resolve(cname, set()))
    return mapped


def _op_finding(file: str, rev: str, node: ast.Call) -> Finding | None:
    fn = node.func
    if not isinstance(fn, ast.Attribute) or _attr(fn.value) != "op":
        return None
    a = fn.attr
    if a == "alter_column":
        nc, unk_nc = _arg(node, None, "new_column_name")
        if (nc is None or _is_none_const(nc)) and not unk_nc:
            return None
    elif a not in ("drop_table", "rename_table", "drop_column"):
        return None
    se, unk_se = _arg(node, 2 if a == "rename_table" else None, "schema")
    s_ok = (se is None and not unk_se) or _is_none_const(se) or _str(se) is not None
    t_key = "old_table_name" if a == "rename_table" else "table_name"
    t_raw = _str(_arg(node, 0, t_key)[0])
    is_col = a in ("drop_column", "alter_column")
    rule = "op.alter_column(new_column_name)" if a == "alter_column" else f"op.{a}"
    tbl = _norm(t_raw, _str(se)) if s_ok and t_raw else None
    col = _str(_arg(node, 1, "column_name")[0]) if is_col else None
    stmt = _clean(ast.unparse(node))[:120]
    return Finding(file, node.lineno, rev, rule, stmt, is_col, tbl, col)


def _range_var(rv: pg.RangeVar | None) -> str | None:
    if rv is None or rv.relname is None or _DYN in rv.relname:
        return None
    if rv.schemaname and _DYN in rv.schemaname:
        return None
    return _norm(rv.relname, rv.schemaname)


def _expr_strings(expr_sql: str) -> list[str]:
    try:
        tree = pglast.parse_sql(f"SELECT {expr_sql}")
    except pglast.parser.ParseError:
        try:
            toks = pglast.scan(expr_sql)
        except pglast.Error:
            return []
        return [
            sval
            for tok in toks
            if tok.name in ("SCONST", "USCONST")
            for sval in _expr_strings(expr_sql[tok.start : tok.end + 1])
        ]
    out: list[str] = []
    stack: list[Any] = [tree]
    while stack:
        n = stack.pop()
        if isinstance(n, pg.A_Const) and isinstance(n.val, pg.String) and n.val.sval:
            out.append(n.val.sval)
        elif isinstance(n, pg.Node):
            stack.extend(getattr(n, a) for a in n.__slots__)
        elif isinstance(n, (list, tuple)):
            stack.extend(n)
    return out


def _split_pg_stmts(text: str) -> list[tuple[int, str]]:
    try:
        toks = pglast.scan(text)
    except pglast.Error:
        return [(0, text)]
    chunks: list[tuple[int, str]] = []
    start = 0
    for tok in toks:
        if tok.name == "ASCII_59":
            raw = text[start : tok.start]
            if part := raw.strip():
                ws = len(raw) - len(raw.lstrip())
                chunks.append((text[: start + ws].count("\n"), part))
            start = tok.end + 1
    raw = text[start:]
    if part := raw.strip():
        ws = len(raw) - len(raw.lstrip())
        chunks.append((text[: start + ws].count("\n"), part))
    return chunks


def _scan_plpgsql(
    body: str,
    lineno: int,
    file: str,
    rev: str,
    stmt_override: str | None,
    *,
    raw_fn_sql: str | None = None,
) -> list[Finding]:
    line_bias = 1
    if raw_fn_sql is not None:
        fn_sql = raw_fn_sql
    else:
        tag_i = 0
        while (tag := f"$tc{tag_i}$") in body:
            tag_i += 1
        fn_sql = f"CREATE FUNCTION _() RETURNS void LANGUAGE plpgsql AS {tag}\n{body}\n{tag};"
        line_bias = 2
    try:
        parsed = pglast.parse_plpgsql(fn_sql)
    except pglast.parser.ParseError:
        out: list[Finding] = []
        masked = list(body)
        try:
            toks = pglast.scan(body)
        except pglast.Error:
            return _scan_sql(body, lineno, file, rev, stmt_override=stmt_override)
        for tok in toks:
            if tok.name not in ("SCONST", "USCONST"):
                continue
            ln = lineno + body[: tok.start].count("\n")
            for sval in _expr_strings(body[tok.start : tok.end + 1]):
                out.extend(_scan_sql(sval, ln, file, rev, stmt_override=stmt_override))
            for idx in range(tok.start, tok.end + 1):
                if masked[idx] != "\n":
                    masked[idx] = " "
        non_lit = "".join(masked)
        for off, chunk in _split_pg_stmts(non_lit):
            cleaned = re.sub(r"^\s*BEGIN\b", "", chunk, count=1, flags=re.I).strip()
            out.extend(
                _scan_sql(cleaned, lineno + off, file, rev, stmt_override=stmt_override)
            )
        return out

    buckets: dict[str, list[tuple[int, str]]] = {"exec": [], "dyn": [], "var": []}
    stack: list[Any] = [parsed]
    while stack:
        obj = stack.pop()
        if isinstance(obj, list):
            stack.extend(obj)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, dict) and (spec := _PL_KEYS.get(k)):
                    q = v.get(spec[1], {}).get("PLpgSQL_expr", {}).get("query")
                    if isinstance(q, str):
                        ln = lineno + max(
                            int(v.get("lineno", line_bias)) - line_bias, 0
                        )
                        buckets[spec[0]].append((ln, q))
                stack.append(v)

    out = []
    for ln, q in buckets["exec"]:
        out.extend(_scan_sql(q, ln, file, rev, stmt_override=stmt_override))
    for ln, q in buckets["dyn"] + (buckets["var"] if buckets["dyn"] else []):
        for sval in _expr_strings(q):
            out.extend(_scan_sql(sval, ln, file, rev, stmt_override=stmt_override))
    return out


def _scan_pg_tree(
    tree: tuple[pg.RawStmt, ...],
    text: str,
    lineno: int,
    file: str,
    rev: str,
    stmt_override: str | None,
) -> list[Finding]:
    raw_bytes = text.encode("utf-8")
    out: list[Finding] = []
    for raw in tree:
        s, loc = raw.stmt, raw.stmt_location or 0
        line = lineno + raw_bytes[:loc].count(b"\n")
        end = loc + raw.stmt_len if raw.stmt_len else len(raw_bytes)
        snippet = _clean(raw_bytes[loc:end].decode("utf-8", "replace"))[:120]
        stmt = stmt_override or snippet
        if isinstance(s, pg.DropStmt) and s.removeType in _TABLE_TYPES:
            for obj in s.objects or ():
                parts = [p.sval for p in obj if isinstance(p, pg.String) and p.sval]
                has_dyn = not parts or any(_DYN in p for p in parts)
                tbl = (
                    None
                    if has_dyn
                    else _norm(parts[-1], parts[-2] if len(parts) > 1 else None)
                )
                out.append(Finding(file, line, rev, "SQL DROP TABLE", stmt, False, tbl))
        elif isinstance(s, pg.AlterTableStmt):
            tbl = _range_var(s.relation)
            for cmd in s.cmds or ():
                if not isinstance(cmd, pg.AlterTableCmd):
                    continue
                if cmd.subtype == enums.AlterTableType.AT_DropColumn:
                    col = None if cmd.name and _DYN in cmd.name else cmd.name
                    out.append(
                        Finding(
                            file, line, rev, "SQL DROP COLUMN", stmt, True, tbl, col
                        )
                    )
                elif cmd.subtype == enums.AlterTableType.AT_DetachPartition:
                    part = (
                        _range_var(cmd.def_.name)
                        if isinstance(cmd.def_, pg.PartitionCmd)
                        else None
                    )
                    out.append(
                        Finding(
                            file, line, rev, "SQL DETACH PARTITION", stmt, False, part
                        )
                    )
        elif isinstance(s, pg.RenameStmt):
            if s.renameType == enums.ObjectType.OBJECT_COLUMN:
                col = None if s.subname and _DYN in s.subname else s.subname
                tbl = _range_var(s.relation)
                out.append(
                    Finding(file, line, rev, "SQL RENAME COLUMN", stmt, True, tbl, col)
                )
            elif s.renameType in _TABLE_TYPES:
                out.append(
                    Finding(
                        file,
                        line,
                        rev,
                        "SQL RENAME TO",
                        stmt,
                        False,
                        _range_var(s.relation),
                    )
                )
            elif s.renameType == enums.ObjectType.OBJECT_SCHEMA:
                out.append(Finding(file, line, rev, "SQL RENAME TO", stmt, False, None))
        elif isinstance(s, (pg.DoStmt, pg.CreateFunctionStmt)):
            elems = s.args if isinstance(s, pg.DoStmt) else s.options
            lang = "plpgsql"
            for el in elems or ():
                if (
                    isinstance(el, pg.DefElem)
                    and el.defname == "language"
                    and isinstance(el.arg, pg.String)
                    and el.arg.sval
                ):
                    lang = el.arg.sval.lower()
            for el in elems or ():
                if not isinstance(el, pg.DefElem) or el.defname != "as":
                    continue
                if isinstance(el.arg, pg.String) and el.arg.sval:
                    body = el.arg.sval
                elif isinstance(el.arg, tuple):
                    body = "\n".join(
                        p.sval for p in el.arg if isinstance(p, pg.String) and p.sval
                    )
                else:
                    continue
                aloc = (
                    el.arg_location if el.arg_location and el.arg_location > 0 else loc
                )
                bln = lineno + raw_bytes[:aloc].count(b"\n")
                if lang == "sql":
                    out.extend(
                        _scan_sql(body, bln, file, rev, stmt_override=stmt_override)
                    )
                else:
                    raw_fn = (
                        raw_bytes[loc:end].decode("utf-8", "replace")
                        if isinstance(s, pg.CreateFunctionStmt)
                        else None
                    )
                    out.extend(
                        _scan_plpgsql(
                            body, bln, file, rev, stmt_override, raw_fn_sql=raw_fn
                        )
                    )
    return out


def _scan_sql(
    text: str,
    lineno: int,
    file: str,
    rev: str,
    *,
    stmt_override: str | None = None,
    has_dyn: bool = False,
    fallback: bool = True,
) -> list[Finding]:
    if not text.strip():
        return []
    try:
        return _scan_pg_tree(
            pglast.parse_sql(text), text, lineno, file, rev, stmt_override
        )
    except pglast.parser.ParseError:
        pass
    chunks = _split_pg_stmts(text)
    if len(chunks) > 1:
        return [
            f
            for off, chunk in chunks
            for f in _scan_sql(
                chunk,
                lineno + off,
                file,
                rev,
                stmt_override=stmt_override,
                has_dyn=has_dyn,
                fallback=fallback,
            )
        ]
    if has_dyn and _DYN in text:
        stripped = _DYN_RE.sub("", text)
        try:
            tree = pglast.parse_sql(stripped)
            found = _scan_pg_tree(tree, stripped, lineno, file, rev, stmt_override)
            if not found:
                return []
            f0 = found[0]
            return [*found, Finding(file, f0.line, rev, f0.rule, f0.stmt, f0.is_col)]
        except pglast.parser.ParseError:
            pass
    if not fallback:
        return []
    out: list[Finding] = []
    for m in _SQL_FALLBACK_RE.finditer(text):
        kw = " ".join(m.group(1).upper().split())
        ln = lineno + text[: m.start()].count("\n")
        out.append(
            Finding(
                file,
                ln,
                rev,
                f"SQL {kw}",
                stmt_override or _clean(text)[:120],
                "COLUMN" in kw,
            )
        )
    return out


def _read_revision(source: str, file: str) -> str:
    tree = ast.parse(source, filename=file)
    revs: list[str] = []
    ok_ids: set[int] = set()
    for s in tree.body:
        if (pair := _assign_pair(s)) is None or pair[0] != "revision":
            continue
        tgt = s.targets[0] if isinstance(s, ast.Assign) else s.target  # type: ignore[union-attr]
        ok_ids.add(id(tgt))
        if pair[1] is not None:
            if (val := _str(pair[1])) is None:
                raise ValueError(f"{file}: revision must be a string literal.")
            revs.append(val)
    msg = f"{file}: expected exactly one static revision = '...' assignment."
    stack: list[ast.AST] = list(ast.iter_child_nodes(tree))
    while stack:
        n = stack.pop()
        if (
            isinstance(n, ast.Name)
            and n.id == "revision"
            and isinstance(n.ctx, (ast.Store, ast.Del))
            and id(n) not in ok_ids
        ):
            raise ValueError(msg)
        if isinstance(n, (ast.Import, ast.ImportFrom)) and (
            any((a.asname or a.name.split(".")[0]) == "revision" for a in n.names)
            or (isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names))
        ):
            raise ValueError(msg)
        if (isinstance(n, _BAD_REV_NODES) and n.name == "revision") or (
            isinstance(n, ast.MatchMapping) and n.rest == "revision"
        ):
            raise ValueError(msg)
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(n))
    if len(revs) != 1:
        raise ValueError(f"{msg} (found {len(revs)}).")
    return revs[0]


def scan_source(source: str, file: str) -> tuple[str, list[Finding]]:
    """Parse one Alembic revision source statically and return (revision, findings)."""
    tree = ast.parse(source, filename=file)
    rev = _read_revision(source, file)
    findings: list[Finding] = []
    for node in _walk(tree):
        if isinstance(node, ast.Call):
            if f := _op_finding(file, rev, node):
                findings.append(f)
        elif isinstance(node, ast.JoinedStr):
            with_ph = "".join(
                _str(v) or f"{_DYN}{i}__" for i, v in enumerate(node.values)
            )
            stmt = _clean(ast.unparse(node))[:120]
            findings.extend(
                _scan_sql(
                    with_ph, node.lineno, file, rev, stmt_override=stmt, has_dyn=True
                )
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            findings.extend(_scan_sql(node.value, node.lineno, file, rev))
    return rev, findings


def parse_entries(
    data: Mapping[str, Any], drops_file: Path = Path("alembic/drops.toml")
) -> set[tuple[str, str, str | None]]:
    """Validate drops.toml and return allowed (revision, table, column) tuples."""
    if bad := set(data) - {"drop"}:
        raise ValueError(f"{drops_file}: unknown top-level keys {sorted(bad)}.")
    allowed: set[tuple[str, str, str | None]] = set()
    req = ("revision", "table", "reason")
    for i, raw in enumerate(data.get("drop", [])):
        where = f"{drops_file}: [[drop]] #{i + 1}"
        if not isinstance(raw, dict) or (set(raw) - {*req, "columns"}):
            raise ValueError(f"{where}: invalid table or unknown keys.")
        if any(not isinstance(raw.get(k), str) or not raw[k].strip() for k in req):
            raise ValueError(f"{where}: revision, table, reason must be strings.")
        cols = raw.get("columns", [])
        bad_cols = (
            not isinstance(cols, list)
            or ("columns" in raw and not cols)
            or not all(isinstance(c, str) and c.strip() for c in cols)
        )
        if bad_cols:
            raise ValueError(f"{where}: 'columns' must be a non-empty string list.")
        schema, dot, table = raw["table"].rpartition(".")
        if not table.strip() or (dot and not schema.strip()):
            raise ValueError(f"{where}: invalid table name {raw['table']!r}.")
        for col in cols or (None,):
            allowed.add((raw["revision"], _norm(table, schema or None), col))
    return allowed


def check_findings(
    findings: Sequence[Finding],
    mapped: Mapping[str, set[str]],
    allowed: set[tuple[str, str, str | None]],
    new_revisions: Iterable[str],
    drops_file: Path = Path("alembic/drops.toml"),
) -> list[str]:
    """Apply rule 1 (base ORM) and rule 2 (drops.toml) and return error lines."""
    used_parsed: set[tuple[str, str, str | None]] = set()
    used: set[tuple[str, str, str | None]] = set()
    errors: list[str] = []

    def is_mapped(tbl: str, col: str | None) -> bool:
        return tbl in mapped and (col is None or col in mapped[tbl])

    def rule1(loc: str, target: str, stmt: str) -> str:
        return (
            f"{loc}: rule 1, base ORM still maps {target} (no override); "
            f"stop reading it in one release, then drop it in a later one -- {stmt}"
        )

    for f in findings:
        if not f.parsed:
            continue
        tbl = f.table or ""
        key = (f.revision, tbl, f.column)
        target = f"{tbl}.{f.column}" if f.column else tbl
        loc = f"{_clean(f.file)}:{f.line} [{_clean(f.revision)}] ({f.rule})"
        if key in allowed:
            used_parsed.add(key)
            used.add(key)
        if is_mapped(tbl, f.column):
            errors.append(rule1(loc, target, f.stmt))
        elif key not in allowed:
            errors.append(
                f"{loc}: rule 2, no matching entry in {drops_file} for {target} -- {f.stmt}"
            )
    for f in findings:
        if f.parsed:
            continue
        loc = f"{_clean(f.file)}:{f.line} [{_clean(f.revision)}] ({f.rule})"
        cands = {
            k
            for k in (allowed - used_parsed)
            if k[0] == f.revision
            and (f.table is None or k[1] == f.table)
            and ((k[2] is not None) == f.is_col)
            and (f.column is None or k[2] == f.column)
        }
        if not cands:
            errors.append(
                f"{loc}: rule 2, target cannot be read statically; add an entry "
                f"naming what this drops -- {f.stmt}"
            )
            continue
        used.update(cands)
        for _, tbl, col in sorted(cands, key=lambda k: (k[1], k[2] or "")):
            if is_mapped(tbl, col):
                errors.append(rule1(loc, f"{tbl}.{col}" if col else tbl, f.stmt))
    revs = set(new_revisions)
    for rev, tbl, col in sorted(allowed - used, key=lambda k: (k[0], k[1], k[2] or "")):
        if rev in revs:
            target = f"{tbl}.{col}" if col else tbl
            errors.append(
                f"{drops_file} [{_clean(rev)}] (rule 2, stale entry): {target} is not dropped by {_clean(rev)}."
            )
    return errors


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=check)


def _check_alembic_ini(ini_text: str) -> None:
    cfg = configparser.RawConfigParser(inline_comment_prefixes=None)
    cfg.read_string(ini_text)
    if not cfg.has_section("alembic"):
        raise ValueError("alembic.ini is missing [alembic] section.")
    sec = cfg["alembic"]
    for key, exp in (
        ("script_location", "alembic"),
        ("version_locations", "alembic/versions"),
    ):
        if (val := sec.get(key, "").strip()) and Path(val) != Path(exp):
            raise ValueError(
                f"alembic.ini {key}={val!r} is unsupported by the static drop scanner."
            )
    for flag in ("recursive_version_locations", "sourceless"):
        if sec.get(flag, "").strip().lower() in ("1", "true", "yes", "on"):
            raise ValueError(
                f"alembic.ini {flag}=true is unsupported by the static drop scanner."
            )


def _versions(
    root: Path | None, ref: str | None, label: str
) -> list[tuple[str, str, str | None]]:
    if ref is not None:
        out: list[tuple[str, str, str | None]] = []
        for line in _git("ls-tree", ref, "alembic/versions/").stdout.splitlines():
            meta, _, path = line.partition("\t")
            parts = meta.split()
            if (
                len(parts) == 3
                and path.endswith(".py")
                and Path(path).name != "__init__.py"
            ):
                out.append((parts[2], path, None))
        return sorted(out, key=lambda item: item[1])
    assert root is not None
    vdir = root / "alembic" / "versions"
    if not vdir.is_dir():
        raise ValueError(f"{label} versions directory not found: {vdir}")
    out = []
    for p in sorted(vdir.glob("*.py")):
        if p.name != "__init__.py":
            raw = p.read_bytes()
            sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
            out.append((sha, str(p), raw.decode("utf-8")))
    return out


def _load_sources(
    base_root: Path | None, head_root: Path, base_ref: str | None, head_ref: str | None
) -> tuple[list[tuple[str, str]], list[str], bool]:
    if head_ref is None and (head_ini := head_root / "alembic.ini").is_file():
        _check_alembic_ini(head_ini.read_text(encoding="utf-8"))
    elif head_ref is not None:
        if (
            ini := _git("show", f"{head_ref}:alembic.ini", check=False)
        ).returncode == 0:
            _check_alembic_ini(ini.stdout)

    head_entries = _versions(head_root, head_ref, "Head")
    base_entries = _versions(base_root, base_ref, "Base")
    head_shas = {sha for sha, _, _ in head_entries}
    base_shas = {sha for sha, _, _ in base_entries}
    base_revs = {
        _read_revision(
            _git("show", f"{base_ref}:{path}").stdout if src is None else src, path
        )
        for sha, path, src in base_entries
        if sha not in head_shas
    }
    new_files = [
        (path, text)
        for sha, path, src in head_entries
        if sha not in base_shas
        and _read_revision(
            text := (_git("show", f"{head_ref}:{path}").stdout if src is None else src),
            path,
        )
        not in base_revs
    ]
    if base_root is not None:
        require_orm = (base_root / "tracecat").is_dir()
        orm_root = base_root / "tracecat" if require_orm else base_root
        orm_sources = [
            text
            for p in sorted(orm_root.rglob("*.py"))
            if p.relative_to(base_root).parts[0] not in ("alembic", "tests", ".venv")
            and "__tablename__" in (text := p.read_text(encoding="utf-8"))
        ]
    else:
        assert base_ref is not None
        grep = _git(
            "grep", "-l", "__tablename__", base_ref, "--", "tracecat/", check=False
        )
        if grep.returncode not in (0, 1):
            raise RuntimeError(grep.stderr.strip() or "git grep failed")
        paths = sorted(
            {
                "tracecat/db/models.py",
                *(
                    p
                    for line in grep.stdout.splitlines()
                    if ":" in line and (p := line.split(":", 1)[1]).endswith(".py")
                ),
            }
        )
        orm_sources = [
            res.stdout
            for p in paths
            if (res := _git("show", f"{base_ref}:{p}", check=False)).returncode == 0
        ]
        require_orm = True
    return new_files, orm_sources, require_orm


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--base-root", type=Path, help="Base checkout repo root.")
    src_group.add_argument("--base-ref", help="Base git ref (uses git show/grep).")
    parser.add_argument("--head-root", type=Path, default=Path("."))
    parser.add_argument(
        "--head-ref", default=None, help="Head git ref (with --base-ref)."
    )
    parser.add_argument("--drops-file", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.base_root is not None and args.head_ref is not None:
        parser.error("--head-ref can only be used with --base-ref.")
    drops_file = args.drops_file or (args.head_root / "alembic" / "drops.toml")
    try:
        if args.drops_file is None and args.head_ref is not None:
            res = _git("show", f"{args.head_ref}:alembic/drops.toml", check=False)
            drops_text = res.stdout if res.returncode == 0 else ""
            drops_file = Path("alembic/drops.toml")
        else:
            drops_text = drops_file.read_text(encoding="utf-8")
        allowed = parse_entries(tomllib.loads(drops_text), drops_file)
        new_files, orm_sources, require_orm = _load_sources(
            args.base_root, args.head_root, args.base_ref, args.head_ref
        )
        mapped = parse_orm_sources(orm_sources) if new_files else {}
        if new_files and require_orm and not mapped:
            raise RuntimeError(
                "Base ORM scan found 0 mapped tables; check --base-root/--base-ref."
            )
        scanned = [scan_source(src, file) for file, src in new_files]
        all_findings = [f for _, fs in scanned for f in fs]
        errors = check_findings(
            all_findings, mapped, allowed, [r for r, _ in scanned], drops_file
        )
    except (
        ValueError,
        RuntimeError,
        OSError,
        SyntaxError,
        configparser.Error,
        subprocess.CalledProcessError,
        tomllib.TOMLDecodeError,
    ) as exc:
        print(f"Migration drop check failed: {_clean(str(exc))}", file=sys.stderr)
        return 1
    if errors:
        print("Migration drop check failed:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        print(f"See {DOCS}.", file=sys.stderr)
        return 1
    print(
        f"Migration drop check OK: {len(new_files)} new revision(s), {len(all_findings)} drop(s) checked."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
