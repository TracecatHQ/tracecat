from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal, TypeVar
from uuid import UUID

from tracecat_registry import types
from tracecat_registry._internal.models import WorkflowExecutionID
from tracecat_registry.sdk.agents import CursorPage
from tracecat_registry.sdk.client import TracecatClient
from tracecat_registry.sdk.types import (
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseVerdict,
    Unset,
)
from tracecat_registry.sdk.workflows import JsonPatchOperation

T = TypeVar("T")

class _AgentsAsync:
    async def list_presets(self) -> list[dict[str, Any]]: ...
    async def create_preset(
        self,
        *,
        name: str,
        model_name: str,
        model_provider: str,
        slug: str | Unset = ...,
        description: str | Unset = ...,
        instructions: str | Unset = ...,
        base_url: str | Unset = ...,
        output_type: str | dict[str, Any] | Unset = ...,
        actions: list[str] | Unset = ...,
    ) -> dict[str, Any]: ...
    async def get_preset(
        self,
        slug: str,
    ) -> dict[str, Any]: ...
    async def update_preset(
        self,
        slug: str,
        *,
        name: str | Unset = ...,
        new_slug: str | Unset = ...,
        description: str | Unset = ...,
        instructions: str | Unset = ...,
        model_name: str | Unset = ...,
        model_provider: str | Unset = ...,
        base_url: str | Unset = ...,
        output_type: str | dict[str, Any] | Unset = ...,
        actions: list[str] | Unset = ...,
    ) -> dict[str, Any]: ...
    async def delete_preset(
        self,
        slug: str,
    ) -> None: ...
    async def list_skills(
        self,
        *,
        limit: int = ...,
        cursor: str | None = ...,
        reverse: bool = ...,
    ) -> CursorPage: ...
    async def create_skill(
        self,
        *,
        name: str,
        description: str | None = ...,
    ) -> dict[str, Any]: ...
    async def get_skill(
        self,
        skill_id: str,
        *,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    async def list_skill_versions(
        self,
        *,
        skill_id: str,
        skill_uuid: str | uuid.UUID | None = ...,
        limit: int = ...,
        cursor: str | None = ...,
        reverse: bool = ...,
    ) -> CursorPage: ...
    async def get_skill_version(
        self,
        *,
        skill_id: str,
        version_id: str | uuid.UUID,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    async def publish_skill_version(
        self,
        *,
        skill_id: str,
        files: list[dict[str, Any]],
        skill_uuid: str | uuid.UUID | None = ...,
        base_version_id: str | None = ...,
    ) -> dict[str, Any]: ...
    async def restore_skill_version(
        self,
        *,
        skill_id: str,
        version_id: str | uuid.UUID,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    async def archive_skill(
        self,
        skill_id: str,
        *,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> None: ...
    async def get_skill_draft(
        self,
        skill_id: str,
        *,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    async def get_skill_draft_file(
        self,
        *,
        skill_id: str,
        path: str,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    async def patch_skill_draft(
        self,
        *,
        skill_id: str,
        base_revision: int,
        operations: list[dict[str, Any]],
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    async def publish_skill_draft(
        self,
        skill_id: str,
        *,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...

class _Agents:
    @property
    def aio(self) -> _AgentsAsync: ...
    def list_presets(self) -> list[dict[str, Any]]: ...
    def create_preset(
        self,
        *,
        name: str,
        model_name: str,
        model_provider: str,
        slug: str | Unset = ...,
        description: str | Unset = ...,
        instructions: str | Unset = ...,
        base_url: str | Unset = ...,
        output_type: str | dict[str, Any] | Unset = ...,
        actions: list[str] | Unset = ...,
    ) -> dict[str, Any]: ...
    def get_preset(
        self,
        slug: str,
    ) -> dict[str, Any]: ...
    def update_preset(
        self,
        slug: str,
        *,
        name: str | Unset = ...,
        new_slug: str | Unset = ...,
        description: str | Unset = ...,
        instructions: str | Unset = ...,
        model_name: str | Unset = ...,
        model_provider: str | Unset = ...,
        base_url: str | Unset = ...,
        output_type: str | dict[str, Any] | Unset = ...,
        actions: list[str] | Unset = ...,
    ) -> dict[str, Any]: ...
    def delete_preset(
        self,
        slug: str,
    ) -> None: ...
    def list_skills(
        self,
        *,
        limit: int = ...,
        cursor: str | None = ...,
        reverse: bool = ...,
    ) -> CursorPage: ...
    def create_skill(
        self,
        *,
        name: str,
        description: str | None = ...,
    ) -> dict[str, Any]: ...
    def get_skill(
        self,
        skill_id: str,
        *,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    def list_skill_versions(
        self,
        *,
        skill_id: str,
        skill_uuid: str | uuid.UUID | None = ...,
        limit: int = ...,
        cursor: str | None = ...,
        reverse: bool = ...,
    ) -> CursorPage: ...
    def get_skill_version(
        self,
        *,
        skill_id: str,
        version_id: str | uuid.UUID,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    def publish_skill_version(
        self,
        *,
        skill_id: str,
        files: list[dict[str, Any]],
        skill_uuid: str | uuid.UUID | None = ...,
        base_version_id: str | None = ...,
    ) -> dict[str, Any]: ...
    def restore_skill_version(
        self,
        *,
        skill_id: str,
        version_id: str | uuid.UUID,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    def archive_skill(
        self,
        skill_id: str,
        *,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> None: ...
    def get_skill_draft(
        self,
        skill_id: str,
        *,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    def get_skill_draft_file(
        self,
        *,
        skill_id: str,
        path: str,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    def patch_skill_draft(
        self,
        *,
        skill_id: str,
        base_revision: int,
        operations: list[dict[str, Any]],
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...
    def publish_skill_draft(
        self,
        skill_id: str,
        *,
        skill_uuid: str | uuid.UUID | None = ...,
    ) -> dict[str, Any]: ...

class _CasesAsync:
    async def aggregate_cases(
        self, spec: dict[str, Any]
    ) -> types.AggregateResponse: ...
    async def create_case(
        self,
        *,
        summary: str,
        description: str,
        status: CaseStatus = ...,
        priority: CasePriority = ...,
        severity: CaseSeverity = ...,
        verdict: CaseVerdict | None | Unset = ...,
        assignee_id: str | None | Unset = ...,
        payload: dict[str, Any] | None | Unset = ...,
        tags: list[str] | None | Unset = ...,
        fields: dict[str, Any] | None | Unset = ...,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = ...,
    ) -> types.CaseRead: ...
    async def get_case(
        self,
        case_id: str,
        *,
        include_rows: bool | Unset = ...,
    ) -> types.CaseRead: ...
    async def update_case(
        self,
        case_id: str,
        *,
        summary: str | Unset = ...,
        description: str | None | Unset = ...,
        status: CaseStatus | Unset = ...,
        priority: CasePriority | Unset = ...,
        severity: CaseSeverity | Unset = ...,
        verdict: CaseVerdict | None | Unset = ...,
        assignee_id: str | None | Unset = ...,
        payload: dict[str, Any] | None | Unset = ...,
        fields: dict[str, Any] | None | Unset = ...,
        tags: list[str] | None | Unset = ...,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = ...,
    ) -> types.CaseRead: ...
    async def delete_case(
        self,
        case_id: str,
    ) -> None: ...
    async def list_cases(
        self,
        *,
        limit: int = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
        order_by: str | Unset = ...,
        sort: Literal["asc", "desc"] | Unset = ...,
        include_rows: bool | Unset = ...,
        include_payload: bool | Unset = ...,
        payload_fields: list[str] | Unset = ...,
        payload_paths: list[list[str]] | Unset = ...,
    ) -> types.CaseListResponse: ...
    async def search_cases(
        self,
        *,
        limit: int = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
        view_id: str | Unset = ...,
        search_term: str | Unset = ...,
        search_mode: Literal["full_text", "literal"] | Unset = ...,
        search_columns: list[Literal["summary", "description"]] | Unset = ...,
        short_id: str | Unset = ...,
        case_id: str | Unset = ...,
        filters: dict[str, Any] | Unset = ...,
        hierarchy: Literal["all", "top_level"] | Unset = ...,
        parent_id: str | Unset = ...,
        status: list[CaseStatus] | Unset = ...,
        priority: list[CasePriority] | Unset = ...,
        severity: list[CaseSeverity] | Unset = ...,
        assignee_id: list[str] | Unset = ...,
        tags: list[str] | Unset = ...,
        dropdown: list[str] | Unset = ...,
        order_by: str | Unset = ...,
        sort: Literal["asc", "desc"] | Unset = ...,
        start_time: datetime | str | Unset = ...,
        end_time: datetime | str | Unset = ...,
        updated_after: datetime | str | Unset = ...,
        updated_before: datetime | str | Unset = ...,
        created_by: list[str] | Unset = ...,
        created_within: dict[str, Any] | Unset = ...,
        updated_within: dict[str, Any] | Unset = ...,
        include_rows: bool | Unset = ...,
        include_payload: bool | Unset = ...,
        payload_fields: list[str] | Unset = ...,
        payload_paths: list[list[str]] | Unset = ...,
        include_durations: bool | Unset = ...,
        include_count: bool | Unset = ...,
        field_ids: list[str] | Unset = ...,
    ) -> types.CaseListResponse: ...
    async def list_views(
        self, *, limit: int = ..., cursor: str | Unset = ...
    ) -> types.CaseViewListResponse: ...
    async def list_builtin_views(self) -> list[types.CaseViewRead]: ...
    async def get_view(self, view_id: str) -> types.CaseViewDetail: ...
    async def list_comments(
        self,
        case_id: str,
    ) -> list[types.CaseCommentRead]: ...
    async def list_comment_threads(
        self,
        case_id: str,
    ) -> list[types.CaseCommentThreadRead]: ...
    async def create_comment(
        self,
        case_id: str,
        *,
        content: str,
        parent_id: str | Unset = ...,
    ) -> types.CaseCommentRead: ...
    async def reply_to_comment(
        self,
        case_id: str,
        *,
        parent_comment_id: str,
        content: str,
    ) -> types.CaseComment: ...
    async def update_comment(
        self,
        case_id: str,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseCommentRead: ...
    async def update_comment_by_id(
        self,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseCommentRead: ...
    async def get_comment_thread(
        self,
        comment_id: str,
    ) -> types.CaseCommentThreadRead: ...
    async def delete_comment(
        self,
        case_id: str,
        comment_id: str,
    ) -> None: ...
    async def list_tags(
        self,
        case_id: str,
    ) -> list[types.TagRead]: ...
    async def add_tag(
        self,
        case_id: str,
        *,
        tag_id: str,
        create_if_missing: bool = ...,
    ) -> types.TagRead: ...
    async def remove_tag(
        self,
        case_id: str,
        *,
        tag_id: str,
    ) -> None: ...
    async def delete_case_tag(
        self,
        tag_id: str,
    ) -> None: ...
    async def list_attachments(
        self,
        case_id: str,
    ) -> list[types.CaseAttachmentRead]: ...
    async def create_attachment(
        self,
        case_id: str,
        *,
        filename: str,
        content_base64: str,
        content_type: str = ...,
    ) -> types.CaseAttachmentRead: ...
    async def get_attachment(
        self,
        case_id: str,
        attachment_id: str,
        *,
        expiry: int | None = ...,
    ) -> types.CaseAttachmentDownloadResponse: ...
    async def get_attachment_download_url(
        self,
        case_id: str,
        attachment_id: str,
        *,
        expiry: int | None = ...,
    ) -> str: ...
    async def download_attachment(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
    ) -> types.CaseAttachmentDownloadData: ...
    async def delete_attachment(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
    ) -> None: ...
    async def list_events(
        self,
        case_id: str,
    ) -> types.CaseEventsWithUsers: ...
    async def assign_user(
        self,
        case_id: str,
        *,
        assignee_id: str,
    ) -> types.CaseRead: ...
    async def assign_user_by_email(
        self,
        case_id: str,
        *,
        email: str,
    ) -> types.Case: ...
    async def create_case_simple(
        self,
        *,
        summary: str,
        description: str,
        status: CaseStatus = ...,
        priority: CasePriority = ...,
        severity: CaseSeverity = ...,
        verdict: CaseVerdict | None | Unset = ...,
        assignee_id: str | None | Unset = ...,
        payload: dict[str, Any] | None | Unset = ...,
        tags: list[str] | None | Unset = ...,
        fields: dict[str, Any] | None | Unset = ...,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = ...,
        create_missing_tags: bool = ...,
        parent_case_id: str | Unset = ...,
        case_type: str | Unset = ...,
    ) -> types.Case: ...
    async def list_case_types(
        self,
        *,
        search: str | None = ...,
        limit: int = ...,
        cursor: str | None = ...,
    ) -> dict[str, Any]: ...
    async def get_case_type(
        self, name: str, *, version: int | None = ...
    ) -> dict[str, Any]: ...
    async def create_case_type(
        self,
        *,
        name: str,
        title: str,
        definition: dict[str, Any],
        description: str | None = ...,
    ) -> dict[str, Any]: ...
    async def update_case_type(
        self,
        name: str,
        *,
        title: str | None = ...,
        description: str | None = ...,
        definition: dict[str, Any] | None = ...,
    ) -> dict[str, Any]: ...
    async def preview_case_type(
        self,
        *,
        name: str | None = ...,
        version: int | None = ...,
        definition: dict[str, Any] | None = ...,
        case_id: str | None = ...,
    ) -> dict[str, Any]: ...
    async def batch_set_parent(
        self, *, case_ids: list[str], parent_case_id: str
    ) -> types.CaseBatchResponse: ...
    async def batch_clear_parent(
        self, *, case_ids: list[str]
    ) -> types.CaseBatchResponse: ...
    async def update_case_simple(
        self,
        case_id: str,
        *,
        summary: str | Unset = ...,
        description: str | None | Unset = ...,
        status: CaseStatus | Unset = ...,
        priority: CasePriority | Unset = ...,
        severity: CaseSeverity | Unset = ...,
        verdict: CaseVerdict | None | Unset = ...,
        assignee_id: str | None | Unset = ...,
        payload: dict[str, Any] | None | Unset = ...,
        fields: dict[str, Any] | None | Unset = ...,
        tags: list[str] | None | Unset = ...,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = ...,
        append_description: bool = ...,
        create_missing_tags: bool = ...,
    ) -> types.Case: ...
    async def create_comment_simple(
        self,
        case_id: str,
        *,
        content: str,
        parent_id: str | Unset = ...,
        workflow_id: str | Unset = ...,
    ) -> types.CaseComment: ...
    async def update_comment_simple(
        self,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseComment: ...
    async def assign_user_simple(
        self,
        case_id: str,
        *,
        assignee_id: str,
    ) -> types.Case: ...
    async def get_attachment_metadata(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
    ) -> types.CaseAttachmentRead: ...
    async def get_attachment_presigned_url(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
        *,
        expiry: int | None = ...,
    ) -> str: ...
    async def get_case_metrics(
        self,
        case_ids: list[str],
    ) -> list[types.CaseDurationMetric]: ...
    async def create_task(
        self,
        case_id: str,
        *,
        title: str,
        description: str | None | Unset = ...,
        priority: str = ...,
        status: str = ...,
        assignee_id: str | None | Unset = ...,
        workflow_id: str | None | Unset = ...,
        default_trigger_values: dict[str, Any] | None | Unset = ...,
    ) -> types.CaseTaskRead: ...
    async def get_task(
        self,
        task_id: str,
    ) -> types.CaseTaskRead: ...
    async def list_tasks(
        self,
        case_id: str,
    ) -> list[types.CaseTaskRead]: ...
    async def update_task(
        self,
        task_id: str,
        *,
        title: str | Unset = ...,
        description: str | None | Unset = ...,
        priority: str | Unset = ...,
        status: str | Unset = ...,
        assignee_id: str | None | Unset = ...,
        workflow_id: str | None | Unset = ...,
        default_trigger_values: dict[str, Any] | None | Unset = ...,
    ) -> types.CaseTaskRead: ...
    async def run_task(
        self,
        case_id: str,
        task_id: str,
        *,
        inputs: dict[str, Any] | None | Unset = ...,
    ) -> types.CaseTaskRunRead: ...
    async def delete_task(
        self,
        task_id: str,
    ) -> None: ...
    async def list_case_rows(
        self,
        case_id: str,
        *,
        limit: int = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
    ) -> dict[str, Any]: ...
    async def list_linked_cases(
        self,
        table_id: str,
        row_id: str,
        *,
        limit: int = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
        order_by: str | Unset = ...,
        sort: Literal["asc", "desc"] | Unset = ...,
        exclude_case_id: str | Unset = ...,
    ) -> types.CaseListResponse: ...
    async def link_case_row(
        self,
        case_id: str,
        *,
        table_id: str,
        row_id: str,
    ) -> types.CaseTableRowRead: ...
    async def unlink_case_row(
        self,
        case_id: str,
        *,
        table_id: str,
        row_id: str,
    ) -> None: ...
    async def insert_case_row(
        self,
        case_id: str,
        *,
        table_id: str,
        row: dict[str, Any],
    ) -> types.CaseTableRowRead: ...

class _Cases:
    @property
    def aio(self) -> _CasesAsync: ...
    def aggregate_cases(self, spec: dict[str, Any]) -> types.AggregateResponse: ...
    def create_case(
        self,
        *,
        summary: str,
        description: str,
        status: CaseStatus = ...,
        priority: CasePriority = ...,
        severity: CaseSeverity = ...,
        verdict: CaseVerdict | None | Unset = ...,
        assignee_id: str | None | Unset = ...,
        payload: dict[str, Any] | None | Unset = ...,
        tags: list[str] | None | Unset = ...,
        fields: dict[str, Any] | None | Unset = ...,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = ...,
    ) -> types.CaseRead: ...
    def get_case(
        self,
        case_id: str,
        *,
        include_rows: bool | Unset = ...,
    ) -> types.CaseRead: ...
    def update_case(
        self,
        case_id: str,
        *,
        summary: str | Unset = ...,
        description: str | None | Unset = ...,
        status: CaseStatus | Unset = ...,
        priority: CasePriority | Unset = ...,
        severity: CaseSeverity | Unset = ...,
        verdict: CaseVerdict | None | Unset = ...,
        assignee_id: str | None | Unset = ...,
        payload: dict[str, Any] | None | Unset = ...,
        fields: dict[str, Any] | None | Unset = ...,
        tags: list[str] | None | Unset = ...,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = ...,
    ) -> types.CaseRead: ...
    def delete_case(
        self,
        case_id: str,
    ) -> None: ...
    def list_cases(
        self,
        *,
        limit: int = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
        order_by: str | Unset = ...,
        sort: Literal["asc", "desc"] | Unset = ...,
        include_rows: bool | Unset = ...,
        include_payload: bool | Unset = ...,
        payload_fields: list[str] | Unset = ...,
        payload_paths: list[list[str]] | Unset = ...,
    ) -> types.CaseListResponse: ...
    def search_cases(
        self,
        *,
        limit: int = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
        view_id: str | Unset = ...,
        search_term: str | Unset = ...,
        search_mode: Literal["full_text", "literal"] | Unset = ...,
        search_columns: list[Literal["summary", "description"]] | Unset = ...,
        short_id: str | Unset = ...,
        case_id: str | Unset = ...,
        filters: dict[str, Any] | Unset = ...,
        hierarchy: Literal["all", "top_level"] | Unset = ...,
        parent_id: str | Unset = ...,
        status: list[CaseStatus] | Unset = ...,
        priority: list[CasePriority] | Unset = ...,
        severity: list[CaseSeverity] | Unset = ...,
        assignee_id: list[str] | Unset = ...,
        tags: list[str] | Unset = ...,
        dropdown: list[str] | Unset = ...,
        order_by: str | Unset = ...,
        sort: Literal["asc", "desc"] | Unset = ...,
        start_time: datetime | str | Unset = ...,
        end_time: datetime | str | Unset = ...,
        updated_after: datetime | str | Unset = ...,
        updated_before: datetime | str | Unset = ...,
        created_by: list[str] | Unset = ...,
        created_within: dict[str, Any] | Unset = ...,
        updated_within: dict[str, Any] | Unset = ...,
        include_rows: bool | Unset = ...,
        include_payload: bool | Unset = ...,
        payload_fields: list[str] | Unset = ...,
        payload_paths: list[list[str]] | Unset = ...,
        include_durations: bool | Unset = ...,
        include_count: bool | Unset = ...,
        field_ids: list[str] | Unset = ...,
    ) -> types.CaseListResponse: ...
    def list_views(
        self, *, limit: int = ..., cursor: str | Unset = ...
    ) -> types.CaseViewListResponse: ...
    def list_builtin_views(self) -> list[types.CaseViewRead]: ...
    def get_view(self, view_id: str) -> types.CaseViewDetail: ...
    def list_comments(
        self,
        case_id: str,
    ) -> list[types.CaseCommentRead]: ...
    def list_comment_threads(
        self,
        case_id: str,
    ) -> list[types.CaseCommentThreadRead]: ...
    def create_comment(
        self,
        case_id: str,
        *,
        content: str,
        parent_id: str | Unset = ...,
    ) -> types.CaseCommentRead: ...
    def reply_to_comment(
        self,
        case_id: str,
        *,
        parent_comment_id: str,
        content: str,
    ) -> types.CaseComment: ...
    def update_comment(
        self,
        case_id: str,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseCommentRead: ...
    def update_comment_by_id(
        self,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseCommentRead: ...
    def get_comment_thread(
        self,
        comment_id: str,
    ) -> types.CaseCommentThreadRead: ...
    def delete_comment(
        self,
        case_id: str,
        comment_id: str,
    ) -> None: ...
    def list_tags(
        self,
        case_id: str,
    ) -> list[types.TagRead]: ...
    def add_tag(
        self,
        case_id: str,
        *,
        tag_id: str,
        create_if_missing: bool = ...,
    ) -> types.TagRead: ...
    def remove_tag(
        self,
        case_id: str,
        *,
        tag_id: str,
    ) -> None: ...
    def delete_case_tag(
        self,
        tag_id: str,
    ) -> None: ...
    def list_attachments(
        self,
        case_id: str,
    ) -> list[types.CaseAttachmentRead]: ...
    def create_attachment(
        self,
        case_id: str,
        *,
        filename: str,
        content_base64: str,
        content_type: str = ...,
    ) -> types.CaseAttachmentRead: ...
    def get_attachment(
        self,
        case_id: str,
        attachment_id: str,
        *,
        expiry: int | None = ...,
    ) -> types.CaseAttachmentDownloadResponse: ...
    def get_attachment_download_url(
        self,
        case_id: str,
        attachment_id: str,
        *,
        expiry: int | None = ...,
    ) -> str: ...
    def download_attachment(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
    ) -> types.CaseAttachmentDownloadData: ...
    def delete_attachment(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
    ) -> None: ...
    def list_events(
        self,
        case_id: str,
    ) -> types.CaseEventsWithUsers: ...
    def assign_user(
        self,
        case_id: str,
        *,
        assignee_id: str,
    ) -> types.CaseRead: ...
    def assign_user_by_email(
        self,
        case_id: str,
        *,
        email: str,
    ) -> types.Case: ...
    def create_case_simple(
        self,
        *,
        summary: str,
        description: str,
        status: CaseStatus = ...,
        priority: CasePriority = ...,
        severity: CaseSeverity = ...,
        verdict: CaseVerdict | None | Unset = ...,
        assignee_id: str | None | Unset = ...,
        payload: dict[str, Any] | None | Unset = ...,
        tags: list[str] | None | Unset = ...,
        fields: dict[str, Any] | None | Unset = ...,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = ...,
        create_missing_tags: bool = ...,
        parent_case_id: str | Unset = ...,
        case_type: str | Unset = ...,
    ) -> types.Case: ...
    def list_case_types(
        self,
        *,
        search: str | None = ...,
        limit: int = ...,
        cursor: str | None = ...,
    ) -> dict[str, Any]: ...
    def get_case_type(
        self, name: str, *, version: int | None = ...
    ) -> dict[str, Any]: ...
    def create_case_type(
        self,
        *,
        name: str,
        title: str,
        definition: dict[str, Any],
        description: str | None = ...,
    ) -> dict[str, Any]: ...
    def update_case_type(
        self,
        name: str,
        *,
        title: str | None = ...,
        description: str | None = ...,
        definition: dict[str, Any] | None = ...,
    ) -> dict[str, Any]: ...
    def preview_case_type(
        self,
        *,
        name: str | None = ...,
        version: int | None = ...,
        definition: dict[str, Any] | None = ...,
        case_id: str | None = ...,
    ) -> dict[str, Any]: ...
    def batch_set_parent(
        self, *, case_ids: list[str], parent_case_id: str
    ) -> types.CaseBatchResponse: ...
    def batch_clear_parent(self, *, case_ids: list[str]) -> types.CaseBatchResponse: ...
    def update_case_simple(
        self,
        case_id: str,
        *,
        summary: str | Unset = ...,
        description: str | None | Unset = ...,
        status: CaseStatus | Unset = ...,
        priority: CasePriority | Unset = ...,
        severity: CaseSeverity | Unset = ...,
        verdict: CaseVerdict | None | Unset = ...,
        assignee_id: str | None | Unset = ...,
        payload: dict[str, Any] | None | Unset = ...,
        fields: dict[str, Any] | None | Unset = ...,
        tags: list[str] | None | Unset = ...,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = ...,
        append_description: bool = ...,
        create_missing_tags: bool = ...,
    ) -> types.Case: ...
    def create_comment_simple(
        self,
        case_id: str,
        *,
        content: str,
        parent_id: str | Unset = ...,
        workflow_id: str | Unset = ...,
    ) -> types.CaseComment: ...
    def update_comment_simple(
        self,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseComment: ...
    def assign_user_simple(
        self,
        case_id: str,
        *,
        assignee_id: str,
    ) -> types.Case: ...
    def get_attachment_metadata(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
    ) -> types.CaseAttachmentRead: ...
    def get_attachment_presigned_url(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
        *,
        expiry: int | None = ...,
    ) -> str: ...
    def get_case_metrics(
        self,
        case_ids: list[str],
    ) -> list[types.CaseDurationMetric]: ...
    def create_task(
        self,
        case_id: str,
        *,
        title: str,
        description: str | None | Unset = ...,
        priority: str = ...,
        status: str = ...,
        assignee_id: str | None | Unset = ...,
        workflow_id: str | None | Unset = ...,
        default_trigger_values: dict[str, Any] | None | Unset = ...,
    ) -> types.CaseTaskRead: ...
    def get_task(
        self,
        task_id: str,
    ) -> types.CaseTaskRead: ...
    def list_tasks(
        self,
        case_id: str,
    ) -> list[types.CaseTaskRead]: ...
    def update_task(
        self,
        task_id: str,
        *,
        title: str | Unset = ...,
        description: str | None | Unset = ...,
        priority: str | Unset = ...,
        status: str | Unset = ...,
        assignee_id: str | None | Unset = ...,
        workflow_id: str | None | Unset = ...,
        default_trigger_values: dict[str, Any] | None | Unset = ...,
    ) -> types.CaseTaskRead: ...
    def delete_task(
        self,
        task_id: str,
    ) -> None: ...
    def list_case_rows(
        self,
        case_id: str,
        *,
        limit: int = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
    ) -> dict[str, Any]: ...
    def list_linked_cases(
        self,
        table_id: str,
        row_id: str,
        *,
        limit: int = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
        order_by: str | Unset = ...,
        sort: Literal["asc", "desc"] | Unset = ...,
        exclude_case_id: str | Unset = ...,
    ) -> types.CaseListResponse: ...
    def link_case_row(
        self,
        case_id: str,
        *,
        table_id: str,
        row_id: str,
    ) -> types.CaseTableRowRead: ...
    def unlink_case_row(
        self,
        case_id: str,
        *,
        table_id: str,
        row_id: str,
    ) -> None: ...
    def insert_case_row(
        self,
        case_id: str,
        *,
        table_id: str,
        row: dict[str, Any],
    ) -> types.CaseTableRowRead: ...

class _DeduplicateAsync:
    async def create_digests(
        self,
        digests: list[str],
        expire_seconds: int,
    ) -> list[bool]: ...

class _Deduplicate:
    @property
    def aio(self) -> _DeduplicateAsync: ...
    def create_digests(
        self,
        digests: list[str],
        expire_seconds: int,
    ) -> list[bool]: ...

class _FormsAsync:
    async def list_forms(
        self, *, limit: int = ..., cursor: str | None = ...
    ) -> dict[str, Any]: ...
    async def get_form(self, form_id: str) -> dict[str, Any]: ...
    async def update_form(
        self,
        *,
        workflow_id: str,
        status: Literal["online", "offline"] | None = ...,
        config: dict[str, Any] | None = ...,
    ) -> dict[str, Any]: ...
    async def list_submissions(
        self,
        form_id: str,
        *,
        limit: int = ...,
        cursor: str | None = ...,
        submitted_after: datetime | None = ...,
        submitted_before: datetime | None = ...,
    ) -> dict[str, Any]: ...
    async def get_submission(self, submission_id: str) -> dict[str, Any]: ...
    async def delete_submission(self, submission_id: str) -> None: ...
    async def download_file(self, file_id: str) -> dict[str, Any]: ...

class _Forms:
    @property
    def aio(self) -> _FormsAsync: ...
    def list_forms(
        self, *, limit: int = ..., cursor: str | None = ...
    ) -> dict[str, Any]: ...
    def get_form(self, form_id: str) -> dict[str, Any]: ...
    def update_form(
        self,
        *,
        workflow_id: str,
        status: Literal["online", "offline"] | None = ...,
        config: dict[str, Any] | None = ...,
    ) -> dict[str, Any]: ...
    def list_submissions(
        self,
        form_id: str,
        *,
        limit: int = ...,
        cursor: str | None = ...,
        submitted_after: datetime | None = ...,
        submitted_before: datetime | None = ...,
    ) -> dict[str, Any]: ...
    def get_submission(self, submission_id: str) -> dict[str, Any]: ...
    def delete_submission(self, submission_id: str) -> None: ...
    def download_file(self, file_id: str) -> dict[str, Any]: ...

class _TablesAsync:
    async def search(
        self,
        table: str,
        query: str,
        *,
        limit: int = ...,
        cursor: str | None = ...,
        allow_partial: bool = ...,
    ) -> types.SemanticSearchPage: ...
    async def aggregate_rows(
        self, table_name: str, spec: dict[str, Any]
    ) -> types.AggregateResponse: ...
    async def list_tables(self) -> list[types.Table]: ...
    async def create_table(
        self,
        *,
        name: str,
        columns: list[dict[str, Any]] | Unset = ...,
        raise_on_duplicate: bool = ...,
    ) -> types.Table: ...
    async def get_table_metadata(
        self,
        name: str,
    ) -> types.TableRead: ...
    async def update_table(
        self,
        *,
        name: str,
        new_name: str,
    ) -> types.TableRead: ...
    async def create_column(
        self,
        *,
        table: str,
        column: dict[str, Any],
    ) -> types.TableRead: ...
    async def update_column(
        self,
        *,
        table: str,
        column: str,
        update: dict[str, Any],
    ) -> types.TableRead: ...
    async def delete_column(
        self,
        *,
        table: str,
        column: str,
    ) -> types.TableRead: ...
    async def lookup(
        self,
        *,
        table: str,
        column: str,
        value: Any,
    ) -> dict[str, Any] | None: ...
    async def lookup_many(
        self,
        *,
        table: str,
        column: str,
        value: Any,
        limit: int | Unset = ...,
    ) -> list[dict[str, Any]]: ...
    async def exists(
        self,
        *,
        table: str,
        column: str,
        value: Any,
    ) -> bool: ...
    async def search_rows(
        self,
        *,
        table: str,
        search_term: str | Unset = ...,
        start_time: datetime | str | Unset = ...,
        end_time: datetime | str | Unset = ...,
        updated_before: datetime | str | Unset = ...,
        updated_after: datetime | str | Unset = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
        limit: int | Unset = ...,
    ) -> types.TableSearchResponse | list[dict[str, Any]]: ...
    async def insert_row(
        self,
        *,
        table: str,
        row_data: dict[str, Any],
        upsert: bool = ...,
    ) -> dict[str, Any]: ...
    async def insert_rows(
        self,
        *,
        table: str,
        rows_data: list[dict[str, Any]],
        upsert: bool = ...,
    ) -> int: ...
    async def update_row(
        self,
        *,
        table: str,
        row_id: str,
        row_data: dict[str, Any],
    ) -> dict[str, Any]: ...
    async def delete_row(
        self,
        *,
        table: str,
        row_id: str,
    ) -> None: ...
    async def download(
        self,
        *,
        table: str,
        format: Literal["json", "ndjson", "csv", "markdown"] | Unset = ...,
        limit: int | Unset = ...,
    ) -> list[dict[str, Any]] | str: ...

class _Tables:
    def search(
        self,
        table: str,
        query: str,
        *,
        limit: int = ...,
        cursor: str | None = ...,
        allow_partial: bool = ...,
    ) -> types.SemanticSearchPage: ...
    def aggregate_rows(
        self, table_name: str, spec: dict[str, Any]
    ) -> types.AggregateResponse: ...
    @property
    def aio(self) -> _TablesAsync: ...
    def list_tables(self) -> list[types.Table]: ...
    def create_table(
        self,
        *,
        name: str,
        columns: list[dict[str, Any]] | Unset = ...,
        raise_on_duplicate: bool = ...,
    ) -> types.Table: ...
    def get_table_metadata(
        self,
        name: str,
    ) -> types.TableRead: ...
    def update_table(
        self,
        *,
        name: str,
        new_name: str,
    ) -> types.TableRead: ...
    def create_column(
        self,
        *,
        table: str,
        column: dict[str, Any],
    ) -> types.TableRead: ...
    def update_column(
        self,
        *,
        table: str,
        column: str,
        update: dict[str, Any],
    ) -> types.TableRead: ...
    def delete_column(
        self,
        *,
        table: str,
        column: str,
    ) -> types.TableRead: ...
    def lookup(
        self,
        *,
        table: str,
        column: str,
        value: Any,
    ) -> dict[str, Any] | None: ...
    def lookup_many(
        self,
        *,
        table: str,
        column: str,
        value: Any,
        limit: int | Unset = ...,
    ) -> list[dict[str, Any]]: ...
    def exists(
        self,
        *,
        table: str,
        column: str,
        value: Any,
    ) -> bool: ...
    def search_rows(
        self,
        *,
        table: str,
        search_term: str | Unset = ...,
        start_time: datetime | str | Unset = ...,
        end_time: datetime | str | Unset = ...,
        updated_before: datetime | str | Unset = ...,
        updated_after: datetime | str | Unset = ...,
        cursor: str | Unset = ...,
        reverse: bool | Unset = ...,
        limit: int | Unset = ...,
    ) -> types.TableSearchResponse | list[dict[str, Any]]: ...
    def insert_row(
        self,
        *,
        table: str,
        row_data: dict[str, Any],
        upsert: bool = ...,
    ) -> dict[str, Any]: ...
    def insert_rows(
        self,
        *,
        table: str,
        rows_data: list[dict[str, Any]],
        upsert: bool = ...,
    ) -> int: ...
    def update_row(
        self,
        *,
        table: str,
        row_id: str,
        row_data: dict[str, Any],
    ) -> dict[str, Any]: ...
    def delete_row(
        self,
        *,
        table: str,
        row_id: str,
    ) -> None: ...
    def download(
        self,
        *,
        table: str,
        format: Literal["json", "ndjson", "csv", "markdown"] | Unset = ...,
        limit: int | Unset = ...,
    ) -> list[dict[str, Any]] | str: ...

class _VariablesAsync:
    async def get(
        self,
        name: str,
        key: str,
        *,
        environment: str | Unset = ...,
    ) -> Any: ...
    async def get_or_default(
        self,
        name: str,
        key: str,
        default: T,
        *,
        environment: str | Unset = ...,
    ) -> Any | T: ...
    async def get_variable(
        self,
        name: str,
        *,
        environment: str | Unset = ...,
    ) -> dict[str, Any]: ...

class _Variables:
    @property
    def aio(self) -> _VariablesAsync: ...
    def get(
        self,
        name: str,
        key: str,
        *,
        environment: str | Unset = ...,
    ) -> Any: ...
    def get_or_default(
        self,
        name: str,
        key: str,
        default: T,
        *,
        environment: str | Unset = ...,
    ) -> Any | T: ...
    def get_variable(
        self,
        name: str,
        *,
        environment: str | Unset = ...,
    ) -> dict[str, Any]: ...

class _WorkflowsAsync:
    async def delete_tag(
        self,
        tag_id: str,
    ) -> None: ...
    async def execute(
        self,
        *,
        workflow_id: str | None = ...,
        workflow_alias: str | None = ...,
        trigger_inputs: Any | Unset = ...,
        environment: str | None = ...,
        wait_strategy: Literal["wait", "detach"] = ...,
        timeout: float | None = ...,
        poll_interval: float = ...,
        parent_workflow_execution_id: str | None = ...,
    ) -> dict[str, Any]: ...
    async def get_status(
        self,
        workflow_execution_id: WorkflowExecutionID,
        *,
        include_events: bool = ...,
    ) -> types.WorkflowExecutionStatusRead: ...
    async def create_workflow(
        self,
        *,
        title: str | None = ...,
        description: str | None = ...,
        definition_yaml: str | None = ...,
    ) -> dict[str, Any]: ...
    async def get_workflow(
        self,
        *,
        workflow_id: str,
    ) -> dict[str, Any]: ...
    async def edit_workflow(
        self,
        *,
        workflow_id: str,
        base_revision: str,
        patch_ops: Sequence[JsonPatchOperation | dict[str, Any]],
        validate_only: bool = ...,
    ) -> dict[str, Any]: ...
    async def get_authoring_context(
        self,
        *,
        action_names: list[str] | None = ...,
        query: str | None = ...,
    ) -> dict[str, Any]: ...
    async def get_webhook(
        self,
        *,
        workflow_id: str,
    ) -> dict[str, Any]: ...
    async def update_webhook(
        self,
        *,
        workflow_id: str,
        status: Literal["online", "offline"],
    ) -> dict[str, Any]: ...
    async def get_case_trigger(
        self,
        *,
        workflow_id: str,
    ) -> dict[str, Any]: ...
    async def update_case_trigger(
        self,
        *,
        workflow_id: str,
        status: Literal["online", "offline"] | None = ...,
        event_types: list[str] | None = ...,
        tag_filters: list[str] | None = ...,
    ) -> dict[str, Any]: ...
    async def publish(
        self,
        *,
        workflow_id: str,
    ) -> dict[str, Any]: ...
    async def run(
        self,
        *,
        workflow_id: str,
        inputs: Any | None = ...,
        use_draft: bool = ...,
        version: int | None = ...,
    ) -> dict[str, Any]: ...
    async def list_executions(
        self,
        *,
        workflow_id: str,
        limit: int = ...,
        cursor: str | None = ...,
    ) -> types.WorkflowExecutionPageRead: ...

class _Workflows:
    @property
    def aio(self) -> _WorkflowsAsync: ...
    def delete_tag(
        self,
        tag_id: str,
    ) -> None: ...
    def execute(
        self,
        *,
        workflow_id: str | None = ...,
        workflow_alias: str | None = ...,
        trigger_inputs: Any | Unset = ...,
        environment: str | None = ...,
        wait_strategy: Literal["wait", "detach"] = ...,
        timeout: float | None = ...,
        poll_interval: float = ...,
        parent_workflow_execution_id: str | None = ...,
    ) -> dict[str, Any]: ...
    def get_status(
        self,
        workflow_execution_id: WorkflowExecutionID,
        *,
        include_events: bool = ...,
    ) -> types.WorkflowExecutionStatusRead: ...
    def create_workflow(
        self,
        *,
        title: str | None = ...,
        description: str | None = ...,
        definition_yaml: str | None = ...,
    ) -> dict[str, Any]: ...
    def get_workflow(
        self,
        *,
        workflow_id: str,
    ) -> dict[str, Any]: ...
    def edit_workflow(
        self,
        *,
        workflow_id: str,
        base_revision: str,
        patch_ops: Sequence[JsonPatchOperation | dict[str, Any]],
        validate_only: bool = ...,
    ) -> dict[str, Any]: ...
    def get_authoring_context(
        self,
        *,
        action_names: list[str] | None = ...,
        query: str | None = ...,
    ) -> dict[str, Any]: ...
    def get_webhook(
        self,
        *,
        workflow_id: str,
    ) -> dict[str, Any]: ...
    def update_webhook(
        self,
        *,
        workflow_id: str,
        status: Literal["online", "offline"],
    ) -> dict[str, Any]: ...
    def get_case_trigger(
        self,
        *,
        workflow_id: str,
    ) -> dict[str, Any]: ...
    def update_case_trigger(
        self,
        *,
        workflow_id: str,
        status: Literal["online", "offline"] | None = ...,
        event_types: list[str] | None = ...,
        tag_filters: list[str] | None = ...,
    ) -> dict[str, Any]: ...
    def publish(
        self,
        *,
        workflow_id: str,
    ) -> dict[str, Any]: ...
    def run(
        self,
        *,
        workflow_id: str,
        inputs: Any | None = ...,
        use_draft: bool = ...,
        version: int | None = ...,
    ) -> dict[str, Any]: ...
    def list_executions(
        self,
        *,
        workflow_id: str,
        limit: int = ...,
        cursor: str | None = ...,
    ) -> types.WorkflowExecutionPageRead: ...

agents: _Agents
cases: _Cases
deduplicate: _Deduplicate
forms: _Forms
tables: _Tables
variables: _Variables
workflows: _Workflows

workspace_id: str
workflow_id: str
run_id: str
wf_exec_id: str | None
environment: str
api_url: str
executor_url: str
token: str
client: TracecatClient
