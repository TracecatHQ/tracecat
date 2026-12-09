#!/usr/bin/env python3
"""Static scan for table/column drops and renames in new Alembic revisions."""

import argparse
import ast
import re
import sys
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DOCS = 'alembic/AGENTS.md, section "Dropping tables and columns"'
_ID = r'(?:"((?:[^"]|"")+)"|([a-z_][a-z0-9_$]*))'
_TBL = rf'(?:{_ID}\s*\.\s*)?{_ID}(?![.\w%$"])'
_SQL_RE = re.compile(
    r"\b(DROP\s+TABLE|DROP\s+COLUMN|RENAME\s+COLUMN|RENAME\s+TO|DETACH\s+PARTITION)\b",
    re.I,
)
_ALTER_RE = re.compile(
    rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_TBL}", re.I
)
_AFTER_TBL = re.compile(rf"^\s*(?:IF\s+EXISTS\s+)?{_TBL}", re.I)
_AFTER_COL = re.compile(rf'^\s*(?:IF\s+EXISTS\s+)?{_ID}(?![.\w%$"])', re.I)
_COMMA_TBL = re.compile(rf"^\s*,\s*{_TBL}", re.I)
_TAIL_OK = re.compile(r"^(?:CASCADE|RESTRICT)\b", re.I)


@dataclass(frozen=True)
class Finding:
    file: Path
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


def _norm(table: str, schema: str | None = None) -> str:
    return (
        f"{schema}.{table}"
        if schema and schema != "public"
        else table.removeprefix("public.")
    )


def _unq(q: str | None, u: str | None) -> str:
    return q.replace('""', '"') if q is not None else (u or "").lower()


def _tbl(m: re.Match[str] | None) -> str | None:
    if not m:
        return None
    sq, su, tq, tu = m.groups()
    return _norm(_unq(tq, tu), _unq(sq, su) if sq or su else None)


def _str(e: ast.expr | None) -> str | None:
    return e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None


def _arg(call: ast.Call, pos: int | None, name: str) -> ast.expr | None:
    if pos is not None and len(call.args) > pos:
        if any(isinstance(a, ast.Starred) for a in call.args[: pos + 1]):
            return None
        return call.args[pos]
    return next((k.value for k in call.keywords if k.arg == name), None)


def _walk(node: ast.AST) -> Iterator[ast.AST]:
    yield node
    if isinstance(node, ast.JoinedStr):
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                yield from _walk(v)
        return
    body = getattr(node, "body", None)
    blocks = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    doc = (
        body[0]
        if isinstance(node, blocks)
        and body
        and isinstance(body[0], ast.Expr)
        and _str(body[0].value) is not None
        else None
    )
    for child in ast.iter_child_nodes(node):
        if child is doc:
            continue
        if (
            isinstance(node, ast.Module)
            and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            and child.name == "downgrade"
        ):
            continue
        yield from _walk(child)


def _op_finding(path: Path, rev: str, node: ast.Call) -> Finding | None:
    fn = node.func
    if (
        not isinstance(fn, ast.Attribute)
        or not isinstance(fn.value, ast.Name)
        or fn.value.id != "op"
    ):
        return None
    a = fn.attr
    if a == "alter_column":
        nc = _arg(node, None, "new_column_name")
        if nc is None or (isinstance(nc, ast.Constant) and nc.value is None):
            return None
    elif a not in ("drop_table", "rename_table", "drop_column"):
        return None
    se = _arg(node, 2 if a == "rename_table" else None, "schema")
    s_ok = (
        (se is None and not any(k.arg is None for k in node.keywords))
        or (isinstance(se, ast.Constant) and se.value is None)
        or _str(se) is not None
    )
    t_raw = _str(
        _arg(node, 0, "old_table_name" if a == "rename_table" else "table_name")
    )
    is_col = a in ("drop_column", "alter_column")
    rule = "op.alter_column(new_column_name)" if a == "alter_column" else f"op.{a}"
    stmt = " ".join(ast.unparse(node).split())[:120]
    tbl = _norm(t_raw, _str(se)) if s_ok and t_raw else None
    col = _str(_arg(node, 1, "column_name")) if is_col else None
    return Finding(path, node.lineno, rev, rule, stmt, is_col, tbl, col)


def _scan_sql(text: str, lineno: int, path: Path, rev: str) -> list[Finding]:
    out, off = [], 0
    for chunk in text.split(";"):
        alter = _ALTER_RE.search(chunk)
        for m in _SQL_RE.finditer(chunk):
            kw = " ".join(m.group(1).upper().split())
            line, stmt, tail = (
                lineno + text[: off + m.start()].count("\n"),
                " ".join(chunk.split())[:120],
                chunk[m.end() :],
            )
            if kw == "DROP TABLE":
                tm, tbls = _AFTER_TBL.match(tail), []
                while tm:
                    tbls.append(_tbl(tm))
                    tail = tail[tm.end() :]
                    tm = _COMMA_TBL.match(tail)
                rest = tail.strip()
                if not tbls or (rest and not _TAIL_OK.match(rest)):
                    tbls = [None]
                out.extend(
                    Finding(path, line, rev, f"SQL {kw}", stmt, False, t) for t in tbls
                )
            elif kw in ("DROP COLUMN", "RENAME COLUMN"):
                tbl = _tbl(alter) if alter and alter.start() < m.start() else None
                cm = _AFTER_COL.match(tail)
                col = _unq(cm.group(1), cm.group(2)) if cm else None
                out.append(Finding(path, line, rev, f"SQL {kw}", stmt, True, tbl, col))
            elif kw == "RENAME TO":
                tbl = (
                    _tbl(alter)
                    if alter and not chunk[alter.end() : m.start()].strip()
                    else None
                )
                out.append(Finding(path, line, rev, f"SQL {kw}", stmt, False, tbl))
            else:
                out.append(
                    Finding(
                        path,
                        line,
                        rev,
                        f"SQL {kw}",
                        stmt,
                        False,
                        _tbl(_AFTER_TBL.match(tail)),
                    )
                )
        off += len(chunk) + 1
    return out


