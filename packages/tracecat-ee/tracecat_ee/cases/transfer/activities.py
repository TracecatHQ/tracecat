"""Temporal activities that run case export, import, and import undo.

A job's bundle is built or read on the worker's local disk. Each activity is
safe to retry from the start: an export rebuilds its bundle, an import runs in
one transaction and skips cases that already exist, and undo deletes in batches.
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path

import sqlalchemy as sa
from botocore.exceptions import ClientError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from tracecat import __version__, config
from tracecat.authz.controls import has_scope
from tracecat.contexts import ctx_role
from tracecat.db.models import CaseTransferJob
from tracecat.exceptions import (
    EntitlementRequired,
    TracecatAuthorizationError,
    TracecatNotFoundError,
)
from tracecat.storage import blob
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.operations.auth import refresh_sync_role
from tracecat_ee.cases.transfer.bundle import (
    BundleManifest,
    BundleReader,
    BundleSelection,
    BundleWriter,
)
from tracecat_ee.cases.transfer.exporter import CaseExporter, ExportState
from tracecat_ee.cases.transfer.importer import CaseImporter, undo_import
from tracecat_ee.cases.transfer.schemas import (
    CaseExportJobCreate,
    CaseExportProgress,
    CaseExportResult,
    CaseImportJobCreate,
    CaseImportProgress,
)
from tracecat_ee.cases.transfer.service import CaseTransferService, json_document
from tracecat_ee.cases.transfer.storage import export_key, transfer_bucket
from tracecat_ee.cases.transfer.tables import SESSION_TABLES, TABLES
from tracecat_ee.cases.transfer.types import (
    BUNDLE_SCHEMA_VERSION,
    BundleError,
    TransferRef,
)

_VALIDATION_ERROR = "CaseTransferValidationError"
_GENERIC_FAILURE = "The job failed. Try again; if it keeps failing, contact support."
_PROGRESS_INTERVAL = timedelta(seconds=2)
# How long a checked bundle waits for the import that follows the check.
_CHECKED_UPLOAD_SECONDS = 24 * 60 * 60


def safe_activity[**P, T](
    function: Callable[P, Awaitable[T]],
) -> Callable[P, Awaitable[T]]:
    """Keep case contents out of Temporal failures; only user messages pass."""

    @wraps(function)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        error_type = "CaseTransferError"
        message = "Case transfer activity failed"
        non_retryable = False
        try:
            return await function(*args, **kwargs)
        except BundleError as exc:
            # Written for the user: says what is wrong with the bundle.
            error_type, message, non_retryable = _VALIDATION_ERROR, str(exc), True
        except (TracecatAuthorizationError, EntitlementRequired):
            error_type = _VALIDATION_ERROR
            message = "You no longer have access to export or import cases here."
            non_retryable = True
        except TracecatNotFoundError:
            non_retryable = True
        except Exception as exc:
            activity.logger.warning(
                "Case transfer activity failed", extra={"error": type(exc).__name__}
            )
        # Raise after leaving the handler so the original is not kept as context.
        raise ApplicationError(message, type=error_type, non_retryable=non_retryable)

    return wrapped


@asynccontextmanager
async def _heartbeats() -> AsyncIterator[None]:
    async def beat() -> None:
        while True:
            activity.heartbeat()
            await asyncio.sleep(10)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@asynccontextmanager
async def _job_service(
    ref: TransferRef, scope: str | None = None
) -> AsyncIterator[CaseTransferService]:
    """Open a session as the job's actor, with permissions as they are now."""
    async with CaseTransferService.with_session(ref.role) as service:
        role = ref.role
        if scope is not None:
            role = await refresh_sync_role(service.session, ref.role)
            if role.organization_id is None or not await is_org_entitled(
                service.session, role.organization_id, Entitlement.CASE_IMPORT_EXPORT
            ):
                raise EntitlementRequired(Entitlement.CASE_IMPORT_EXPORT.value)
            if not has_scope(role.scopes or frozenset(), scope):
                raise TracecatAuthorizationError("Missing required scope")
        token = ctx_role.set(role)
        try:
            service.role = role
            yield service
        finally:
            ctx_role.reset(token)


async def _update(ref: TransferRef, **values: object) -> None:
    """Write job columns in a short transaction of their own."""
    async with _job_service(ref) as service:
        await service.session.execute(
            sa.update(CaseTransferJob)
            .where(
                CaseTransferJob.workspace_id == service.workspace_id,
                CaseTransferJob.id == ref.job_id,
            )
            .values(**values)
        )
        await service.session.commit()


