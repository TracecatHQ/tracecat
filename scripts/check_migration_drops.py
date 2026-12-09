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

DOCS = 'alembic/AGENTS.md, section "Dropping tables and columns"'
_ID_RAW = r'(?:"((?:[^"\x00]|"")+)"|(?<!\x00)([a-z_][a-z0-9_$]*))'
_ID = r'(?:"((?:[^"\x00]|"")+)"(?![.%\x00"])|(?<!\x00)([a-z_][a-z0-9_$]*)(?![.\w%$"\x00]))'
_TBL = rf"(?:{_ID_RAW}\s*\.\s*)?{_ID}"
_DOLLAR_TAG_RE = re.compile(r"\$(?:[a-z_][a-z0-9_]*)?\$", re.I)
_PG_STR_TYPE = (
    rf"(?:(?:{_ID_RAW}\s*\.\s*)?"
    r"(?:TEXT|VARCHAR|BPCHAR|CHAR|CHARACTER(?:\s+VARYING)?|NCHAR"
    r"|NATIONAL\s+CHARACTER(?:\s+VARYING)?|NAME)\b"
    r"(?:\s*\(\s*\d+\s*\))?)"
)
_EXEC_BODY_RE = re.compile(
    rf"(?:(?:\bDO(?:\s+LANGUAGE\s+\S+)?|\bAS)(?>(?:\s|\()*)"
    rf"|(?:^\s*|\b(?:BEGIN|THEN|ELSE|LOOP|IN|QUERY|FOR)\b\s*|>>\s*)"
    rf"EXECUTE(?>(?:\s|\()*)(?:(?:{_ID_RAW}\s*\.\s*)?FORMAT(?>(?:\s|\()*)"
    rf"|{_PG_STR_TYPE}(?>(?:\s|\()*))?)$",
    re.I,
)
_NON_TABLE_ALTER_RE = re.compile(
    r"\bALTER\s+(?!(?:TABLE|FOREIGN\s+TABLE|SCHEMA)\b)[a-z_]\w*\b",
    re.I,
)
_PG_ESC_RE = re.compile(
    r"('')|\\(?:([0-7]{1,3})|x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|(.))"
)
_DQUOTE_SPAN_RE = re.compile(r'"(?:[^"\x00]|"")*"')
_SQL_RE = re.compile(
    r"\b(DROP\s+TABLE|DROP\s+COLUMN|RENAME\s+COLUMN|RENAME\s+TO|DETACH\s+PARTITION)\b",
    re.I,
)
_ALTER_HDR_RE = re.compile(
    r'\bALTER\s+TABLE(?>(?:\s+|(?=["(])))(?>(?:IF\s+EXISTS(?:\s+|(?=["(])))?)'
    r'(?>(?:ONLY(?:\s+|(?=["(])))?)',
    re.I,
)
_ALTER_RE = re.compile(
    rf'\bALTER\s+TABLE(?>(?:\s+|(?=["(])))(?>(?:IF\s+EXISTS(?:\s+|(?=["(])))?)'
    rf'(?>(?:ONLY(?:\s+|(?=["(])))?)(?>\(\s*)?{_TBL}(?:\s*\))?',
    re.I,
)
_ALT_DROP_COL_RE = re.compile(
    r'\bDROP(?>(?:\s+|(?=")))(?!COLUMN\b)(?!CONSTRAINT\b)'
    r'(?>(?:IF\s+EXISTS(?:\s+|(?=")))?)',
    re.I,
)
_ALTER_COL_PREFIX = re.compile(
    rf'\bALTER(?:\s+|(?="))(?:COLUMN(?:\s+|(?=")))?(?:{_ID}|[^\s,;]+)\s*$', re.I
)
_COL_DROP_ATTR = re.compile(r"^(?:DEFAULT|NOT\s+NULL|EXPRESSION|IDENTITY)\b", re.I)
_ALT_REN_COL_RE = re.compile(
    rf'\bRENAME(?>(?:\s+|(?=")))(?!(?:COLUMN|TO|CONSTRAINT)\b)'
    rf'(?=(?:{_ID}(?:\s+|(?<="))|[^\s;]+\s+)TO\b)',
    re.I,
)
_IF_EXISTS_RE = re.compile(r'^\s*IF\s+EXISTS(?:\s+|(?="))', re.I)
_AFTER_TBL = re.compile(rf'^\s*(?>(?:IF\s+EXISTS(?:\s+|(?=")))?){_TBL}', re.I)
_AFTER_COL = re.compile(rf'^\s*(?>(?:IF\s+EXISTS(?:\s+|(?=")))?){_ID}', re.I)
_TAIL_OK = re.compile(r"^(?:CASCADE|RESTRICT)\b", re.I)
_NON_COLS = frozenset(
    {"relationship", "association_proxy", "synonym", "composite", "column_property"}
)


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


