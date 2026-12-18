"""Case bundle archive: what the writer produces and what the reader refuses."""

import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tracecat_ee.cases.transfer import tables as t
from tracecat_ee.cases.transfer.bundle import (
    MANIFEST_NAME,
    BundleManifest,
    BundleReader,
    BundleSelection,
    BundleWriter,
)
from tracecat_ee.cases.transfer.types import (
    BUNDLE_SCHEMA_VERSION,
    BundleError,
    BundleFormat,
)

CREATED = datetime(2024, 3, 9, 14, 7, 31, 123456, tzinfo=UTC)
UPDATED = datetime(2025, 11, 2, 8, 0, 0, 654321, tzinfo=UTC)
MAX_BYTES = 10 * 1024 * 1024


def _manifest(format: str = "parquet") -> BundleManifest:
    return BundleManifest.model_validate(
        {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "format": format,
            "tracecat_version": "test",
            "source_organization_id": uuid.uuid4(),
            "source_workspace_id": uuid.uuid4(),
            "export_job_id": uuid.uuid4(),
            "exported_at": UPDATED,
            "selection": BundleSelection(cutoff=UPDATED),
            "include_sessions": False,
            "include_attachment_bytes": True,
            "files": {},
        }
    )


def _case(case_id: uuid.UUID) -> dict[str, object]:
    return {
        "id": case_id,
        "case_number": 7,
        "summary": 'Phishing, "urgent" =cmd|x',
        "description": "line one\nline two",
        "priority": "high",
        "severity": "low",
        "status": "new",
        "payload": {"source": "mail", "score": 0.5},
        "created_at": CREATED,
        "updated_at": UPDATED,
    }


def _write(tmp_path: Path, format: BundleFormat = "parquet") -> tuple[Path, uuid.UUID]:
    case_id = uuid.uuid4()
    tables = [table for table in t.TABLES if table not in t.SESSION_TABLES]
    writer = BundleWriter(tmp_path / "work", format=format, tables=tables)
    writer.write(t.CASES.name, [_case(case_id)])
    content = b"evidence bytes"
    sha256 = "4a5b" + "0" * 60
    writer.attachment_path(sha256).write_bytes(content)
    writer.add_attachment(sha256)
    output = tmp_path / "bundle.zip"
    writer.finish(output, _manifest(format))
    return output, case_id


def _read(bundle: Path, tmp_path: Path) -> BundleReader:
    work = tmp_path / f"read-{uuid.uuid4().hex}"
    work.mkdir()
    return BundleReader(bundle, work, max_bytes=MAX_BYTES)


def _rewrite(bundle: Path, target: Path, replace: dict[str, bytes]) -> None:
    """Copy an archive, replacing or adding the given members."""
    with zipfile.ZipFile(bundle) as source, zipfile.ZipFile(target, "w") as sink:
        for info in source.infolist():
            if info.filename not in replace:
                sink.writestr(info, source.read(info.filename))
        for name, data in replace.items():
            sink.writestr(name, data)


def test_parquet_bundle_round_trips_values_and_timestamps(tmp_path: Path) -> None:
    bundle, case_id = _write(tmp_path)

    with _read(bundle, tmp_path) as reader:
        [[case]] = list(reader.read(t.CASES.name))

        assert case["id"] == case_id
        assert case["created_at"] == CREATED
        assert case["updated_at"] == UPDATED
        assert case["summary"] == 'Phishing, "urgent" =cmd|x'
        assert case["payload"] == {"source": "mail", "score": 0.5}
        assert case["verdict"] is None
        assert reader.row_count(t.CASE_COMMENTS.name) == 0
        assert not reader.has_table(t.AGENT_SESSIONS.name)


def test_manifest_lists_every_table_with_its_hash(tmp_path: Path) -> None:
    bundle, _ = _write(tmp_path)

    with zipfile.ZipFile(bundle) as archive:
        manifest = BundleManifest.model_validate_json(archive.read(MANIFEST_NAME))
        names = set(archive.namelist())

    assert manifest.files["cases.parquet"].rows == 1
    assert manifest.attachment_files == 1
    assert set(manifest.files) | {MANIFEST_NAME} < names


