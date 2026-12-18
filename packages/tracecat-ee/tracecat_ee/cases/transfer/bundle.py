"""Read and write case bundles.

A bundle is a zip archive: `manifest.json`, one file per table, and attachment
bytes under `files/<sha256>`. The manifest carries a SHA-256 per table file, so
a changed file is detected before any row is imported.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import re
import shutil
import uuid
import zipfile
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

import orjson
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tracecat_ee.cases.transfer.tables import TABLES, TABLES_BY_NAME
from tracecat_ee.cases.transfer.types import (
    BUNDLE_SCHEMA_VERSION,
    BundleError,
    BundleFormat,
    Column,
    ColumnKind,
    Row,
    TableSpec,
)

MANIFEST_NAME = "manifest.json"
FILES_PREFIX = "files/"
_SHA256_NAME = re.compile(r"[0-9a-f]{64}")
_COPY_CHUNK = 1024 * 1024
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_ATTACHMENT_ENTRIES = 200_000
# Highest expansion accepted for one archive member or Parquet file. Text
# compresses about 3-10x; anything far above that is treated as a bomb.
_MAX_COMPRESSION_RATIO = 200
_RATIO_CHECK_FLOOR = 1024 * 1024

_ARROW_TYPES: dict[ColumnKind, pa.DataType] = {
    "uuid": pa.string(),
    "str": pa.string(),
    "int": pa.int64(),
    "bool": pa.bool_(),
    "ts": pa.timestamp("us", tz="UTC"),
    "json": pa.string(),
    "bytes": pa.binary(),
}


class BundleFile(BaseModel):
    """One table file as recorded in the manifest."""

    model_config = ConfigDict(extra="forbid")

    rows: int = Field(..., ge=0)
    sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    size: int = Field(..., ge=0)


class BundleSelection(BaseModel):
    """The cases a bundle was asked to hold."""

    model_config = ConfigDict(extra="forbid")

    created_after: datetime | None = Field(default=None)
    created_before: datetime | None = Field(default=None)
    cutoff: datetime = Field(
        ..., description="Cases created after this instant are not in the bundle."
    )


class BundleManifest(BaseModel):
    """Describes a bundle: where it came from, what it holds, and file hashes."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(...)
    format: BundleFormat = Field(...)
    tracecat_version: str = Field(..., max_length=64)
    source_organization_id: uuid.UUID = Field(...)
    source_workspace_id: uuid.UUID = Field(...)
    export_job_id: uuid.UUID = Field(...)
    exported_by: uuid.UUID | None = Field(default=None)
    exported_at: datetime = Field(...)
    selection: BundleSelection = Field(...)
    include_sessions: bool = Field(...)
    include_attachment_bytes: bool = Field(...)
    files: dict[str, BundleFile] = Field(...)
    attachment_files: int = Field(default=0, ge=0)
    attachment_bytes: int = Field(default=0, ge=0)


def arrow_schema(table: TableSpec) -> pa.Schema:
    """Parquet schema of a bundle table."""
    return pa.schema(
        [pa.field(column.name, _ARROW_TYPES[column.kind]) for column in table.columns]
    )


def _json_default(value: object) -> object:
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, timedelta):
        return value.total_seconds()
    return str(value)


def encode_value(column: Column, value: object) -> object:
    """Turn a database value into the bundle's representation of its column."""
    if value is None:
        return None
    match column.kind:
        case "uuid":
            return str(value)
        case "json":
            return orjson.dumps(value, default=_json_default).decode()
        case "ts":
            if not isinstance(value, datetime):
                raise TypeError(f"{column.name} is not a timestamp")
            return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        case "str":
            return str(value)
        case "int" | "bool" | "bytes":
            return value