def _unq(q: str | None, u: str | None) -> str:
    return q.replace('""', '"') if q is not None else (u or "").lower()


def _tbl(m: re.Match[str] | None) -> str | None:
    if not m:
        return None
    sq, su, tq, tu = m.groups()
    return _norm(_unq(tq, tu), _unq(sq, su) if sq or su else None)


def _str(e: ast.expr | None) -> str | None:
    if isinstance(e, ast.Constant) and isinstance(e.value, str):
        return e.value
    return None


def _attr_name(e: ast.expr | None) -> str | None:
    if isinstance(e, ast.Name):
        return e.id
    if isinstance(e, ast.Attribute):
        return e.attr
    return None


def _dict_lookup(d: ast.Dict, name: str) -> ast.expr | None:
    found: ast.expr | None = None
    for k, v in zip(d.keys, d.values, strict=True):
        if k is None and isinstance(v, ast.Dict):
            if (nested := _dict_lookup(v, name)) is not None:
                found = nested
        elif _str(k) == name:
            found = v
    return found


def _is_static_dict(e: ast.expr) -> bool:
    if not isinstance(e, ast.Dict):
        return False
    for k, v in zip(e.keys, e.values, strict=True):
        if k is None:
            if not _is_static_dict(v):
                return False
        elif _str(k) is None:
            return False
    return True


def _arg(call: ast.Call, pos: int | None, name: str) -> ast.expr | None:
    if pos is not None and len(call.args) > pos:
        if any(isinstance(a, ast.Starred) for a in call.args[: pos + 1]):
            return None
        return call.args[pos]
    found: ast.expr | None = None
    for kw in call.keywords:
        if kw.arg == name:
            found = kw.value
        elif kw.arg is None and isinstance(kw.value, ast.Dict):
            if (nested := _dict_lookup(kw.value, name)) is not None:
                found = nested
    return found


def _walk(node: ast.AST) -> Iterator[ast.AST]:
    yield node
    if isinstance(node, ast.JoinedStr):
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                yield from _walk(v)
        return
    body = getattr(node, "body", None)
    doc = None
    blocks = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    if isinstance(node, blocks) and body and isinstance(body[0], ast.Expr):
        if _str(body[0].value) is not None:
            doc = body[0]
    for child in ast.iter_child_nodes(node):
        if child is doc:
            continue
        is_fn = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        if isinstance(node, ast.Module) and is_fn and child.name == "downgrade":
            continue
        yield from _walk(child)


