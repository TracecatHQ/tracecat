#!/usr/bin/env python3
"""Static scan for table/column drops and renames in new Alembic revisions.

Rule 1 (no override): fail if the base branch's ORM source (parsed via ast,
with no imports or database) still maps the dropped or renamed table/column.
Rule 2: every other drop/rename needs a matching entry in alembic/drops.toml,
and entries for new revisions must match a flagged drop.
"""

import argparse
import ast
import re
import subprocess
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
                    tablename = _str(val) or tablename
                    continue
                if name == "__table_args__" and val is not None:
                    items = val.elts if isinstance(val, ast.Tuple) else [val]
                    for item in items:
                        if isinstance(item, ast.Dict):
                            for k, v in zip(item.keys, item.values, strict=True):
                                if _str(k) == "schema" and (sv := _str(v)):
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
    if a == "alter_column":
        nc = _arg(node, None, "new_column_name")
        if nc is None or (isinstance(nc, ast.Constant) and nc.value is None):
            return None
    elif a not in ("drop_table", "rename_table", "drop_column"):
        return None
    se = _arg(node, 2 if a == "rename_table" else None, "schema")
    has_kw = any(k.arg is None for k in node.keywords)
    s_none = isinstance(se, ast.Constant) and se.value is None
    s_ok = (se is None and not has_kw) or s_none or _str(se) is not None
    t_key = "old_table_name" if a == "rename_table" else "table_name"
    t_raw = _str(_arg(node, 0, t_key))
    is_col = a in ("drop_column", "alter_column")
    rule = "op.alter_column(new_column_name)" if a == "alter_column" else f"op.{a}"
    stmt = " ".join(ast.unparse(node).split())[:120]
    tbl = _norm(t_raw, _str(se)) if s_ok and t_raw else None
    col = _str(_arg(node, 1, "column_name")) if is_col else None
    return Finding(file, node.lineno, rev, rule, stmt, is_col, tbl, col)


def _scan_sql(text: str, lineno: int, file: str, rev: str) -> list[Finding]:
    out: list[Finding] = []
    off = 0
    for chunk in text.split(";"):
        alter = _ALTER_RE.search(chunk)
        for m in _SQL_RE.finditer(chunk):
            kw = " ".join(m.group(1).upper().split())
            line = lineno + text[: off + m.start()].count("\n")
            stmt = " ".join(chunk.split())[:120]
            tail = chunk[m.end() :]
            if kw == "DROP TABLE":
                tm, tbls = _AFTER_TBL.match(tail), []
                while tm:
                    tbls.append(_tbl(tm))
                    tail = tail[tm.end() :]
                    tm = _COMMA_TBL.match(tail)
                rest = tail.strip()
                if not tbls or (rest and not _TAIL_OK.match(rest)):
                    tbls = [None]
                for t in tbls:
                    out.append(Finding(file, line, rev, f"SQL {kw}", stmt, False, t))
            elif kw in ("DROP COLUMN", "RENAME COLUMN"):
                tbl = _tbl(alter) if alter and alter.start() < m.start() else None
                cm = _AFTER_COL.match(tail)
                col = _unq(cm.group(1), cm.group(2)) if cm else None
                out.append(Finding(file, line, rev, f"SQL {kw}", stmt, True, tbl, col))
            elif kw == "RENAME TO":
                gap = chunk[alter.end() : m.start()].strip() if alter else "x"
                tbl = _tbl(alter) if not gap else None
                out.append(Finding(file, line, rev, f"SQL {kw}", stmt, False, tbl))
            else:
                tbl = _tbl(_AFTER_TBL.match(tail))
                out.append(Finding(file, line, rev, f"SQL {kw}", stmt, False, tbl))
        off += len(chunk) + 1
    return out