async def _drop_upload(ref: TransferRef) -> None:
    """Delete an import's uploaded bundle; it holds a full copy of the cases."""
    async with _job_service(ref) as service:
        try:
            job = await _load(service, ref)
        except TracecatNotFoundError:
            return
        if job.kind != "import" or job.artifact_key is None:
            return
        await blob.delete_file(job.artifact_key, transfer_bucket())
        job.artifact_key = None
        await service.session.commit()


async def _load(service: CaseTransferService, ref: TransferRef) -> CaseTransferJob:
    return await service.get_job(ref.job_id)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


async def _run_export(ref: TransferRef, job_id: uuid.UUID) -> int:
    limit = config.TRACECAT__CASE_TRANSFER_MAX_BUNDLE_BYTES
    max_cases = config.TRACECAT__CASE_TRANSFER_MAX_CASES
    with tempfile.TemporaryDirectory(prefix="case-export-") as directory:
        work = Path(directory)
        async with _job_service(ref, "case:export") as service:
            job = await service.get_job(job_id)
            params = CaseExportJobCreate.model_validate(job.params)
            # Cases created after this instant are left for a later export.
            cutoff = job.created_at
            exporter = CaseExporter(service.session, service.role)
            total = await exporter.count_cases(params, cutoff)
            if total > max_cases:
                raise BundleError(
                    f"The export selects {total} cases; the limit is {max_cases}."
                    " Narrow the creation date range and export in several jobs."
                )
            tables = [
                table
                for table in TABLES
                if params.include_sessions or table not in SESSION_TABLES
            ]
            writer = BundleWriter(work / "tables", format=params.format, tables=tables)
            state = ExportState(max_attachment_bytes=limit)
            await _update(
                ref,
                progress=json_document(
                    CaseExportProgress(total_cases=total).model_dump(mode="json")
                ),
            )
            while await exporter.export_batch(writer, params, cutoff, state):
                if writer.size > limit:
                    raise BundleError(
                        "The bundle is larger than the export limit. Narrow the"
                        " creation date range or leave out attachment contents."
                    )
                await _update(
                    ref,
                    progress=json_document(
                        CaseExportProgress(
                            total_cases=total, exported_cases=state.cases
                        ).model_dump(mode="json")
                    ),
                )
            await exporter.write_definitions(writer, state)
            role = service.role
            if role.organization_id is None:
                raise TracecatAuthorizationError("Organization access is required")
            manifest = BundleManifest(
                schema_version=BUNDLE_SCHEMA_VERSION,
                format=params.format,
                tracecat_version=__version__,
                source_organization_id=role.organization_id,
                source_workspace_id=service.workspace_id,
                export_job_id=job_id,
                exported_by=role.user_id,
                exported_at=datetime.now(UTC),
                selection=BundleSelection(
                    created_after=params.created_after,
                    created_before=params.created_before,
                    cutoff=cutoff,
                ),
                include_sessions=params.include_sessions,
                include_attachment_bytes=params.include_attachment_bytes,
                files={},
            )
            workspace_id = service.workspace_id
        output = work / "bundle.zip"
        manifest = await asyncio.to_thread(writer.finish, output, manifest)
        key = export_key(workspace_id, job_id)
        await blob.upload_file_from_path(
            output, key, transfer_bucket(), "application/zip"
        )
        result = CaseExportResult(
            cases=state.cases,
            rows={
                name.rsplit(".", 1)[0]: file.rows
                for name, file in manifest.files.items()
            },
            attachment_files=manifest.attachment_files,
            attachment_bytes=manifest.attachment_bytes,
            missing_attachments=state.missing_attachments,
            size=output.stat().st_size,
            sha256=await asyncio.to_thread(_sha256, output),
        )
    finished = datetime.now(UTC)
    retention = timedelta(days=params.retention_days)
    await _update(
        ref,
        status="completed",
        artifact_key=key,
        result=json_document(result.model_dump(mode="json")),
        finished_at=finished,
        expires_at=finished + retention,
    )
    return int(retention.total_seconds())