def parse_orm_sources(sources: Iterable[str]) -> dict[str, set[str]]:
    """Parse SQLAlchemy model sources via ast and return {table: {columns}}."""
    classes: dict[str, tuple[list[str], str | None, str | None, set[str]]] = {}
    for src in sources:
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [b for b in (_attr_name(x) for x in node.bases) if b]
            tablename: str | None = None
            schema: str | None = None
            cols: set[str] = set()
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                ):
                    name, val = stmt.targets[0].id, stmt.value
                elif isinstance(stmt, ast.AnnAssign) and isinstance(
                    stmt.target, ast.Name
                ):
                    name, val = stmt.target.id, stmt.value
                else:
                    continue
                if name == "__tablename__":
                    if val is None or (
                        isinstance(val, ast.Constant) and val.value is None
                    ):
                        continue
                    if (tn := _str(val)) is None:
                        raise ValueError(
                            f"{node.name}: __tablename__ must be a string literal."
                        )
                    tablename = tn
                    continue
                if name == "__table_args__" and val is not None:
                    items = val.elts if isinstance(val, ast.Tuple) else [val]
                    for item in items:
                        if isinstance(item, ast.Dict):
                            for k, v in zip(item.keys, item.values, strict=True):
                                if _str(k) == "schema":
                                    if isinstance(v, ast.Constant) and v.value is None:
                                        continue
                                    if (sv := _str(v)) is None:
                                        raise ValueError(
                                            f"{node.name}: __table_args__ schema "
                                            "must be a string literal."
                                        )
                                    schema = sv
                    continue
                if name.startswith("_"):
                    continue
                call_fn = _attr_name(val.func) if isinstance(val, ast.Call) else None
                if call_fn in ("mapped_column", "Column") and isinstance(val, ast.Call):
                    explicit = (_str(val.args[0]) if val.args else None) or _str(
                        _arg(val, None, "name")
                    )
                    cols.add(explicit or name)
                elif isinstance(stmt, ast.AnnAssign) and call_fn not in _NON_COLS:
                    ann = (
                        stmt.annotation.value
                        if isinstance(stmt.annotation, ast.Subscript)
                        else stmt.annotation
                    )
                    if _attr_name(ann) == "Mapped":
                        cols.add(name)
            prev = classes.get(node.name)
            if prev is None:
                classes[node.name] = (bases, tablename, schema, cols)
            else:
                classes[node.name] = (
                    prev[0] + bases,
                    tablename or prev[1],
                    schema or prev[2],
                    prev[3] | cols,
                )

    def resolve(cname: str, seen: set[str]) -> set[str]:
        if cname in seen or cname not in classes:
            return set()
        seen.add(cname)
        bases, _, _, own = classes[cname]
        out = set(own)
        for b in bases:
            out |= resolve(b, seen)
        return out

    mapped: dict[str, set[str]] = {}
    for cname, (_, tn, schema, _) in classes.items():
        if tn:
            mapped.setdefault(_norm(tn, schema), set()).update(resolve(cname, set()))
    return mapped


def _op_finding(file: str, rev: str, node: ast.Call) -> Finding | None:
    fn = node.func
    if not isinstance(fn, ast.Attribute):
        return None
    if not isinstance(fn.value, ast.Name) or fn.value.id != "op":
        return None
    a = fn.attr
    has_unknown_kw = any(
        k.arg is None and not _is_static_dict(k.value) for k in node.keywords
    )
    if a == "alter_column":
        nc = _arg(node, None, "new_column_name")
        if nc is None or (isinstance(nc, ast.Constant) and nc.value is None):
            if not has_unknown_kw:
                return None
    elif a not in ("drop_table", "rename_table", "drop_column"):
        return None
    se = _arg(node, 2 if a == "rename_table" else None, "schema")
    s_none = isinstance(se, ast.Constant) and se.value is None
    s_ok = (se is None and not has_unknown_kw) or s_none or _str(se) is not None
    t_key = "old_table_name" if a == "rename_table" else "table_name"
    t_raw = _str(_arg(node, 0, t_key))
    is_col = a in ("drop_column", "alter_column")
    rule = "op.alter_column(new_column_name)" if a == "alter_column" else f"op.{a}"
    stmt = _clean(ast.unparse(node))[:120]
    tbl = _norm(t_raw, _str(se)) if s_ok and t_raw else None
    col = _str(_arg(node, 1, "column_name")) if is_col else None
    return Finding(file, node.lineno, rev, rule, stmt, is_col, tbl, col)


def _decode_pg_escape(text: str) -> str:
    """Decode PostgreSQL E'...' backslash escapes and doubled quotes."""
    simple = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}

    def _repl(m: re.Match[str]) -> str:
        dq, octal, hx, u4, u8, other = m.groups()
        if dq is not None:
            return "'"
        if octal is not None:
            return chr(int(octal, 8))
        if hx is not None:
            return chr(int(hx, 16))
        if u4 is not None:
            return chr(int(u4, 16))
        if u8 is not None:
            return chr(int(u8, 16))
        return simple.get(other, other)

    return _PG_ESC_RE.sub(_repl, text)