def scan_source(source: str, file: str) -> tuple[str, list[Finding]]:
    """Parse one Alembic revision source statically and return (revision, findings)."""
    tree = ast.parse(source, filename=file)
    rev = None
    for s in tree.body:
        if isinstance(s, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "revision" for t in s.targets):
                rev = _str(s.value)
        elif isinstance(s, ast.AnnAssign):
            if isinstance(s.target, ast.Name) and s.target.id == "revision":
                rev = _str(s.value)
        if rev is not None:
            break
    if rev is None:
        raise ValueError(f"{file}: missing static revision = '...' assignment.")
    findings: list[Finding] = []
    for node in _walk(tree):
        if isinstance(node, ast.Call):
            if f := _op_finding(file, rev, node):
                findings.append(f)
        elif isinstance(node, ast.JoinedStr):
            text = "".join(_str(v) or "\x00" for v in node.values)
            stmt = " ".join(ast.unparse(node).split())[:120]
            for m in _SQL_RE.finditer(text):
                kw = " ".join(m.group(1).upper().split())
                line = node.lineno + text[: m.start()].count("\n")
                findings.append(
                    Finding(file, line, rev, f"SQL {kw}", stmt, "COLUMN" in kw)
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
        if key in allowed:
            used_parsed.add(key)
            used.add(key)
        if _is_mapped(tbl, f.column, mapped):
            errors.append(
                f"{f.file}:{f.line} [{f.revision}] ({f.rule}): rule 1, base ORM "
                f"still maps {target} (no override); stop reading it in one "
                f"release, then drop it in a later one -- {f.stmt}"
            )
        elif key not in allowed:
            errors.append(
                f"{f.file}:{f.line} [{f.revision}] ({f.rule}): rule 2, no matching "
                f"entry in {drops_file} for {target} -- {f.stmt}"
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
        if not cands:
            errors.append(
                f"{f.file}:{f.line} [{f.revision}] ({f.rule}): rule 2, target "
                f"cannot be read statically; add an entry naming what this drops "
                f"-- {f.stmt}"
            )
            continue
        used.update(cands)
        for _, tbl, col in sorted(cands, key=lambda k: (k[1], k[2] or "")):
            if _is_mapped(tbl, col, mapped):
                target = f"{tbl}.{col}" if col else tbl
                errors.append(
                    f"{f.file}:{f.line} [{f.revision}] ({f.rule}): rule 1, base ORM "
                    f"still maps {target} (no override); stop reading it in one "
                    f"release, then drop it in a later one -- {f.stmt}"
                )
    revs = set(new_revisions)
    for rev, tbl, col in sorted(allowed - used, key=lambda k: (k[0], k[1], k[2] or "")):
        if rev in revs:
            target = f"{tbl}.{col}" if col else tbl
            errors.append(
                f"{drops_file} [{rev}] (rule 2, stale entry): {target} is not "
                f"dropped by {rev}."
            )
    return errors


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=check)


def _load_from_roots(
    base_root: Path, head_root: Path
) -> tuple[list[tuple[str, str]], list[str]]:
    base_v = base_root / "alembic" / "versions"
    head_v = head_root / "alembic" / "versions"
    for label, d in (("Base", base_v), ("Head", head_v)):
        if not d.is_dir():
            raise ValueError(f"{label} versions directory not found: {d}")
    base_names = {p.name for p in base_v.glob("*.py") if p.name != "__init__.py"}
    new_files = [
        (str(p), p.read_text(encoding="utf-8"))
        for p in sorted(head_v.glob("*.py"))
        if p.name != "__init__.py" and p.name not in base_names
    ]
    orm_root = (
        base_root / "tracecat" if (base_root / "tracecat").is_dir() else base_root
    )
    orm_sources: list[str] = []
    for p in sorted(orm_root.rglob("*.py")):
        rel = p.relative_to(base_root).parts
        if rel[0] in ("alembic", "tests", ".venv"):
            continue
        text = p.read_text(encoding="utf-8")
        if "__tablename__" in text:
            orm_sources.append(text)
    return new_files, orm_sources


def _load_from_git(
    base_ref: str, head_ref: str | None
) -> tuple[list[tuple[str, str]], list[str]]:
    base_ls = _git("ls-tree", "--name-only", base_ref, "alembic/versions/").stdout
    base_names = {
        Path(line).name for line in base_ls.splitlines() if line.endswith(".py")
    }
    if head_ref is None:
        head_v = Path("alembic/versions")
        new_files = [
            (str(p), p.read_text(encoding="utf-8"))
            for p in sorted(head_v.glob("*.py"))
            if p.name != "__init__.py" and p.name not in base_names
        ]
    else:
        head_ls = _git("ls-tree", "--name-only", head_ref, "alembic/versions/").stdout
        new_paths = sorted(
            line
            for line in head_ls.splitlines()
            if line.endswith(".py")
            and Path(line).name != "__init__.py"
            and Path(line).name not in base_names
        )
        new_files = [(p, _git("show", f"{head_ref}:{p}").stdout) for p in new_paths]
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
    return new_files, orm_sources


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
            new_files, orm_sources = _load_from_roots(args.base_root, args.head_root)
        else:
            new_files, orm_sources = _load_from_git(args.base_ref, args.head_ref)
        mapped = parse_orm_sources(orm_sources) if new_files else {}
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
        subprocess.CalledProcessError,
        tomllib.TOMLDecodeError,
    ) as exc:
        print(f"Migration drop check failed: {exc}", file=sys.stderr)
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