def decode_value(column: Column, value: object) -> object:
    """Turn a bundle value back into the type its database column takes."""
    if value is None:
        return None
    match column.kind:
        case "uuid":
            return uuid.UUID(str(value))
        case "json":
            return orjson.loads(str(value))
        case "ts":
            if not isinstance(value, datetime):
                raise BundleError(f"{column.name} is not a timestamp")
            return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        case "str" | "int" | "bool" | "bytes":
            return value


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_text(column: Column, value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(timespec="microseconds")
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if column.kind == "str" and text.startswith(_FORMULA_PREFIXES):
        # Spreadsheets run a cell that starts like a formula; the apostrophe
        # makes it text. CSV is export-only, so nothing reads it back.
        return f"'{text}"
    return text


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(_COPY_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


class BundleWriter:
    """Writes table rows batch by batch, then packs them into one archive.

    Rows go to files in `work_dir` as they arrive, so memory use is bounded by
    one batch. Nothing is a valid bundle until `finish` returns.
    """

    def __init__(
        self, work_dir: Path, *, format: BundleFormat, tables: Sequence[TableSpec]
    ) -> None:
        self._work_dir = work_dir
        self._format: BundleFormat = format
        self._tables = {table.name: table for table in tables}
        self._rows = dict.fromkeys(self._tables, 0)
        self._parquet: dict[str, pq.ParquetWriter] = {}
        self._csv_files: dict[str, IO[str]] = {}
        self._attachments: dict[str, Path] = {}
        self._attachment_bytes = 0
        (work_dir / "files").mkdir(parents=True, exist_ok=True)

    @property
    def size(self) -> int:
        """Bytes written so far, before packing."""
        return sum(
            path.stat().st_size for path in self._work_dir.rglob("*") if path.is_file()
        )

    def file_name(self, table: str) -> str:
        """Archive member name of a table."""
        return f"{table}.{self._format}"

    def write(self, table: str, rows: Sequence[Row]) -> None:
        """Append rows to a table file. Missing keys are written as null."""
        spec = self._tables[table]
        if not rows:
            return
        encoded = [
            {
                column.name: encode_value(column, row.get(column.name))
                for column in spec.columns
            }
            for row in rows
        ]
        self._rows[table] += len(encoded)
        if self._format == "parquet":
            self._parquet_writer(spec).write_table(
                pa.Table.from_pylist(encoded, schema=arrow_schema(spec))
            )
            return
        writer = csv.writer(self._csv_file(spec))
        writer.writerows(
            [_csv_text(column, row[column.name]) for column in spec.columns]
            for row in encoded
        )

    def _parquet_writer(self, spec: TableSpec) -> pq.ParquetWriter:
        if (writer := self._parquet.get(spec.name)) is None:
            writer = pq.ParquetWriter(
                self._work_dir / self.file_name(spec.name),
                arrow_schema(spec),
                compression="zstd",
            )
            self._parquet[spec.name] = writer
        return writer

    def _csv_file(self, spec: TableSpec) -> IO[str]:
        if (file := self._csv_files.get(spec.name)) is None:
            path = self._work_dir / self.file_name(spec.name)
            file = path.open("w", newline="", encoding="utf-8")
            csv.writer(file).writerow([column.name for column in spec.columns])
            self._csv_files[spec.name] = file
        return file

    def has_attachment(self, sha256: str) -> bool:
        """Whether the bytes of this content hash are already in the bundle."""
        return sha256 in self._attachments

    def attachment_path(self, sha256: str) -> Path:
        """Where to write the bytes of an attachment before `add_attachment`."""
        if _SHA256_NAME.fullmatch(sha256) is None:
            raise BundleError("Attachment hash is not a SHA-256")
        return self._work_dir / "files" / sha256

    def add_attachment(self, sha256: str) -> None:
        """Record attachment bytes already written to `attachment_path`."""
        path = self.attachment_path(sha256)
        self._attachments[sha256] = path
        self._attachment_bytes += path.stat().st_size

    def finish(self, output: Path, manifest: BundleManifest) -> BundleManifest:
        """Close every table, fill in the manifest's files, and write the archive."""
        for spec in self._tables.values():
            # Every table gets a file, so an empty one still states its columns.
            if self._format == "parquet":
                self._parquet_writer(spec).close()
            else:
                self._csv_file(spec).close()
        files: dict[str, BundleFile] = {}
        for name in self._tables:
            path = self._work_dir / self.file_name(name)
            files[self.file_name(name)] = BundleFile(
                rows=self._rows[name],
                sha256=_sha256_of(path),
                size=path.stat().st_size,
            )
        manifest = manifest.model_copy(
            update={
                "files": files,
                "attachment_files": len(self._attachments),
                "attachment_bytes": self._attachment_bytes,
            }
        )
        # Parquet and attachments are already compressed; CSV is not.
        compression = (
            zipfile.ZIP_STORED if self._format == "parquet" else zipfile.ZIP_DEFLATED
        )
        with zipfile.ZipFile(output, "w", allowZip64=True) as archive:
            archive.writestr(
                MANIFEST_NAME,
                manifest.model_dump_json(indent=2),
                compress_type=zipfile.ZIP_DEFLATED,
            )
            for name in files:
                archive.write(self._work_dir / name, name, compress_type=compression)
            for sha256, path in sorted(self._attachments.items()):
                archive.write(
                    path, f"{FILES_PREFIX}{sha256}", compress_type=zipfile.ZIP_STORED
                )
        return manifest


class BundleReader:
    """Validates a bundle archive and reads its tables batch by batch.

    Opening the reader checks the archive's shape, sizes, and hashes; rows are
    only decoded afterwards. Use as a context manager.
    """

    def __init__(self, path: Path, work_dir: Path, *, max_bytes: int) -> None:
        self._path = path
        self._work_dir = work_dir
        self._max_bytes = max_bytes
        self._archive: zipfile.ZipFile | None = None
        self._attachments: set[str] = set()
        self.manifest: BundleManifest

    def __enter__(self) -> BundleReader:
        try:
            self._archive = zipfile.ZipFile(self._path)
        except zipfile.BadZipFile:
            raise BundleError("The file is not a zip archive") from None
        try:
            self._validate()
        except BaseException:
            self._archive.close()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        if self._archive is not None:
            self._archive.close()

    @property
    def _zip(self) -> zipfile.ZipFile:
        if self._archive is None:
            raise RuntimeError("BundleReader is not open")
        return self._archive

    def _validate(self) -> None:
        infos = self._zip.infolist()
        names = [info.filename for info in infos]
        if len(set(names)) != len(names):
            raise BundleError("The bundle has duplicate entries")
        if MANIFEST_NAME not in names:
            raise BundleError("The bundle has no manifest.json")
        by_name = {info.filename: info for info in infos}
        if by_name[MANIFEST_NAME].file_size > _MAX_MANIFEST_BYTES:
            raise BundleError("The bundle manifest is too large")
        try:
            self.manifest = BundleManifest.model_validate_json(
                self._zip.read(MANIFEST_NAME)
            )
        except ValidationError:
            raise BundleError("The bundle manifest is not valid") from None
        if self.manifest.schema_version != BUNDLE_SCHEMA_VERSION:
            raise BundleError(
                f"Bundle schema version {self.manifest.schema_version} is not supported"
            )
        if self.manifest.format != "parquet":
            raise BundleError("Only Parquet bundles can be imported")
        expected = {f"{table.name}.parquet" for table in TABLES}
        if not set(self.manifest.files) <= expected:
            raise BundleError("The bundle manifest lists an unknown file")
        total = 0
        for info in infos:
            name = info.filename
            total += info.file_size
            if (
                info.file_size > _RATIO_CHECK_FLOOR
                and info.file_size > info.compress_size * _MAX_COMPRESSION_RATIO
            ):
                raise BundleError(f"{name} expands too much to be read safely")
            if name == MANIFEST_NAME:
                continue
            if name in self.manifest.files:
                if info.file_size != self.manifest.files[name].size:
                    raise BundleError(f"{name} does not match the manifest")
                continue
            sha256 = name.removeprefix(FILES_PREFIX)
            if name.startswith(FILES_PREFIX) and _SHA256_NAME.fullmatch(sha256):
                self._attachments.add(sha256)
                continue
            raise BundleError("The bundle has an unexpected entry")
        if total > self._max_bytes:
            raise BundleError("The bundle is larger than the import limit")
        if len(self._attachments) > _MAX_ATTACHMENT_ENTRIES:
            raise BundleError("The bundle has too many attachment files")
        if missing := sorted(set(self.manifest.files) - set(names)):
            raise BundleError(f"The bundle is missing {missing[0]}")
        for name, file in self.manifest.files.items():
            self._extract_table(name, file)

    def _extract_table(self, name: str, file: BundleFile) -> None:
        """Copy one table out of the archive, checking its hash and schema."""
        target = self._work_dir / name
        digest = hashlib.sha256()
        with self._zip.open(name) as source, target.open("wb") as sink:
            while chunk := source.read(_COPY_CHUNK):
                digest.update(chunk)
                sink.write(chunk)
        if digest.hexdigest() != file.sha256:
            raise BundleError(f"{name} does not match its checksum in the manifest")
        spec = TABLES_BY_NAME[name.removesuffix(".parquet")]
        try:
            parquet = pq.ParquetFile(target)
        except (pa.ArrowInvalid, pa.ArrowIOError):
            raise BundleError(f"{name} is not a Parquet file") from None
        with parquet:
            if not parquet.schema_arrow.equals(arrow_schema(spec)):
                raise BundleError(f"{name} does not have the expected columns")
            metadata = parquet.metadata
            if metadata.num_rows != file.rows:
                raise BundleError(f"{name} does not match the manifest")
            unpacked = sum(
                metadata.row_group(index).total_byte_size
                for index in range(metadata.num_row_groups)
            )
        if unpacked > max(file.size, _RATIO_CHECK_FLOOR) * _MAX_COMPRESSION_RATIO:
            raise BundleError(f"{name} expands too much to be read safely")

    def has_table(self, table: str) -> bool:
        """Whether the bundle holds this table."""
        return f"{table}.parquet" in self.manifest.files

    def row_count(self, table: str) -> int:
        """Rows of a table, or zero when the bundle does not hold it."""
        file = self.manifest.files.get(f"{table}.parquet")
        return file.rows if file else 0

    def read(self, table: str, *, batch_size: int = 500) -> Iterator[list[Row]]:
        """Yield decoded rows of a table in batches, in file order."""
        if not self.has_table(table):
            return
        spec = TABLES_BY_NAME[table]
        with pq.ParquetFile(self._work_dir / f"{table}.parquet") as parquet:
            for batch in parquet.iter_batches(batch_size=batch_size):
                try:
                    yield [
                        {
                            column.name: decode_value(column, row[column.name])
                            for column in spec.columns
                        }
                        for row in batch.to_pylist()
                    ]
                except (ValueError, orjson.JSONDecodeError):
                    raise BundleError(
                        f"{table} holds a value that cannot be read"
                    ) from None

    def has_attachment(self, sha256: str) -> bool:
        """Whether the bundle carries the bytes of this content hash."""
        return sha256 in self._attachments

    def extract_attachment(self, sha256: str, target: Path) -> int:
        """Write attachment bytes to `target`, verifying them against their hash.

        Returns:
            The size in bytes.

        Raises:
            BundleError: If the bytes do not hash to the name they are stored under.
        """
        digest = hashlib.sha256()
        size = 0
        with (
            self._zip.open(f"{FILES_PREFIX}{sha256}") as source,
            target.open("wb") as sink,
        ):
            while chunk := source.read(_COPY_CHUNK):
                digest.update(chunk)
                size += len(chunk)
                sink.write(chunk)
        if digest.hexdigest() != sha256:
            target.unlink(missing_ok=True)
            raise BundleError("An attachment does not match its content hash")
        return size


def remove_tree(path: Path) -> None:
    """Delete a working directory, ignoring files already gone."""
    shutil.rmtree(path, ignore_errors=True)