def _decode_pg_unicode(text: str, esc: str = "\\") -> str:
    """Decode PostgreSQL U&'...' unicode escapes (\\XXXX, \\+XXXXXX, doubled esc)."""
    e = re.escape(esc)
    pat = re.compile(rf"{e}(?:({e})|([0-9a-fA-F]{{4}})|\+([0-9a-fA-F]{{6}}))")

    def _repl(m: re.Match[str]) -> str:
        dbl, u4, u6 = m.groups()
        if dbl is not None:
            return esc
        if u4 is not None:
            return chr(int(u4, 16))
        if u6 is not None:
            return chr(int(u6, 16))
        return m.group(0)

    return pat.sub(_repl, text)


def _skip_ws_comments(text: str, pos: int) -> tuple[int, bool, int]:
    """Skip whitespace and SQL comments from pos; return (new_pos, saw_newline, nl_count)."""
    n = len(text)
    saw_nl = False
    nls = 0
    while pos < n:
        if text[pos].isspace():
            if text[pos] == "\n":
                saw_nl = True
                nls += 1
            pos += 1
        elif text[pos : pos + 2] == "--":
            pos += 2
            while pos < n and text[pos] != "\n":
                pos += 1
        elif text[pos : pos + 2] == "/*":
            depth, pos = 1, pos + 2
            while pos < n and depth > 0:
                if text[pos : pos + 2] == "/*":
                    depth += 1
                    pos += 2
                elif text[pos : pos + 2] == "*/":
                    depth -= 1
                    pos += 2
                else:
                    if text[pos] == "\n":
                        saw_nl = True
                        nls += 1
                    pos += 1
        else:
            break
    return pos, saw_nl, nls


def _read_uescape(text: str, pos: int) -> tuple[str, int, int]:
    """Parse optional SQL UESCAPE '<char>' (allowing comments); return (esc, new_pos, nls)."""
    k, _, nls = _skip_ws_comments(text, pos)
    if text[k : k + 7].upper() != "UESCAPE" or (
        k + 7 < len(text) and (text[k + 7].isalnum() or text[k + 7] == "_")
    ):
        return "\\", pos, 0
    k2, _, nls2 = _skip_ws_comments(text, k + 7)
    if k2 + 2 < len(text) and text[k2] == "'" and text[k2 + 2] == "'":
        return text[k2 + 1], k2 + 3, nls + nls2
    return "\\", pos, 0