def test_csv_bundle_is_readable_text_but_not_importable(tmp_path: Path) -> None:
    bundle, case_id = _write(tmp_path, "csv")

    with zipfile.ZipFile(bundle) as archive:
        header, row = archive.read("cases.csv").decode().split("\r\n", 1)

    assert header.startswith("id,case_number,summary,")
    assert str(case_id) in row
    assert "2024-03-09T14:07:31.123456+00:00" in row
    with pytest.raises(BundleError, match="Only Parquet"):
        _read(bundle, tmp_path).__enter__()


def test_csv_text_that_reads_as_a_formula_is_made_plain_text(tmp_path: Path) -> None:
    case_id = uuid.uuid4()
    tables = [table for table in t.TABLES if table not in t.SESSION_TABLES]
    writer = BundleWriter(tmp_path / "work", format="csv", tables=tables)
    writer.write(t.CASES.name, [{**_case(case_id), "summary": "=HYPERLINK(1)"}])
    output = tmp_path / "bundle.zip"
    writer.finish(output, _manifest("csv"))

    with zipfile.ZipFile(output) as archive:
        cases = archive.read("cases.csv").decode()

    assert ",'=HYPERLINK(1)," in cases


def test_reader_refuses_a_table_changed_after_export(tmp_path: Path) -> None:
    bundle, _ = _write(tmp_path)
    other, _ = _write(tmp_path / "other")
    with zipfile.ZipFile(other) as archive:
        foreign_cases = archive.read("cases.parquet")
    tampered = tmp_path / "tampered.zip"
    _rewrite(bundle, tampered, {"cases.parquet": foreign_cases})

    with pytest.raises(BundleError, match="cases.parquet does not match"):
        _read(tampered, tmp_path).__enter__()


@pytest.mark.parametrize("name", ["../escape.parquet", "extra.txt", "files/not-a-hash"])
def test_reader_refuses_unexpected_entries(tmp_path: Path, name: str) -> None:
    bundle, _ = _write(tmp_path)
    tampered = tmp_path / "tampered.zip"
    _rewrite(bundle, tampered, {name: b"x"})

    with pytest.raises(BundleError, match="unexpected entry"):
        _read(tampered, tmp_path).__enter__()


def test_reader_refuses_a_bundle_over_the_size_limit(tmp_path: Path) -> None:
    bundle, _ = _write(tmp_path)
    work = tmp_path / "small"
    work.mkdir()

    with pytest.raises(BundleError, match="larger than the import limit"):
        BundleReader(bundle, work, max_bytes=100).__enter__()


def test_reader_refuses_attachment_bytes_that_do_not_match_their_hash(
    tmp_path: Path,
) -> None:
    bundle, _ = _write(tmp_path)

    with _read(bundle, tmp_path) as reader:
        with pytest.raises(BundleError, match="content hash"):
            reader.extract_attachment("4a5b" + "0" * 60, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_reader_refuses_a_file_that_is_not_an_archive(tmp_path: Path) -> None:
    path = tmp_path / "not.zip"
    path.write_bytes(b"plain text")

    with pytest.raises(BundleError, match="not a zip archive"):
        _read(path, tmp_path).__enter__()


def test_job_list_routes_are_not_shadowed_by_the_case_id_route() -> None:
    from starlette.routing import Match
    from tracecat_ee.cases.transfer.router import router as transfer_router

    from tracecat.api.app import app

    for path in ("export-jobs", "import-jobs"):
        scope = {
            "type": "http",
            "method": "GET",
            "path": f"/workspaces/{uuid.uuid4()}/cases/{path}",
        }
        matched = next(
            route for route in app.routes if route.matches(scope)[0] == Match.FULL
        )
        assert getattr(matched, "original_router", None) is transfer_router