def scan_file(path: Path) -> tuple[str, list[Finding]]:
    """Parse one Alembic revision file statically and return (revision, findings)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rev = None
    for s in tree.body:
        if isinstance(s, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "revision" for t in s.targets
        ):
            rev = _str(s.value)
        elif (
            isinstance(s, ast.AnnAssign)
            and isinstance(s.target, ast.Name)
            and s.target.id == "revision"
        ):
            rev = _str(s.value)
        if rev is not None:
            break
    if rev is None:
        raise ValueError(f"{path}: missing static revision = '...' assignment.")
    findings: list[Finding] = []
    for node in _walk(tree):
        if isinstance(node, ast.Call):
            if f := _op_finding(path, rev, node):
                findings.append(f)
        elif isinstance(node, ast.JoinedStr):
            text = "".join(_str(v) or "\x00" for v in node.values)
            stmt = " ".join(ast.unparse(node).split())[:120]
            for m in _SQL_RE.finditer(text):
                kw = " ".join(m.group(1).upper().split())
                line = node.lineno + text[: m.start()].count("\n")
                findings.append(
                    Finding(path, line, rev, f"SQL {kw}", stmt, "COLUMN" in kw)
                )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            findings.extend(_scan_sql(node.value, node.lineno, path, rev))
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
        if (
            not isinstance(cols, list)
            or ("columns" in raw and not cols)
            or not all(isinstance(c, str) and c.strip() for c in cols)
        ):
            raise ValueError(f"{where}: 'columns' must be a non-empty string list.")
        schema, dot, table = raw["table"].rpartition(".")
        if not table.strip() or (dot and not schema.strip()):
            raise ValueError(f"{where}: invalid table name {raw['table']!r}.")
        tbl = _norm(table, schema or None)
        allowed.update((raw["revision"], tbl, col) for col in (cols or (None,)))
    return allowed


def check_findings(
    findings: Sequence[Finding],
    allowed: set[tuple[str, str, str | None]],
    new_revisions: Iterable[str],
    drops_file: Path = Path("alembic/drops.toml"),
) -> list[str]:
    """Match findings against drops.toml entries and return error lines."""
    used_parsed: set[tuple[str, str, str | None]] = set()
    used: set[tuple[str, str, str | None]] = set()
    errors: list[str] = []
    for f in findings:
        if not f.parsed:
            continue
        key = (f.revision, f.table or "", f.column)
        if key in allowed:
            used_parsed.add(key)
            used.add(key)
        else:
            target = f"{f.table}.{f.column}" if f.column else f.table
            errors.append(
                f"{f.file}:{f.line} [{f.revision}] ({f.rule}): no matching entry in {drops_file} for {target} -- {f.stmt}"
            )
    for f in findings:
        if f.parsed:
            continue
        cands = {
            k
            for k in (allowed - used_parsed)
            if k[0] == f.revision
            and (f.table is None or k[1] == f.table)
            and ((k[2] is not None) == f.is_col)
            and (f.column is None or k[2] == f.column)
        }
        if cands:
            used.update(cands)
        else:
            errors.append(
                f"{f.file}:{f.line} [{f.revision}] ({f.rule}): target cannot be read statically; add an entry naming what this drops -- {f.stmt}"
            )
    revs = set(new_revisions)
    for rev, tbl, col in sorted(allowed - used, key=lambda k: (k[0], k[1], k[2] or "")):
        if rev in revs:
            target = f"{tbl}.{col}" if col else tbl
            errors.append(
                f"{drops_file} [{rev}] (stale entry): {target} is not dropped by {rev}."
            )
    return errors


def find_new_files(base_dir: Path, head_dir: Path) -> list[Path]:
    """Return revision files added under versions/ compared with base_dir."""
    base_v, head_v = base_dir / "versions", head_dir / "versions"
    for label, d in (("Base", base_v), ("Head", head_v)):
        if not d.is_dir():
            raise ValueError(f"{label} versions directory not found: {d}")
    base_names = {p.name for p in base_v.glob("*.py") if p.name != "__init__.py"}
    return sorted(
        p
        for p in head_v.glob("*.py")
        if p.name != "__init__.py" and p.name not in base_names
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-dir", type=Path, required=True, help="Base alembic dir."
    )
    parser.add_argument("--head-dir", type=Path, default=Path("alembic"))
    parser.add_argument("--drops-file", type=Path, default=None)
    args = parser.parse_args(argv)
    drops_file = args.drops_file or (args.head_dir / "drops.toml")
    try:
        allowed = parse_entries(
            tomllib.loads(drops_file.read_text(encoding="utf-8")), drops_file
        )
        new_files = find_new_files(args.base_dir, args.head_dir)
        scanned = [scan_file(p) for p in new_files]
        all_findings = [f for _, fs in scanned for f in fs]
        errors = check_findings(
            all_findings, allowed, [r for r, _ in scanned], drops_file
        )
    except (ValueError, OSError, SyntaxError, tomllib.TOMLDecodeError) as exc:
        print(f"Migration drop check failed: {exc}", file=sys.stderr)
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