def _in_spans(pos: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(lo <= pos < hi for lo, hi in spans)


def _lex_sql(
    text: str, base_line: int = 0, *, fixed_line: bool = False
) -> list[tuple[int, str, bool]]:
    """Lex PostgreSQL SQL into (line_offset, statement, is_fixed_line) chunks."""
    chunks: list[tuple[int, str, bool]] = []
    extra: list[tuple[int, str, bool]] = []
    buf: list[str] = []
    cur_line = base_line
    chunk_line = base_line
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            i += 2
            buf.append("  ")
            while i < n and text[i] != "\n":
                buf.append(" ")
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            depth, i = 1, i + 2
            buf.append("  ")
            while i < n and depth > 0:
                if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                    depth += 1
                    buf.append("  ")
                    i += 2
                elif text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    depth -= 1
                    buf.append("  ")
                    i += 2
                else:
                    if text[i] == "\n":
                        cur_line += 1
                        buf.append("\n")
                    else:
                        buf.append(" ")
                    i += 1
        elif ch == '"':
            buf.append(ch)
            i += 1
            while i < n:
                if text[i] == "\n":
                    cur_line += 1
                buf.append(text[i])
                if text[i] == '"':
                    i += 1
                    if i < n and text[i] == '"':
                        buf.append('"')
                        i += 1
                        continue
                    break
                i += 1
        elif (
            ch in ("u", "U")
            and i + 2 < n
            and text[i + 1 : i + 3] == '&"'
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in ("_", "$")))
        ):
            j = i + 3
            raw_parts: list[str] = []
            nl_count = 0
            while j < n:
                if text[j] == "\n":
                    nl_count += 1
                if text[j] == '"':
                    j += 1
                    if j < n and text[j] == '"':
                        raw_parts.append('"')
                        j += 1
                        continue
                    break
                raw_parts.append(text[j])
                j += 1
            uesc, j, unls = _read_uescape(text, j)
            decoded_id = _decode_pg_unicode("".join(raw_parts), uesc)
            buf.append(
                '"'
                + decoded_id.replace('"', '""').replace("\n", " ")
                + '"'
                + "\n" * (nl_count + unls)
            )
            cur_line += nl_count + unls
            i = j
        elif (
            ch == "'"
            or (
                ch in ("e", "E", "n", "N")
                and i + 1 < n
                and text[i + 1] == "'"
                and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in ("_", "$")))
            )
            or (
                ch in ("u", "U")
                and i + 2 < n
                and text[i + 1 : i + 3] == "&'"
                and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in ("_", "$")))
            )
        ):
            is_esc = ch in ("e", "E")
            is_nat = ch in ("n", "N")
            is_uni = ch in ("u", "U")
            prefix_len = 3 if is_uni else (2 if (is_esc or is_nat) else 1)
            lit_line = cur_line
            parts: list[str] = []
            nl_count = 0
            cur = i + prefix_len
            while True:
                j = cur
                while j < n:
                    if is_esc and text[j] == "\\" and j + 1 < n:
                        j += 2
                    elif text[j] == "'":
                        if j + 1 < n and text[j + 1] == "'":
                            j += 2
                        else:
                            break
                    else:
                        j += 1
                seg = text[cur:j]
                parts.append(
                    _decode_pg_escape(seg) if is_esc else seg.replace("''", "'")
                )
                nl_count += seg.count("\n")
                i = j + 1 if j < n else n
                # PostgreSQL quotecontinue allows whitespace and comments with a newline.
                k, saw_nl, sep_nls = _skip_ws_comments(text, i)
                if saw_nl and k < n and text[k] == "'":
                    nl_count += sep_nls
                    cur = k + 1
                    continue
                break
            uesc = "\\"
            if is_uni:
                uesc, i, unls = _read_uescape(text, i)
                nl_count += unls
            cur_line += nl_count
            if _EXEC_BODY_RE.search("".join(buf)):
                body = "".join(parts)
                if is_uni:
                    body = _decode_pg_unicode(body, uesc)
                extra.extend(_lex_sql(body, lit_line, fixed_line=(is_esc or is_uni)))
            buf.append("''" + "\n" * nl_count)
        elif (
            ch == "$"
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in ("_", "$")))
            and (dm := _DOLLAR_TAG_RE.match(text, i))
        ):
            tag = dm.group(0)
            lit_line = cur_line
            start_inner = dm.end()
            end = text.find(tag, start_inner)
            raw_inner = text[start_inner : (n if end == -1 else end)]
            nl_count = raw_inner.count("\n")
            cur_line += nl_count
            if _EXEC_BODY_RE.search("".join(buf)):
                extra.extend(_lex_sql(raw_inner, lit_line, fixed_line=fixed_line))
            buf.append("''" + "\n" * nl_count)
            i = n if end == -1 else end + len(tag)
        elif ch == ";":
            if stmt := "".join(buf):
                chunks.append((chunk_line, stmt, fixed_line))
            buf = []
            i += 1
            chunk_line = cur_line
        else:
            if ch == "\n":
                cur_line += 1
            buf.append(ch)
            i += 1
    if stmt := "".join(buf):
        chunks.append((chunk_line, stmt, fixed_line))
    return chunks + extra


