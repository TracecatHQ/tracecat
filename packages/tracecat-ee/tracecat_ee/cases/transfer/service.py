"""Lifecycle of case export and import jobs, and their Temporal dispatch."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import cast

from pydantic import JsonValue, TypeAdapter
from sqlalchemy import select
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from tracecat import config
from tracecat.audit.logger import emit_audit_event
from tracecat.auth.types import Role
from tracecat.db.models import CaseTransferJob
from tracecat.dsl.client import get_temporal_client
from tracecat.exceptions import TracecatNotFoundError
from tracecat.pagination import Page, PageParams, paginate
from tracecat.service import BaseWorkspaceService, requires_entitlement
from tracecat.storage import blob
from tracecat.temporal.fairness import org_priority
from tracecat.tiers.enums import Entitlement
from tracecat_ee.cases.transfer.schemas import (
    CaseExportDownload,
    CaseExportJobCreate,
    CaseExportJobRead,
    CaseExportProgress,
    CaseExportResult,
    CaseImportJobCreate,
    CaseImportJobRead,
    CaseImportProgress,
    CaseImportReport,
    CaseImportUploadCreate,
    CaseImportUploadRead,
)
from tracecat_ee.cases.transfer.storage import (
    EXPORT_FILE_NAME,
    transfer_bucket,
    upload_key,
)
from tracecat_ee.cases.transfer.types import (
    TransferConflictError,
    TransferKind,
    TransferPhase,
    TransferRef,
    TransferStartError,
    TransferStatus,
    TransferTooLargeError,
)
from tracecat_ee.cases.transfer.workflows import CaseTransferWorkflow

_DOWNLOAD_LINK_SECONDS = 300
# Long enough to send a bundle at the size limit over a slow link.
_UPLOAD_LINK_SECONDS = 3600
_BUNDLE_CONTENT_TYPE = "application/zip"
_ACTIVE: frozenset[str] = frozenset({"queued", "running", "undoing"})
_JSON = TypeAdapter(dict[str, JsonValue])


def json_document(value: object) -> dict[str, JsonValue]:
    """Validate a document before it is stored in a JSON column."""
    return _JSON.validate_python(value)


class CaseTransferService(BaseWorkspaceService):
    """Create, read, and dispatch case export and import jobs of a workspace."""

    service_name = "case_transfer"

    async def _get(
        self, job_id: uuid.UUID, kind: TransferKind | None, *, lock: bool = False
    ) -> CaseTransferJob:
        statement = select(CaseTransferJob).where(
            CaseTransferJob.workspace_id == self.workspace_id,
            CaseTransferJob.id == job_id,
        )
        if kind is not None:
            statement = statement.where(CaseTransferJob.kind == kind)
        if lock:
            statement = statement.with_for_update()
        job = await self.session.scalar(statement)
        if job is None:
            raise TracecatNotFoundError("Job not found")
        return job

    async def get_job(self, job_id: uuid.UUID) -> CaseTransferJob:
        """Load an export or import job of this workspace.

        Raises:
            TracecatNotFoundError: If the workspace has no such job.
        """
        return await self._get(job_id, None)

    async def _list(
        self, kind: TransferKind, page: PageParams
    ) -> Page[CaseTransferJob]:
        return await paginate(
            self.session,
            select(CaseTransferJob).where(
                CaseTransferJob.workspace_id == self.workspace_id,
                CaseTransferJob.kind == kind,
            ),
            page=page,
            order_by=(CaseTransferJob.created_at.desc(), CaseTransferJob.id.desc()),
        )

    async def _create(
        self, kind: TransferKind, params: dict[str, JsonValue]
    ) -> CaseTransferJob:
        if self.role.actor_id is None:
            raise TransferConflictError("Case transfer requires an attributed actor")
        job = CaseTransferJob(
            id=uuid.uuid4(),
            workspace_id=self.workspace_id,
            kind=kind,
            status="queued",
            actor_id=self.role.actor_id,
            actor=json_document(self.role.model_dump(mode="json")),
            params=params,
        )
        self.session.add(job)
        await self.session.commit()
        return job

    async def start_workflow(
        self,
        job: CaseTransferJob,
        phase: TransferPhase = "run",
        *,
        role: Role | None = None,
    ) -> None:
        """Start the job's workflow. Starting the same ID twice is harmless.

        Args:
            role: Who the workflow acts as; the job's creator when not given.
        """
        role = role or Role.model_validate(job.actor)
        try:
            client = await get_temporal_client()
            await client.start_workflow(
                CaseTransferWorkflow.run,
                TransferRef(job.id, role, phase),
                id=f"case-transfer/{self.workspace_id}/{job.id}/{phase}",
                task_queue=config.TRACECAT__BACKGROUND_QUEUE,
                priority=org_priority(role.organization_id),
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                rpc_timeout=timedelta(seconds=5),
            )
            return
        except WorkflowAlreadyStartedError:
            return
        except Exception as exc:
            self.logger.warning(
                "Failed to start case transfer workflow",
                job_id=job.id,
                error_type=type(exc).__name__,
            )
        job.status = "failed"
        job.error = "The job could not be started. Create a new one."
        job.finished_at = datetime.now(UTC)
        await self.session.commit()
        raise TransferStartError("The job could not be started. Try again.")

    # Export

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def create_export(self, params: CaseExportJobCreate) -> CaseExportJobRead:
        """Queue an export and start it in the background."""
        job = await self._create(
            "export", json_document(params.model_dump(mode="json"))
        )
        await self.start_workflow(job)
        await emit_audit_event(
            resource_type="case_export_job",
            action="create",
            resource_id=job.id,
            role=self.role,
            session=self.session,
        )
        return self.read_export(job)

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def get_export(self, job_id: uuid.UUID) -> CaseExportJobRead:
        """Read one export job."""
        return self.read_export(await self._get(job_id, "export"))

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def list_exports(self, page: PageParams) -> Page[CaseExportJobRead]:
        """List the workspace's export jobs, newest first."""
        jobs = await self._list("export", page)
        return Page(
            items=[self.read_export(job) for job in jobs.items],
            next_cursor=jobs.next_cursor,
            prev_cursor=jobs.prev_cursor,
        )

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def download_export(self, job_id: uuid.UUID) -> CaseExportDownload:
        """Return a short-lived link to a finished bundle, and audit the access.

        Raises:
            TransferConflictError: If the bundle is not ready or has expired.
        """
        job = await self._get(job_id, "export")
        if not self._can_download(job) or job.artifact_key is None:
            raise TransferConflictError("The bundle is not available")
        url = await blob.generate_presigned_download_url(
            job.artifact_key,
            transfer_bucket(),
            expiry=_DOWNLOAD_LINK_SECONDS,
            override_content_type="application/zip",
            download_filename=EXPORT_FILE_NAME,
            redact_log_identifiers=True,
        )
        await emit_audit_event(
            resource_type="case_export_job",
            action="read",
            resource_id=job.id,
            role=self.role,
            session=self.session,
        )
        return CaseExportDownload(
            url=url, file_name=EXPORT_FILE_NAME, expires_in=_DOWNLOAD_LINK_SECONDS
        )

    @staticmethod
    def _status(job: CaseTransferJob) -> TransferStatus:
        # The column only ever holds a TransferStatus; the model types it as str.
        status = cast(TransferStatus, job.status)
        if (
            job.kind == "export"
            and status == "completed"
            and job.expires_at is not None
            and job.expires_at <= datetime.now(UTC)
        ):
            return "expired"
        return status

    def _can_download(self, job: CaseTransferJob) -> bool:
        return self._status(job) == "completed" and job.artifact_key is not None

    def read_export(self, job: CaseTransferJob) -> CaseExportJobRead:
        """Build the API view of an export job."""
        return CaseExportJobRead(
            id=job.id,
            status=self._status(job),
            params=CaseExportJobCreate.model_validate(job.params),
            progress=CaseExportProgress.model_validate(job.progress or {}),
            result=CaseExportResult.model_validate(job.result) if job.result else None,
            error=job.error,
            created_by=job.actor_id,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            expires_at=job.expires_at,
            can_download=self._can_download(job),
        )

    # Import

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def create_upload(
        self, params: CaseImportUploadCreate
    ) -> CaseImportUploadRead:
        """Reserve an upload and return the link to send the bundle to.

        The bundle never passes through the API. The link is signed for the
        declared size, so storage refuses a bundle of any other size.

        Raises:
            TransferTooLargeError: If the bundle is larger than the import limit.
        """
        if params.size > config.TRACECAT__CASE_TRANSFER_MAX_BUNDLE_BYTES:
            raise TransferTooLargeError("The bundle is larger than the import limit")
        upload_id = uuid.uuid4()
        url = await blob.generate_presigned_upload_url(
            upload_key(self.workspace_id, upload_id),
            transfer_bucket(),
            expiry=_UPLOAD_LINK_SECONDS,
            content_type=_BUNDLE_CONTENT_TYPE,
            content_length=params.size,
            redact_log_identifiers=True,
        )
        return CaseImportUploadRead(
            upload_id=upload_id,
            upload_url=url,
            headers={"Content-Type": _BUNDLE_CONTENT_TYPE},
            expires_in=_UPLOAD_LINK_SECONDS,
            max_bytes=config.TRACECAT__CASE_TRANSFER_MAX_BUNDLE_BYTES,
        )

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def create_import(self, params: CaseImportJobCreate) -> CaseImportJobRead:
        """Queue a dry run or an import of an uploaded bundle.

        Raises:
            TracecatNotFoundError: If the upload does not exist in this workspace.
            TransferConflictError: If another import is still running here.
        """
        key = upload_key(self.workspace_id, params.upload_id)
        if not await blob.file_exists(
            key, transfer_bucket(), redact_log_identifiers=True
        ):
            raise TracecatNotFoundError("Upload not found")
        if not params.dry_run:
            active = await self.session.scalar(
                select(CaseTransferJob.id)
                .where(
                    CaseTransferJob.workspace_id == self.workspace_id,
                    CaseTransferJob.kind == "import",
                    CaseTransferJob.status.in_(_ACTIVE),
                    CaseTransferJob.params["dry_run"].as_boolean().is_(False),
                )
                .limit(1)
            )
            if active is not None:
                raise TransferConflictError(
                    "Another import is running in this workspace"
                )
        job = await self._create(
            "import", json_document(params.model_dump(mode="json"))
        )
        job.artifact_key = key
        await self.session.commit()
        await self.start_workflow(job)
        if not params.dry_run:
            await emit_audit_event(
                resource_type="case_import_job",
                action="create",
                resource_id=job.id,
                role=self.role,
                session=self.session,
            )
        return self.read_import(job)

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def get_import(self, job_id: uuid.UUID) -> CaseImportJobRead:
        """Read one import job."""
        return self.read_import(await self._get(job_id, "import"))

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def list_imports(self, page: PageParams) -> Page[CaseImportJobRead]:
        """List the workspace's import jobs, newest first."""
        jobs = await self._list("import", page)
        return Page(
            items=[self.read_import(job) for job in jobs.items],
            next_cursor=jobs.next_cursor,
            prev_cursor=jobs.prev_cursor,
        )

    @requires_entitlement(Entitlement.CASE_IMPORT_EXPORT)
    async def undo_import(self, job_id: uuid.UUID) -> CaseImportJobRead:
        """Start deleting every case an import created.

        Raises:
            TransferConflictError: If the job did not import anything to undo.
        """
        job = await self._get(job_id, "import", lock=True)
        if job.status == "undoing":
            await self.session.commit()
            return self.read_import(job)
        if not self._can_undo(job):
            raise TransferConflictError("This import cannot be undone")
        job.status = "undoing"
        await self.session.commit()
        # Undo runs as whoever asked for it, not as the importer.
        await self.start_workflow(job, "undo", role=self.role)
        await emit_audit_event(
            resource_type="case_import_job",
            action="delete",
            resource_id=job.id,
            role=self.role,
            session=self.session,
        )
        return self.read_import(job)

    @staticmethod
    def _can_undo(job: CaseTransferJob) -> bool:
        params = CaseImportJobCreate.model_validate(job.params)
        return not params.dry_run and job.status in {"completed", "failed"}

    def read_import(self, job: CaseTransferJob) -> CaseImportJobRead:
        """Build the API view of an import job."""
        params = CaseImportJobCreate.model_validate(job.params)
        return CaseImportJobRead(
            id=job.id,
            status=self._status(job),
            dry_run=params.dry_run,
            on_case_number_conflict=params.on_case_number_conflict,
            file_name=params.file_name,
            progress=CaseImportProgress.model_validate(job.progress or {}),
            report=CaseImportReport.model_validate(job.result) if job.result else None,
            error=job.error,
            created_by=job.actor_id,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            can_undo=self._can_undo(job),
        )
