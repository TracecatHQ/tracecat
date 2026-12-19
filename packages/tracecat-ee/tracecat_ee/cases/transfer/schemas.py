"""API contracts for case export and import jobs."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from tracecat.core.schemas import Schema
from tracecat_ee.cases.transfer.types import (
    BundleFormat,
    CaseNumberConflict,
    TransferStatus,
)

DEFAULT_RETENTION_DAYS = 3
MAX_RETENTION_DAYS = 7


class CaseExportJobCreate(Schema):
    """Which cases to export and what to put in the bundle."""

    created_after: datetime | None = Field(
        default=None, description="Only cases created at or after this time."
    )
    created_before: datetime | None = Field(
        default=None, description="Only cases created before this time."
    )
    format: BundleFormat = Field(
        default="parquet",
        description="Parquet bundles can be imported. CSV bundles are export-only.",
    )
    include_sessions: bool = Field(
        default=False,
        description=(
            "Include agent chat sessions of the cases. Tool output in a session"
            " can hold sensitive data."
        ),
    )
    include_attachment_bytes: bool = Field(
        default=True,
        description="Include attachment contents, not only their names and hashes.",
    )
    retention_days: int = Field(
        default=DEFAULT_RETENTION_DAYS,
        ge=1,
        le=MAX_RETENTION_DAYS,
        description="Days the finished bundle stays downloadable.",
    )

    @model_validator(mode="after")
    def check_window(self) -> Self:
        for value in (self.created_after, self.created_before):
            if value is not None and value.tzinfo is None:
                raise ValueError("Times must include a UTC offset")
        if (
            self.created_after is not None
            and self.created_before is not None
            and self.created_after >= self.created_before
        ):
            raise ValueError("created_after must be earlier than created_before")
        return self


class CaseExportProgress(Schema):
    """How far an export has got."""

    total_cases: int = Field(default=0)
    exported_cases: int = Field(default=0)


class CaseExportResult(Schema):
    """What a finished export bundle holds."""

    cases: int = Field(default=0)
    rows: dict[str, int] = Field(default_factory=dict)
    attachment_files: int = Field(default=0)
    attachment_bytes: int = Field(default=0)
    missing_attachments: int = Field(
        default=0, description="Attachments whose contents were not in storage."
    )
    size: int = Field(default=0, description="Bundle size in bytes.")
    sha256: str | None = Field(default=None, description="SHA-256 of the bundle.")


class CaseExportJobRead(Schema):
    """An export job."""

    id: uuid.UUID
    status: TransferStatus
    params: CaseExportJobCreate
    progress: CaseExportProgress
    result: CaseExportResult | None = Field(default=None)
    error: str | None = Field(default=None)
    created_by: uuid.UUID
    created_at: datetime
    started_at: datetime | None = Field(default=None)
    finished_at: datetime | None = Field(default=None)
    expires_at: datetime | None = Field(
        default=None, description="When the bundle is deleted."
    )
    can_download: bool = Field(default=False)


class CaseExportDownload(Schema):
    """A short-lived link to an export bundle."""

    url: str
    file_name: str
    expires_in: int = Field(..., description="Seconds until the link stops working.")


class CaseImportUploadCreate(Schema):
    """Reserve an upload for a bundle of a known size."""

    size: int = Field(
        ...,
        gt=0,
        description="Exact size of the bundle in bytes. Storage refuses any other.",
    )


class CaseImportUploadRead(Schema):
    """Where to send a bundle so it can be imported.

    The bundle goes straight to object storage, not through the API.
    """

    upload_id: uuid.UUID
    upload_url: str = Field(..., description="Short-lived link to send the bundle to.")
    method: Literal["PUT"] = Field(default="PUT")
    headers: dict[str, str] = Field(
        ..., description="Headers the upload request must carry."
    )
    expires_in: int = Field(..., description="Seconds until the link stops working.")
    max_bytes: int = Field(..., description="Largest bundle an import accepts.")


class CaseImportJobCreate(Schema):
    """Start a dry run or an import of an uploaded bundle."""

    upload_id: uuid.UUID = Field(..., description="ID returned by the bundle upload.")
    dry_run: bool = Field(
        default=True,
        description="Validate the bundle and report what would happen; write nothing.",
    )
    on_case_number_conflict: CaseNumberConflict = Field(
        default="fail",
        description=(
            "When a case number is already used in this workspace: `fail` the"
            " job before writing, or `renumber` the imported case."
        ),
    )
    file_name: str | None = Field(default=None, max_length=255)


class CaseImportProgress(Schema):
    """How far an import has got."""

    stage: str = Field(default="queued")
    total_cases: int = Field(default=0)
    imported_cases: int = Field(default=0)


class CaseImportIssue(Schema):
    """One line of the migration log: something that was not carried over as is."""

    code: Literal[
        "user_unmatched",
        "case_number_conflict",
        "case_exists",
        "field_created",
        "dropdown_created",
        "parent_unresolved",
        "mention_dropped",
        "tag_created",
        "dropdown_unmatched",
        "field_unmatched",
        "field_value_rejected",
        "workflow_unlinked",
        "response_action_unlinked",
        "linked_row_unresolved",
        "attachment_bytes_missing",
        "attachment_rejected",
        "agent_preset_unlinked",
    ]
    message: str
    count: int = Field(default=1)
    examples: list[str] = Field(default_factory=list)


class CaseImportReport(Schema):
    """Result of a dry run or an import."""

    dry_run: bool
    source_workspace_id: uuid.UUID
    source_exported_at: datetime
    cases_in_bundle: int = Field(default=0)
    cases_imported: int = Field(default=0)
    cases_skipped: int = Field(
        default=0, description="Cases already imported from the same source."
    )
    cases_renumbered: int = Field(default=0)
    rows: dict[str, int] = Field(
        default_factory=dict, description="Rows per bundle table."
    )
    users_matched: int = Field(default=0)
    users_unmatched: int = Field(default=0)
    sessions_imported: int = Field(default=0)
    blocking: bool = Field(
        default=False, description="True when the import cannot run as configured."
    )
    issues: list[CaseImportIssue] = Field(default_factory=list)


class CaseImportJobRead(Schema):
    """An import job."""

    id: uuid.UUID
    status: TransferStatus
    dry_run: bool
    on_case_number_conflict: CaseNumberConflict
    file_name: str | None = Field(default=None)
    progress: CaseImportProgress
    report: CaseImportReport | None = Field(default=None)
    error: str | None = Field(default=None)
    created_by: uuid.UUID
    created_at: datetime
    started_at: datetime | None = Field(default=None)
    finished_at: datetime | None = Field(default=None)
    can_undo: bool = Field(default=False)


class CaseTransferError(Schema):
    """Error body of the case export and import endpoints."""

    detail: str