def _split_sql_commas(text: str) -> list[str]:
    """Split a SQL list on commas outside double-quoted identifiers."""
    parts: list[str] = []
    start = 0
    in_quote = False
    i = 0
    n = len(text)
    while i < n:
        if text[i] == '"':
            if in_quote and i + 1 < n and text[i + 1] == '"':
                i += 2
                continue
            in_quote = not in_quote
        elif text[i] == "," and not in_quote:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _scan_sql(
    text: str,
    lineno: int,
    file: str,
    rev: str,
    *,
    stmt_override: str | None = None,
) -> list[Finding]:
    out: list[Finding] = []
    for chunk_line, chunk, is_fixed in _lex_sql(text):
        qspans = [m.span() for m in _DQUOTE_SPAN_RE.finditer(chunk)]
        alter = _ALTER_RE.search(chunk)
        if alter is not None and _in_spans(alter.start(), qspans):
            alter = None
        stmt = stmt_override or _clean(chunk)[:120]
        for m in _SQL_RE.finditer(chunk):
            if _in_spans(m.start(), qspans):
                continue
            kw = " ".join(m.group(1).upper().split())
            line = (
                lineno
                + chunk_line
                + (0 if is_fixed else chunk[: m.start()].count("\n"))
            )
            tail = chunk[m.end() :]
            if kw == "DROP TABLE":
                after = _IF_EXISTS_RE.sub("", tail, count=1)
                tbls: list[str | None] = []
                for part in _split_sql_commas(after):
                    p = part.strip()
                    if not p:
                        continue
                    tm = _AFTER_TBL.match(p)
                    if tm:
                        tbls.append(_tbl(tm))
                        rest = p[tm.end() :].strip()
                        if rest and not _TAIL_OK.match(rest):
                            tbls.append(None)
                    else:
                        tbls.append(None)
                if not tbls:
                    tbls = [None]
                for t in tbls:
                    out.append(Finding(file, line, rev, f"SQL {kw}", stmt, False, t))
            elif kw in ("DROP COLUMN", "RENAME COLUMN"):
                tbl = _tbl(alter) if alter and alter.start() < m.start() else None
                cm = _AFTER_COL.match(tail)
                col = _unq(cm.group(1), cm.group(2)) if cm else None
                out.append(Finding(file, line, rev, f"SQL {kw}", stmt, True, tbl, col))
            elif kw == "RENAME TO":
                if alter is None and _NON_TABLE_ALTER_RE.search(chunk):
                    continue
                gap = chunk[alter.end() : m.start()].strip() if alter else "x"
                tbl = _tbl(alter) if not gap else None
                out.append(Finding(file, line, rev, f"SQL {kw}", stmt, False, tbl))
            else:
                tbl = _tbl(_AFTER_TBL.match(tail))
                out.append(Finding(file, line, rev, f"SQL {kw}", stmt, False, tbl))
        alter_hdr = alter or _ALTER_HDR_RE.search(chunk)
        if alter_hdr is not None and not _in_spans(alter_hdr.start(), qspans):
            tbl = _tbl(alter) if alter is not None else None
            rest_alter = chunk[alter_hdr.end() :]
            for regex, rule in (
                (_ALT_DROP_COL_RE, "SQL DROP COLUMN"),
                (_ALT_REN_COL_RE, "SQL RENAME COLUMN"),
            ):
                for m in regex.finditer(rest_alter):
                    pos = alter_hdr.end() + m.start()
                    if _in_spans(pos, qspans):
                        continue
                    tail_m = rest_alter[m.end() :]
                    if (
                        rule == "SQL DROP COLUMN"
                        and _ALTER_COL_PREFIX.search(rest_alter[: m.start()])
                        and _COL_DROP_ATTR.match(tail_m)
                    ):
                        continue
                    line = (
                        lineno
                        + chunk_line
                        + (0 if is_fixed else chunk[:pos].count("\n"))
                    )
                    cm = _AFTER_COL.match(tail_m)
                    col = _unq(cm.group(1), cm.group(2)) if cm else None
                    out.append(Finding(file, line, rev, rule, stmt, True, tbl, col))
    return out


def _iter_module_nodes(node: ast.AST) -> Iterator[ast.AST]:
    for child in ast.iter_child_nodes(node):
        yield child
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from _iter_module_nodes(child)


def _read_revision(source: str, file: str) -> str:
    tree = ast.parse(source, filename=file)
    revs: list[str] = []
    allowed_stores: set[int] = set()
    for s in tree.body:
        if (
            isinstance(s, ast.Assign)
            and len(s.targets) == 1
            and isinstance(s.targets[0], ast.Name)
            and s.targets[0].id == "revision"
        ):
            val = _str(s.value)
            if val is None:
                raise ValueError(f"{file}: revision must be a string literal.")
            revs.append(val)
            allowed_stores.add(id(s.targets[0]))
        elif (
            isinstance(s, ast.AnnAssign)
            and isinstance(s.target, ast.Name)
            and s.target.id == "revision"
        ):
            if s.value is None:
                allowed_stores.add(id(s.target))
                continue
            val = _str(s.value)
            if val is None:
                raise ValueError(f"{file}: revision must be a string literal.")
            revs.append(val)
            allowed_stores.add(id(s.target))
    for node in _iter_module_nodes(tree):
        if (
            isinstance(node, ast.Name)
            and node.id == "revision"
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and id(node) not in allowed_stores
        ):
            raise ValueError(
                f"{file}: expected exactly one static revision = '...' assignment."
            )
        if isinstance(node, (ast.Import, ast.ImportFrom)) and any(
            (a.asname or a.name.split(".")[0]) == "revision" for a in node.names
        ):
            raise ValueError(
                f"{file}: expected exactly one static revision = '...' assignment."
            )
        if (
            isinstance(
                node,
                (
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                    ast.ExceptHandler,
                    ast.MatchAs,
                    ast.MatchStar,
                ),
            )
            and node.name == "revision"
        ) or (isinstance(node, ast.MatchMapping) and node.rest == "revision"):
            raise ValueError(
                f"{file}: expected exactly one static revision = '...' assignment."
            )
    if len(revs) != 1:
        raise ValueError(
            f"{file}: expected exactly one static revision = '...' assignment "
            f"(found {len(revs)})."
        )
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
            text = "".join(_str(v) or "\x00" for v in node.values)
            stmt = _clean(ast.unparse(node))[:120]
            findings.extend(_scan_sql(text, node.lineno, file, rev, stmt_override=stmt))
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
        tbl = _norm(table, schema or None)
        for col in cols or (None,):
            allowed.add((raw["revision"], tbl, col))
    return allowed