async def _run_import(ref: TransferRef, job_id: uuid.UUID) -> int:
    with tempfile.TemporaryDirectory(prefix="case-import-") as directory:
        work = Path(directory)
        async with _job_service(ref, "case:import") as service:
            job = await service.get_job(job_id)
            params = CaseImportJobCreate.model_validate(job.params)
            if job.artifact_key is None:
                raise TracecatNotFoundError("Upload not found")
            artifact_key = job.artifact_key
        limit = config.TRACECAT__CASE_TRANSFER_MAX_BUNDLE_BYTES
        archive = work / "bundle.zip"
        try:
            await blob.download_file_to_path(
                key=artifact_key,
                bucket=transfer_bucket(),
                output_path=archive,
                max_bytes=limit,
                redact_log_identifiers=True,
            )
        except ClientError:
            raise BundleError("The uploaded bundle is no longer available") from None
        tables_dir = work / "tables"
        tables_dir.mkdir()
        reader = BundleReader(archive, tables_dir, max_bytes=limit)
        # Unpacking and hashing are CPU and disk work; keep the loop free.
        await asyncio.to_thread(reader.__enter__)
        try:
            total = reader.row_count("cases")
            last_write = datetime.now(UTC)

            async def progress(stage: str, cases: int) -> None:
                nonlocal last_write
                activity.heartbeat()
                now = datetime.now(UTC)
                if now - last_write < _PROGRESS_INTERVAL:
                    return
                last_write = now
                done = cases if stage == "cases" else total
                await _update(
                    ref,
                    progress=json_document(
                        CaseImportProgress(
                            stage=stage, total_cases=total, imported_cases=done
                        ).model_dump(mode="json")
                    ),
                )

            async with _job_service(ref, "case:import") as service:
                importer = CaseImporter(
                    service.session,
                    service.role,
                    reader=reader,
                    job_id=job_id,
                    params=params,
                    progress=progress,
                )
                # One transaction: a failed import leaves no partial cases.
                report = await importer.run()
                if params.dry_run:
                    await service.session.rollback()
                else:
                    await service.session.commit()
        finally:
            reader.__exit__(None, None, None)
    await _update(
        ref,
        status="completed",
        result=json_document(report.model_dump(mode="json")),
        progress=json_document(
            CaseImportProgress(
                stage="done", total_cases=total, imported_cases=report.cases_imported
            ).model_dump(mode="json")
        ),
        finished_at=datetime.now(UTC),
    )
    if params.dry_run:
        # The import that follows a check reads the same upload.
        return _CHECKED_UPLOAD_SECONDS
    await _drop_upload(ref)
    return 0


async def _run_undo(ref: TransferRef, job_id: uuid.UUID) -> int:
    while True:
        async with _job_service(ref, "case:import") as service:
            if not has_scope(service.role.scopes or frozenset(), "case:delete"):
                raise TracecatAuthorizationError("Missing required scope")
            deleted = await undo_import(service.session, service.workspace_id, job_id)
            await service.session.commit()
        activity.heartbeat()
        if deleted == 0:
            break
    await _update(ref, status="undone", finished_at=datetime.now(UTC))
    return 0


@activity.defn
@safe_activity
async def case_transfer_run(ref: TransferRef) -> int:
    """Run the job.

    Returns:
        Seconds to keep an export's bundle before it expires; zero otherwise.
    """
    async with _heartbeats():
        async with _job_service(ref) as service:
            job = await _load(service, ref)
            kind, status = job.kind, job.status
            started_at = job.started_at
        if ref.phase == "undo":
            if status == "undone":
                return 0
            return await _run_undo(ref, ref.job_id)
        if status == "completed":
            return 0
        await _update(ref, status="running", started_at=started_at or datetime.now(UTC))
        if kind == "export":
            return await _run_export(ref, ref.job_id)
        return await _run_import(ref, ref.job_id)


@activity.defn
async def case_transfer_fail(ref: TransferRef, message: str | None) -> None:
    """Record a failure that outlived the retries."""
    await _update(
        ref,
        status="failed",
        error=message or _GENERIC_FAILURE,
        finished_at=datetime.now(UTC),
    )
    await _drop_upload(ref)


@activity.defn
async def case_transfer_expire(ref: TransferRef) -> None:
    """Delete a job's bundle once its retention has passed."""
    await _drop_upload(ref)
    async with _job_service(ref) as service:
        job = await _load(service, ref)
        if job.artifact_key is None or job.kind != "export":
            return
        await blob.delete_file(job.artifact_key, transfer_bucket())
        job.artifact_key = None
        job.status = "expired"
        await service.session.commit()


CASE_TRANSFER_ACTIVITIES = (
    case_transfer_run,
    case_transfer_fail,
    case_transfer_expire,
)
