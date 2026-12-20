"""Domain types for case export and import jobs."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from tracecat.auth.types import Role

type TransferKind = Literal["export", "import"]
type TransferStatus = Literal[
    "queued", "running", "completed", "failed", "undoing", "undone", "expired"
]
type TransferPhase = Literal["run", "undo"]
type BundleFormat = Literal["parquet", "csv"]
type CaseNumberConflict = Literal["fail", "renumber"]
type ColumnKind = Literal["uuid", "str", "int", "bool", "ts", "json", "bytes"]
type ColumnRef = Literal["none", "local", "user"]

# A bundle row: column name to value. Every table has its own columns, fixed
# by `tables.py`, so one generic shape serves the table-driven reader and writer.
type Row = dict[str, Any]

BUNDLE_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class TransferRef:
    """Small Temporal message; case contents never enter workflow history."""

    job_id: uuid.UUID
    role: Role
    phase: TransferPhase = "run"


@dataclass(frozen=True, slots=True)
class Column:
    """One column of a bundle table.

    Attributes:
        name: Column name in the bundle file.
        kind: Value type, which fixes the Parquet type and the CSV text form.
        ref: `local` for an ID of a row in the bundle, which import remaps;
            `user` for a user ID, which import maps to an organization member.
    """

    name: str
    kind: ColumnKind
    ref: ColumnRef = "none"


@dataclass(frozen=True, slots=True)
class TableSpec:
    """One file of the bundle."""

    name: str
    columns: tuple[Column, ...]


class BundleError(Exception):
    """The bundle is malformed, too large, or does not match its manifest."""


class TransferConflictError(Exception):
    """The job is in a state that does not allow the requested change."""


class TransferTooLargeError(Exception):
    """The bundle is larger than this instance imports."""


class TransferStartError(Exception):
    """Temporal could not confirm that the job started."""