def _is_mapped(table: str, column: str | None, mapped: Mapping[str, set[str]]) -> bool:
    if table not in mapped:
        return False
    return column is None or column in mapped[table]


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
        if _is_mapped(tbl, f.column, mapped):
            errors.append(
                f"{loc}: rule 1, base ORM still maps {target} (no override); "
                f"stop reading it in one release, then drop it in a later one "
                f"-- {f.stmt}"
            )
        elif key not in allowed:
            errors.append(
                f"{loc}: rule 2, no matching entry in {drops_file} for {target} "
                f"-- {f.stmt}"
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
            if _is_mapped(tbl, col, mapped):
                target = f"{tbl}.{col}" if col else tbl
                errors.append(
                    f"{loc}: rule 1, base ORM still maps {target} (no override); "
                    f"stop reading it in one release, then drop it in a later "
                    f"one -- {f.stmt}"
                )
    revs = set(new_revisions)
    for rev, tbl, col in sorted(allowed - used, key=lambda k: (k[0], k[1], k[2] or "")):
        if rev in revs:
            target = f"{tbl}.{col}" if col else tbl
            errors.append(
                f"{drops_file} [{_clean(rev)}] (rule 2, stale entry): {target} "
                f"is not dropped by {_clean(rev)}."
            )
    return errors


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=check)


def _git_blob_sha(raw: bytes) -> str:
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()


def _ls_tree_versions(ref: str) -> list[tuple[str, str]]:
    out = _git("ls-tree", ref, "alembic/versions/").stdout
    items: list[tuple[str, str]] = []
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if (
            len(parts) == 3
            and path.endswith(".py")
            and Path(path).name != "__init__.py"
        ):
            items.append((parts[2], path))
    return sorted(items, key=lambda item: item[1])


def _check_alembic_ini(ini_text: str) -> None:
    """Reject alembic.ini settings that would load revisions outside alembic/versions."""
    cfg = configparser.RawConfigParser(inline_comment_prefixes=("#", ";"))
    cfg.read_string(ini_text)
    if not cfg.has_section("alembic"):
        raise ValueError("alembic.ini is missing [alembic] section.")
    sec = cfg["alembic"]
    script_loc = sec.get("script_location", "").strip()
    if script_loc and Path(script_loc) != Path("alembic"):
        raise ValueError(
            f"alembic.ini script_location={script_loc!r} is unsupported by the "
            "static drop scanner (expected 'alembic')."
        )
    ver_locs = sec.get("version_locations", "").strip()
    if ver_locs and Path(ver_locs) != Path("alembic/versions"):
        raise ValueError(
            f"alembic.ini version_locations={ver_locs!r} is unsupported by the "
            "static drop scanner."
        )
    for flag in ("recursive_version_locations", "sourceless"):
        if sec.get(flag, "").strip().lower() in ("1", "true", "yes", "on"):
            raise ValueError(
                f"alembic.ini {flag}=true is unsupported by the static drop scanner."
            )


def _load_from_roots(
    base_root: Path, head_root: Path
) -> tuple[list[tuple[str, str]], list[str], bool]:
    head_ini = head_root / "alembic.ini"
    if head_ini.is_file():
        _check_alembic_ini(head_ini.read_text(encoding="utf-8"))
    base_v = base_root / "alembic" / "versions"
    head_v = head_root / "alembic" / "versions"
    for label, d in (("Base", base_v), ("Head", head_v)):
        if not d.is_dir():
            raise ValueError(f"{label} versions directory not found: {d}")
    base_blobs: set[bytes] = set()
    base_revs: set[str] = set()
    for p in sorted(base_v.glob("*.py")):
        if p.name == "__init__.py":
            continue
        raw = p.read_bytes()
        base_blobs.add(raw)
        base_revs.add(_read_revision(raw.decode("utf-8"), str(p)))
    new_files: list[tuple[str, str]] = []
    for p in sorted(head_v.glob("*.py")):
        if p.name == "__init__.py":
            continue
        raw = p.read_bytes()
        if raw in base_blobs:
            continue
        src = raw.decode("utf-8")
        if _read_revision(src, str(p)) not in base_revs:
            new_files.append((str(p), src))
    has_tracecat = (base_root / "tracecat").is_dir()
    orm_root = base_root / "tracecat" if has_tracecat else base_root
    orm_sources: list[str] = []
    for p in sorted(orm_root.rglob("*.py")):
        rel = p.relative_to(base_root).parts
        if rel[0] in ("alembic", "tests", ".venv"):
            continue
        text = p.read_text(encoding="utf-8")
        if "__tablename__" in text:
            orm_sources.append(text)
    return new_files, orm_sources, has_tracecat


def _load_from_git(
    base_ref: str, head_ref: str | None
) -> tuple[list[tuple[str, str]], list[str], bool]:
    if head_ref is None:
        head_ini = Path("alembic.ini")
        if head_ini.is_file():
            _check_alembic_ini(head_ini.read_text(encoding="utf-8"))
    else:
        ini_res = _git("show", f"{head_ref}:alembic.ini", check=False)
        if ini_res.returncode == 0:
            _check_alembic_ini(ini_res.stdout)
    base_items = _ls_tree_versions(base_ref)
    base_shas = {sha for sha, _ in base_items}
    if head_ref is None:
        head_v = Path("alembic/versions")
        head_raw = [
            (str(p), p.read_bytes())
            for p in sorted(head_v.glob("*.py"))
            if p.name != "__init__.py"
        ]
        head_shas = {_git_blob_sha(raw) for _, raw in head_raw}
        candidates = [
            (path, raw.decode("utf-8"))
            for path, raw in head_raw
            if _git_blob_sha(raw) not in base_shas
        ]
    else:
        head_items = _ls_tree_versions(head_ref)
        head_shas = {sha for sha, _ in head_items}
        candidates = [
            (path, _git("show", f"{head_ref}:{path}").stdout)
            for sha, path in head_items
            if sha not in base_shas
        ]
    base_revs = {
        _read_revision(_git("show", f"{base_ref}:{path}").stdout, path)
        for sha, path in base_items
        if sha not in head_shas
    }
    new_files = [
        (path, src)
        for path, src in candidates
        if _read_revision(src, path) not in base_revs
    ]
    grep = _git("grep", "-l", "__tablename__", base_ref, "--", "tracecat/", check=False)
    if grep.returncode not in (0, 1):
        raise RuntimeError(grep.stderr.strip() or "git grep failed")
    orm_paths = sorted(
        {
            "tracecat/db/models.py",
            *(
                p
                for line in grep.stdout.splitlines()
                if ":" in line and (p := line.split(":", 1)[1]).endswith(".py")
            ),
        }
    )
    orm_sources = []
    for p in orm_paths:
        res = _git("show", f"{base_ref}:{p}", check=False)
        if res.returncode == 0:
            orm_sources.append(res.stdout)
    return new_files, orm_sources, True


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
        if args.base_root is not None:
            new_files, orm_sources, require_orm = _load_from_roots(
                args.base_root, args.head_root
            )
        else:
            new_files, orm_sources, require_orm = _load_from_git(
                args.base_ref, args.head_ref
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
        f"Migration drop check OK: {len(new_files)} new revision(s), "
        f"{len(all_findings)} drop(s) checked."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
