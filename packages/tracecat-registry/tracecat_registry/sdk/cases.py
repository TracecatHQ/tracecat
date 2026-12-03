"""Cases SDK client for Tracecat API."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import orjson
from pydantic_core import to_jsonable_python

from tracecat_registry import types
from tracecat_registry.sdk.types import (
    UNSET,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseVerdict,
    Unset,
    is_set,
)

if TYPE_CHECKING:
    from tracecat_registry.sdk.client import TracecatClient


class CasesClient:
    """Client for Cases API operations."""

    def __init__(self, client: TracecatClient) -> None:
        self._client = client

    async def aggregate_cases(self, spec: dict[str, Any]) -> types.AggregateResponse:
        """Aggregate cases using the server's JSON query specification.

        Args:
            spec: Plain JSON filters, grouping, calculations, and result options.
                The server owns validation; its recursive models cannot be
                imported or mirrored by the standalone registry package.

        Returns:
            Flat groups and whether additional groups were omitted.
        """
        return await self._client.post("/cases/aggregate", json=spec)

    @staticmethod
    def _serialize_dropdown_values(
        dropdown_values: list[types.CaseDropdownValueInput] | None,
    ) -> list[dict[str, Any]] | None:
        """Serialize dropdown UUID values to strings for JSON transport."""
        if dropdown_values is None:
            return None

        serialized: list[dict[str, Any]] = []
        for dropdown_value in dropdown_values:
            item: dict[str, Any] = {}
            for key, value in dropdown_value.items():
                item[key] = str(value) if isinstance(value, UUID) else value
            serialized.append(item)
        return serialized

    # === Case CRUD === #

    async def create_case(
        self,
        *,
        summary: str,
        description: str,
        status: CaseStatus = "new",
        priority: CasePriority = "medium",
        severity: CaseSeverity = "medium",
        verdict: CaseVerdict | None | Unset = UNSET,
        assignee_id: str | None | Unset = UNSET,
        payload: dict[str, Any] | None | Unset = UNSET,
        tags: list[str] | None | Unset = UNSET,
        fields: dict[str, Any] | None | Unset = UNSET,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = UNSET,
    ) -> types.CaseRead:
        """Create a new case.

        Args:
            summary: Case summary/title.
            description: Case description.
            status: Case status.
            priority: Case priority.
            severity: Case severity.
            verdict: Case verdict. Omit or pass None for no verdict.
            assignee_id: User ID to assign the case to.
            payload: Additional JSON payload.
            tags: List of tag names or IDs to attach.
            fields: Custom field values.
            dropdown_values: Dropdown selections to set on the case.

        Returns:
            Created case data.
        """
        data: dict[str, Any] = {
            "summary": summary,
            "description": description,
            "status": status,
            "priority": priority,
            "severity": severity,
        }
        if is_set(verdict):
            data["verdict"] = verdict
        if is_set(assignee_id):
            data["assignee_id"] = assignee_id
        if is_set(payload):
            data["payload"] = payload
        if is_set(tags):
            data["tags"] = tags
        if is_set(fields):
            data["fields"] = fields
        if is_set(dropdown_values):
            # Write payloads use `dropdown_values` because they represent persisted
            # per-case selections (definition/option IDs).
            data["dropdown_values"] = self._serialize_dropdown_values(dropdown_values)

        return await self._client.post("/cases", json=data)

    async def get_case(
        self, case_id: str, *, include_rows: bool | Unset = UNSET
    ) -> types.CaseRead:
        """Get a case by ID.

        Args:
            case_id: The case UUID or short ID.

        Returns:
            Case data.
        """
        params: dict[str, Any] = {}
        if is_set(include_rows):
            params["include_rows"] = include_rows
        return await self._client.get(f"/cases/{case_id}", params=params)

    async def update_case(
        self,
        case_id: str,
        *,
        summary: str | Unset = UNSET,
        description: str | None | Unset = UNSET,
        status: CaseStatus | Unset = UNSET,
        priority: CasePriority | Unset = UNSET,
        severity: CaseSeverity | Unset = UNSET,
        verdict: CaseVerdict | None | Unset = UNSET,
        assignee_id: str | None | Unset = UNSET,
        payload: dict[str, Any] | None | Unset = UNSET,
        fields: dict[str, Any] | None | Unset = UNSET,
        tags: list[str] | None | Unset = UNSET,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = UNSET,
    ) -> types.CaseRead:
        """Update a case.

        Args:
            case_id: The case UUID or short ID.
            summary: New summary.
            description: New description. Pass None to clear.
            status: New status.
            priority: New priority.
            severity: New severity.
            verdict: New verdict. Pass None to clear.
            assignee_id: New assignee user ID. Pass None to unassign.
            payload: New payload (merged with existing). Pass None to clear.
            fields: Custom field values to update.
            tags: List of tag IDs or refs to set (replaces existing).
            dropdown_values: Dropdown selections to set or clear.

        Returns:
            Updated case data.
        """
        data: dict[str, Any] = {}
        if is_set(summary):
            data["summary"] = summary
        if is_set(description):
            data["description"] = description
        if is_set(status):
            data["status"] = status
        if is_set(priority):
            data["priority"] = priority
        if is_set(severity):
            data["severity"] = severity
        if is_set(verdict):
            data["verdict"] = verdict
        if is_set(assignee_id):
            data["assignee_id"] = assignee_id
        if is_set(payload):
            data["payload"] = payload
        if is_set(fields):
            data["fields"] = fields
        if is_set(tags):
            data["tags"] = tags
        if is_set(dropdown_values):
            # Keep write/update naming aligned with API body schemas:
            # `CaseCreate.dropdown_values` and `CaseUpdate.dropdown_values`.
            data["dropdown_values"] = self._serialize_dropdown_values(dropdown_values)

        return await self._client.patch(f"/cases/{case_id}", json=data)

    async def delete_case(self, case_id: str) -> None:
        """Delete a case.

        Args:
            case_id: The case UUID or short ID.
        """
        await self._client.delete(f"/cases/{case_id}")

    async def list_cases(
        self,
        *,
        limit: int = 20,
        cursor: str | Unset = UNSET,
        reverse: bool | Unset = UNSET,
        order_by: str | Unset = UNSET,
        sort: Literal["asc", "desc"] | Unset = UNSET,
        include_rows: bool | Unset = UNSET,
        include_payload: bool | Unset = UNSET,
        payload_fields: list[str] | Unset = UNSET,
        payload_paths: list[list[str]] | Unset = UNSET,
    ) -> types.CaseListResponse:
        """List cases using default server-side filtering.

        Args:
            limit: Maximum items per page.
            cursor: Pagination cursor.
            reverse: Reverse pagination direction.
            order_by: created_at, updated_at, priority, severity, status, tasks,
                assignee, or tags. Assignee uses lowercase email; tags uses the
                first normalized tag alphabetically. Missing values sort last.
            sort: Sort direction.
            include_payload: Return the full payload without a non-empty selector.
            payload_fields: Literal top-level keys to return. Includes the subset
                automatically, overriding include_payload. An empty list is omitted;
                an empty string selects the literal empty key.
            payload_paths: Up to 100 nested object paths (1 to 32 literal keys each),
                combined with payload_fields. Preserves nesting; selected parents
                include their whole value. Arrays are selected whole, without indexes.

        Returns:
            Paginated list of cases with cursor metadata.
        """
        params: dict[str, Any] = {"limit": limit}
        if is_set(cursor):
            params["cursor"] = cursor
        if is_set(reverse):
            params["reverse"] = reverse
        if is_set(order_by):
            params["order_by"] = order_by
        if is_set(sort):
            params["sort"] = sort
        if is_set(include_rows):
            params["include_rows"] = include_rows
        if is_set(include_payload):
            params["include_payload"] = include_payload
        if is_set(payload_fields) and payload_fields:
            params["payload_fields"] = payload_fields
        if is_set(payload_paths) and payload_paths:
            params["payload_paths"] = orjson.dumps(payload_paths).decode()

        return await self._client.get("/cases", params=params)

    async def search_cases(
        self,
        *,
        limit: int = 20,
        cursor: str | Unset = UNSET,
        reverse: bool | Unset = UNSET,
        view_id: str | Unset = UNSET,
        search_term: str | Unset = UNSET,
        search_mode: Literal["full_text", "literal"] | Unset = UNSET,
        search_columns: list[Literal["summary", "description"]] | Unset = UNSET,
        short_id: str | Unset = UNSET,
        case_id: str | Unset = UNSET,
        filters: dict[str, Any] | Unset = UNSET,
        hierarchy: Literal["all", "top_level"] | Unset = UNSET,
        parent_id: str | Unset = UNSET,
        status: list[CaseStatus] | Unset = UNSET,
        priority: list[CasePriority] | Unset = UNSET,
        severity: list[CaseSeverity] | Unset = UNSET,
        assignee_id: list[str] | Unset = UNSET,
        tags: list[str] | Unset = UNSET,
        dropdown: list[str] | Unset = UNSET,
        order_by: str | Unset = UNSET,
        sort: Literal["asc", "desc"] | Unset = UNSET,
        start_time: datetime | str | Unset = UNSET,
        end_time: datetime | str | Unset = UNSET,
        updated_after: datetime | str | Unset = UNSET,
        updated_before: datetime | str | Unset = UNSET,
        created_by: list[str] | Unset = UNSET,
        created_within: dict[str, Any] | Unset = UNSET,
        updated_within: dict[str, Any] | Unset = UNSET,
        include_rows: bool | Unset = UNSET,
        include_payload: bool | Unset = UNSET,
        payload_fields: list[str] | Unset = UNSET,
        payload_paths: list[list[str]] | Unset = UNSET,
        include_durations: bool | Unset = UNSET,
        include_count: bool | Unset = UNSET,
        field_ids: list[str] | Unset = UNSET,
    ) -> types.CaseListResponse:
        """Search cases with filtering and pagination.

        filters accepts the server's AND/OR/NOT JSON filter tree. Tags support
        in (any), AND of contains (all), NOT in (none), and is_null (untagged).
        Scalar exclusions omit unset values unless ORed with is_null.
        Payload equality uses field="payload.metadata.product.vendor_name", op="eq",
        value="Microsoft". Payload paths support only eq/ne/is_null. Use
        dot-separated literal keys or numeric array indices; keys containing dots
        are unsupported. Combine leaves with and/or/not. JSON scalar types are
        preserved; is_null matches missing paths, not explicit JSON null.
        Exact IDs and compatibility criteria are ANDed with the filter tree.
        Returned details are independent of matching.
        view_id runs a saved or built-in case view. Its matching criteria
        replace the request's: filters is ANDed with them, and any other
        matching field is rejected. Pagination, result options, and
        order_by/sort still apply; order_by overrides the view's saved order.
        Explicit full_text uses required words/per-field phrases and defaults to
        relevance. Literal is an escaped complete substring. Omitted mode retains
        legacy behavior. search_columns selects summary/description.
        created_by takes user IDs, or "me" for the signed-in user; workflows
        have no signed-in user, so "me" fails there. created_within and updated_within
        take a window ending now, such as {"amount": 30, "unit": "day"}
        (units: hour, day, week, month); they replace the matching fixed
        bounds.

        Either non-empty selector returns the selected subset. payload_fields
        and payload_paths combine and override include_payload. Up to 100 paths
        preserve object nesting and contain 1 to 32 literal keys each. Arrays are
        selected whole. Empty or unset selectors keep the flag's behavior.
        An empty string in the selector selects the literal empty key.

        order_by accepts relevance, created_at, updated_at, priority, severity,
        verdict, status, tasks, assignee, and tags. Assignee uses lowercase email; tags uses the
        first normalized tag alphabetically. Missing values sort last.
        """
        params: dict[str, Any] = {"limit": limit}
        if is_set(cursor):
            params["cursor"] = cursor
        if is_set(reverse):
            params["reverse"] = reverse
        if is_set(view_id):
            params["view_id"] = view_id
        if is_set(search_term):
            params["search_term"] = search_term
        if is_set(status):
            params["status"] = status
        if is_set(priority):
            params["priority"] = priority
        if is_set(severity):
            params["severity"] = severity
        if is_set(assignee_id):
            params["assignee_id"] = assignee_id
        if is_set(tags):
            params["tags"] = tags
        if is_set(dropdown):
            # Search uses query param `dropdown` (not `dropdown_values`) because this
            # is a filter expression list like "definition_ref:option_ref".
            params["dropdown"] = dropdown
        if is_set(order_by):
            params["order_by"] = order_by
        if is_set(sort):
            params["sort"] = sort
        if is_set(start_time):
            params["start_time"] = (
                start_time.isoformat()
                if isinstance(start_time, datetime)
                else start_time
            )
        if is_set(end_time):
            params["end_time"] = (
                end_time.isoformat() if isinstance(end_time, datetime) else end_time
            )
        if is_set(updated_after):
            params["updated_after"] = (
                updated_after.isoformat()
                if isinstance(updated_after, datetime)
                else updated_after
            )
        if is_set(updated_before):
            params["updated_before"] = (
                updated_before.isoformat()
                if isinstance(updated_before, datetime)
                else updated_before
            )
        if is_set(include_rows):
            params["include_rows"] = include_rows
        if is_set(include_payload):
            params["include_payload"] = include_payload
        if is_set(payload_fields) and payload_fields:
            params["payload_fields"] = payload_fields
        if is_set(payload_paths) and payload_paths:
            params["payload_paths"] = payload_paths

        for name, value in (
            ("search_mode", search_mode),
            ("search_columns", search_columns),
            ("short_id", short_id),
            ("case_id", case_id),
            ("filters", filters),
            ("created_by", created_by),
            ("created_within", created_within),
            ("updated_within", updated_within),
            ("hierarchy", hierarchy),
            ("parent_id", parent_id),
            ("include_durations", include_durations),
            ("include_count", include_count),
            ("field_ids", field_ids),
        ):
            if is_set(value):
                params[name] = value
        # The standalone registry forwards JSON; the server validates the shared AST.
        return await self._client.post("/cases/search", json=to_jsonable_python(params))

    # === Views === #

    async def list_views(
        self, *, limit: int = 100, cursor: str | Unset = UNSET
    ) -> types.CaseViewListResponse:
        """List shared saved case views. Workflows have no personal views.

        Args:
            limit: Maximum views per page.
            cursor: Continuation cursor from a previous page.
        """
        params: dict[str, Any] = {"limit": limit}
        if is_set(cursor):
            params["cursor"] = cursor
        return await self._client.get("/case-views", params=params)

    async def list_builtin_views(self) -> list[types.CaseViewRead]:
        """List the built-in case views, such as "Assigned to me"."""
        return await self._client.get("/case-views/builtins")

    async def get_view(self, view_id: str) -> types.CaseViewDetail:
        """Get one shared or built-in case view.

        Args:
            view_id: A saved view UUID or a built-in view ID.
        """
        return await self._client.get(f"/case-views/{view_id}")

    # === Comments === #

    async def list_comments(self, case_id: str) -> list[types.CaseCommentRead]:
        """List comments on a case.

        Args:
            case_id: The case UUID or short ID.

        Returns:
            List of comments.
        """
        return await self._client.get(f"/cases/{case_id}/comments")

    async def list_comment_threads(
        self, case_id: str
    ) -> list[types.CaseCommentThreadRead]:
        """List threaded comments on a case."""
        return await self._client.get(f"/cases/{case_id}/comments/threads")

    async def create_comment(
        self,
        case_id: str,
        *,
        content: str,
        parent_id: str | Unset = UNSET,
    ) -> types.CaseCommentRead:
        """Create a comment on a case.

        Args:
            case_id: The case UUID or short ID.
            content: Comment content.
            parent_id: Parent comment ID for replies.

        Returns:
            Created comment data.
        """
        data: dict[str, Any] = {
            "content": content,
        }
        if is_set(parent_id):
            data["parent_id"] = parent_id
        return await self._client.post(
            f"/cases/{case_id}/comments",
            json=data,
        )

    async def reply_to_comment(
        self,
        case_id: str,
        *,
        parent_comment_id: str,
        content: str,
    ) -> types.CaseComment:
        """Reply to a top-level case comment using the UDF-compatible endpoint."""
        return await self.create_comment_simple(
            case_id,
            content=content,
            parent_id=parent_comment_id,
        )

    async def update_comment(
        self,
        case_id: str,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseCommentRead:
        """Update a comment.

        Args:
            case_id: The case UUID or short ID.
            comment_id: The comment UUID.
            content: New content.

        Returns:
            Updated comment data.
        """
        return await self._client.patch(
            f"/cases/{case_id}/comments/{comment_id}",
            json={"content": content},
        )

    async def update_comment_by_id(
        self,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseCommentRead:
        """Update a comment by ID without requiring case_id.

        Args:
            comment_id: The comment UUID.
            content: New content.

        Returns:
            Updated comment data.
        """
        return await self._client.patch(
            f"/comments/{comment_id}",
            json={"content": content},
        )

    async def get_comment_thread(self, comment_id: str) -> types.CaseCommentThreadRead:
        """Get the thread containing a given comment."""
        return await self._client.get(f"/comments/{comment_id}/thread")

    async def delete_comment(self, case_id: str, comment_id: str) -> None:
        """Delete a comment.

        Args:
            case_id: The case UUID or short ID.
            comment_id: The comment UUID.
        """
        await self._client.delete(f"/cases/{case_id}/comments/{comment_id}")

    # === Tags === #

    async def list_tags(self, case_id: str) -> list[types.TagRead]:
        """List tags on a case.

        Args:
            case_id: The case UUID or short ID.

        Returns:
            List of tags.
        """
        return await self._client.get(f"/cases/{case_id}/tags")

    async def add_tag(
        self,
        case_id: str,
        *,
        tag_id: str,
        create_if_missing: bool = False,
    ) -> types.TagRead:
        """Add a tag to a case.

        Args:
            case_id: The case UUID or short ID.
            tag_id: The tag UUID or ref.
            create_if_missing: If True, create the tag if not found.

        Returns:
            The added tag data.
        """
        return await self._client.post(
            f"/cases/{case_id}/tags",
            json={"tag_id": tag_id, "create_if_missing": create_if_missing},
        )

    async def remove_tag(self, case_id: str, *, tag_id: str) -> None:
        """Remove a tag from a case.

        Args:
            case_id: The case UUID or short ID.
            tag_id: The tag UUID or ref.
        """
        await self._client.delete(f"/cases/{case_id}/tags/{tag_id}")

    async def delete_case_tag(self, tag_id: str) -> None:
        """Delete a case tag definition from the workspace.

        Args:
            tag_id: The tag UUID or ref.
        """
        await self._client.delete(f"/case-tags/{tag_id}")

    # === Attachments === #

    async def list_attachments(self, case_id: str) -> list[types.CaseAttachmentRead]:
        """List attachments on a case.

        Args:
            case_id: The case UUID or short ID.

        Returns:
            List of attachments.
        """
        return await self._client.get(f"/cases/{case_id}/attachments")

    async def create_attachment(
        self,
        case_id: str,
        *,
        filename: str,
        content_base64: str,
        content_type: str = "application/octet-stream",
    ) -> types.CaseAttachmentRead:
        """Create an attachment on a case.

        Args:
            case_id: The case UUID or short ID.
            filename: Filename for the attachment.
            content_base64: Base64-encoded file content.
            content_type: MIME type of the file.

        Returns:
            Created attachment data.
        """
        return await self._client.post(
            f"/cases/{case_id}/attachments",
            json={
                "filename": filename,
                "content_base64": content_base64,
                "content_type": content_type,
            },
        )

    async def get_attachment(
        self,
        case_id: str,
        attachment_id: str,
        *,
        expiry: int | None = None,
    ) -> types.CaseAttachmentDownloadResponse:
        """Get attachment download info.

        Args:
            case_id: The case UUID or short ID.
            attachment_id: The attachment UUID.
            expiry: Optional URL expiry time in seconds.

        Returns:
            Attachment data with download URL.
        """
        params = {"expiry": expiry} if expiry is not None else None
        return await self._client.get(
            f"/cases/{case_id}/attachments/{attachment_id}",
            params=params,
        )

    async def get_attachment_download_url(
        self,
        case_id: str,
        attachment_id: str,
        *,
        expiry: int | None = None,
    ) -> str:
        """Get a presigned download URL for an attachment.

        Args:
            case_id: The case UUID or short ID.
            attachment_id: The attachment UUID.
            expiry: Optional URL expiry time in seconds.

        Returns:
            Presigned download URL.
        """
        attachment = await self.get_attachment(case_id, attachment_id, expiry=expiry)
        if not isinstance(attachment, dict):
            raise ValueError("Unexpected attachment response type")
        download_url = attachment.get("download_url")
        if not isinstance(download_url, str) or not download_url:
            raise ValueError("Attachment response missing download_url")
        return download_url

    async def download_attachment(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
    ) -> types.CaseAttachmentDownloadData:
        """Download attachment content.

        Args:
            case_id: The case UUID or short ID.
            attachment_id: The attachment UUID.

        Returns:
            Attachment data with base64 content.
        """
        return await self._client.get(
            f"/cases/{case_id}/attachments/{attachment_id}/download"
        )

    async def delete_attachment(self, case_id: str | UUID, attachment_id: UUID) -> None:
        """Delete an attachment.

        Args:
            case_id: The case UUID or short ID.
            attachment_id: The attachment UUID.
        """
        await self._client.delete(f"/cases/{case_id}/attachments/{attachment_id}")

    # === Events === #

    async def list_events(self, case_id: str) -> types.CaseEventsWithUsers:
        """List events/activity for a case.

        Args:
            case_id: The case UUID or short ID.

        Returns:
            Case events with user info.
        """
        return await self._client.get(f"/cases/{case_id}/events")

    # === User Assignment === #

    async def assign_user(
        self,
        case_id: str,
        *,
        assignee_id: str,
    ) -> types.CaseRead:
        """Assign a user to a case by user ID.

        Args:
            case_id: The case UUID or short ID.
            assignee_id: The user UUID to assign.

        Returns:
            Updated case data.
        """
        return await self.update_case(case_id, assignee_id=assignee_id)

    async def assign_user_by_email(
        self,
        case_id: str,
        *,
        email: str,
    ) -> types.Case:
        """Assign a user to a case by email.

        Args:
            case_id: The case UUID or short ID.
            email: The user's email address.

        Returns:
            Updated case data (CaseDict format).
        """
        return await self._client.post(
            f"/cases/{case_id}/assign-by-email",
            json={"assignee_email": email},
        )

    # === Simple/UDF-compatible methods === #

    async def create_case_simple(
        self,
        *,
        summary: str,
        description: str,
        status: CaseStatus = "new",
        priority: CasePriority = "medium",
        severity: CaseSeverity = "medium",
        verdict: CaseVerdict | None | Unset = UNSET,
        assignee_id: str | None | Unset = UNSET,
        payload: dict[str, Any] | None | Unset = UNSET,
        tags: list[str] | None | Unset = UNSET,
        fields: dict[str, Any] | None | Unset = UNSET,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = UNSET,
        create_missing_tags: bool = False,
        parent_case_id: str | Unset = UNSET,
        case_type: str | Unset = UNSET,
    ) -> types.Case:
        """Create a new case and return simple dict format.

        This uses the UDF-compatible /cases/simple endpoint.

        Args:
            summary: Case summary/title.
            description: Case description.
            status: Case status.
            priority: Case priority.
            severity: Case severity.
            verdict: Case verdict. Omit or pass None for no verdict.
            assignee_id: User ID to assign the case to.
            payload: Additional JSON payload.
            tags: List of tag names or IDs to attach.
            fields: Custom field values.
            dropdown_values: Dropdown selections to set on the case.
            parent_case_id: UUID or short ID of a top-level case to create
                this case under as a sub-case.
            case_type: Name of the case type to create the case with.

        Returns:
            Created case data (CaseDict format).
        """
        data: dict[str, Any] = {
            "summary": summary,
            "description": description,
            "status": status,
            "priority": priority,
            "severity": severity,
        }
        if is_set(verdict):
            data["verdict"] = verdict
        if is_set(assignee_id):
            data["assignee_id"] = assignee_id
        if is_set(payload):
            data["payload"] = payload
        if is_set(tags):
            data["tags"] = tags
        if is_set(fields):
            data["fields"] = fields
        if is_set(dropdown_values):
            # Write payloads use `dropdown_values` because they represent persisted
            # per-case selections (definition/option IDs).
            data["dropdown_values"] = self._serialize_dropdown_values(dropdown_values)
        if is_set(case_type):
            data["case_type"] = case_type
        if create_missing_tags:
            data["create_missing_tags"] = create_missing_tags
        if is_set(parent_case_id):
            data["parent_case_id"] = parent_case_id

        return await self._client.post("/cases/simple", json=data)

    async def list_case_types(
        self,
        *,
        search: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """List the workspace's case types by name, as a cursor page."""
        params: dict[str, Any] = {"limit": limit}
        if search is not None:
            params["search"] = search
        if cursor is not None:
            params["cursor"] = cursor
        return await self._client.get("/case-types", params=params)

    async def get_case_type(
        self, name: str, *, version: int | None = None
    ) -> dict[str, Any]:
        """Get a case type version with the fields its cases can set."""
        params = {"version": version} if version is not None else {}
        return await self._client.get(f"/case-types/{name}", params=params)

    async def create_case_type(
        self,
        *,
        name: str,
        title: str,
        definition: dict[str, Any],
        description: str | None = None,
    ) -> dict[str, Any]:
        """Create a case type at version 1."""
        data: dict[str, Any] = {"name": name, "title": title, "definition": definition}
        if description is not None:
            data["description"] = description
        return await self._client.post("/case-types", json=data)

    async def update_case_type(
        self,
        name: str,
        *,
        title: str | None = None,
        description: str | None = None,
        definition: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update a case type; a changed definition becomes a new version."""
        data: dict[str, Any] = {}
        if title is not None:
            data["title"] = title
        if description is not None:
            data["description"] = description
        if definition is not None:
            data["definition"] = definition
        return await self._client.patch(f"/case-types/{name}", json=data)

    async def preview_case_type(
        self,
        *,
        name: str | None = None,
        version: int | None = None,
        definition: dict[str, Any] | None = None,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        """Render a saved case type or an unsaved definition without saving."""
        data: dict[str, Any] = {}
        if name is not None:
            data["name"] = name
        if version is not None:
            data["version"] = version
        if definition is not None:
            data["definition"] = definition
        if case_id is not None:
            data["case_id"] = case_id
        return await self._client.post("/case-types/previews", json=data)

    async def batch_set_parent(
        self, *, case_ids: list[str], parent_case_id: str
    ) -> types.CaseBatchResponse:
        """Group cases as sub-cases of a top-level parent case.

        Args:
            case_ids: UUIDs or short IDs of the cases to group (max 1000).
            parent_case_id: UUID or short ID of the top-level parent case.

        Returns:
            Per-case results and aggregate counts.
        """
        return await self._client.post(
            "/cases/batch-set-parent",
            json={"case_ids": case_ids, "parent_case_id": parent_case_id},
        )

    async def batch_clear_parent(
        self, *, case_ids: list[str]
    ) -> types.CaseBatchResponse:
        """Remove cases from their parent case, returning them to the top level.

        Args:
            case_ids: UUIDs or short IDs of the sub-cases to ungroup (max 1000).

        Returns:
            Per-case results and aggregate counts.
        """
        return await self._client.post(
            "/cases/batch-clear-parent", json={"case_ids": case_ids}
        )

    async def update_case_simple(
        self,
        case_id: str,
        *,
        summary: str | Unset = UNSET,
        description: str | None | Unset = UNSET,
        status: CaseStatus | Unset = UNSET,
        priority: CasePriority | Unset = UNSET,
        severity: CaseSeverity | Unset = UNSET,
        verdict: CaseVerdict | None | Unset = UNSET,
        assignee_id: str | None | Unset = UNSET,
        payload: dict[str, Any] | None | Unset = UNSET,
        fields: dict[str, Any] | None | Unset = UNSET,
        tags: list[str] | None | Unset = UNSET,
        dropdown_values: list[types.CaseDropdownValueInput] | None | Unset = UNSET,
        append_description: bool = False,
        create_missing_tags: bool = False,
    ) -> types.Case:
        """Update a case and return simple dict format.

        This uses the UDF-compatible /cases/{case_id}/simple endpoint.

        Args:
            case_id: The case UUID or short ID.
            summary: New summary.
            description: New description. Pass None to clear.
            status: New status.
            priority: New priority.
            severity: New severity.
            verdict: New verdict. Pass None to clear.
            assignee_id: New assignee user ID. Pass None to unassign.
            payload: New payload (merged with existing). Pass None to clear.
            fields: Custom field values to update.
            tags: List of tag IDs or refs to set (replaces existing).
            dropdown_values: Dropdown selections to set or clear.
            append_description: If True, append description to existing.

        Returns:
            Updated case data (CaseDict format).
        """
        data: dict[str, Any] = {}
        if is_set(summary):
            data["summary"] = summary
        if is_set(description):
            data["description"] = description
        if is_set(status):
            data["status"] = status
        if is_set(priority):
            data["priority"] = priority
        if is_set(severity):
            data["severity"] = severity
        if is_set(verdict):
            data["verdict"] = verdict
        if is_set(assignee_id):
            data["assignee_id"] = assignee_id
        if is_set(payload):
            data["payload"] = payload
        if is_set(fields):
            data["fields"] = fields
        if is_set(tags):
            data["tags"] = tags
        if is_set(dropdown_values):
            # Keep write/update naming aligned with API body schemas:
            # `CaseCreate.dropdown_values` and `CaseUpdate.dropdown_values`.
            data["dropdown_values"] = self._serialize_dropdown_values(dropdown_values)
        if append_description:
            data["append_description"] = append_description
        if create_missing_tags:
            data["create_missing_tags"] = create_missing_tags

        return await self._client.patch(f"/cases/{case_id}/simple", json=data)

    async def create_comment_simple(
        self,
        case_id: str,
        *,
        content: str,
        parent_id: str | Unset = UNSET,
        workflow_id: str | Unset = UNSET,
    ) -> types.CaseComment:
        """Create a comment on a case and return simple dict format.

        This uses the UDF-compatible /cases/{case_id}/comments/simple endpoint.

        Args:
            case_id: The case UUID or short ID.
            content: Comment content.
            parent_id: Parent comment ID for replies.
            workflow_id: Selected workflow ID for workflow-backed comments.

        Returns:
            Created comment data (CaseCommentDict format).
        """
        data: dict[str, Any] = {"content": content}
        if is_set(parent_id):
            data["parent_id"] = parent_id
        if is_set(workflow_id):
            data["workflow_id"] = workflow_id
        return await self._client.post(
            f"/cases/{case_id}/comments/simple",
            json=data,
        )

    async def update_comment_simple(
        self,
        comment_id: str,
        *,
        content: str,
    ) -> types.CaseComment:
        """Update a comment and return simple dict format.

        This uses the UDF-compatible /comments/{comment_id}/simple endpoint.

        Args:
            comment_id: The comment UUID.
            content: New content.

        Returns:
            Updated comment data (CaseCommentDict format).
        """
        return await self._client.patch(
            f"/comments/{comment_id}/simple",
            json={"content": content},
        )

    async def assign_user_simple(
        self,
        case_id: str,
        *,
        assignee_id: str,
    ) -> types.Case:
        """Assign a user to a case by user ID.

        This uses the UDF-compatible /cases/{case_id}/assign endpoint.

        Args:
            case_id: The case UUID or short ID.
            assignee_id: The user UUID to assign.

        Returns:
            Updated case data (CaseDict format).
        """
        return await self._client.post(
            f"/cases/{case_id}/assign",
            params={"assignee_id": assignee_id},
        )

    async def get_attachment_metadata(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
    ) -> types.CaseAttachmentRead:
        """Get attachment metadata without download URL.

        Args:
            case_id: The case UUID or short ID.
            attachment_id: The attachment UUID.

        Returns:
            Attachment metadata.
        """
        return await self._client.get(
            f"/cases/{case_id}/attachments/{attachment_id}/metadata"
        )

    async def get_attachment_presigned_url(
        self,
        case_id: str | UUID,
        attachment_id: UUID,
        *,
        expiry: int | None = None,
    ) -> str:
        """Get a presigned download URL for an attachment.

        Args:
            case_id: The case UUID or short ID.
            attachment_id: The attachment UUID.
            expiry: Optional URL expiry time in seconds.

        Returns:
            Presigned download URL.
        """
        params = {"expiry": expiry} if expiry is not None else None
        return await self._client.get(
            f"/cases/{case_id}/attachments/{attachment_id}/url",
            params=params,
        )

    # === Case Metrics (Enterprise) === #

    async def get_case_metrics(
        self,
        case_ids: list[str],
    ) -> list[types.CaseDurationMetric]:
        """Get case metrics as time-series for the provided case IDs.

        Args:
            case_ids: List of case UUIDs.

        Returns:
            List of time-series metrics.
        """
        return await self._client.post(
            "/cases/metrics",
            json={"case_ids": case_ids},
        )

    # === Case Tasks (Enterprise) === #

    async def create_task(
        self,
        case_id: str,
        *,
        title: str,
        description: str | None | Unset = UNSET,
        priority: str = "unknown",
        status: str = "todo",
        assignee_id: str | None | Unset = UNSET,
        workflow_id: str | None | Unset = UNSET,
        default_trigger_values: dict[str, Any] | None | Unset = UNSET,
    ) -> types.CaseTaskRead:
        """Create a new task for a case.

        Args:
            case_id: The case UUID or short ID.
            title: Task title.
            description: Task description.
            priority: Task priority (unknown, low, medium, high, critical).
            status: Task status (todo, in_progress, blocked, completed).
            assignee_id: User ID to assign the task to.
            workflow_id: Associated workflow ID.
            default_trigger_values: Default trigger values for the task.

        Returns:
            Created task data.
        """
        data: dict[str, Any] = {
            "title": title,
            "priority": priority,
            "status": status,
        }
        if is_set(description):
            data["description"] = description
        if is_set(assignee_id):
            data["assignee_id"] = assignee_id
        if is_set(workflow_id):
            data["workflow_id"] = workflow_id
        if is_set(default_trigger_values):
            data["default_trigger_values"] = default_trigger_values

        return await self._client.post(f"/cases/{case_id}/tasks", json=data)

    async def get_task(self, task_id: str) -> types.CaseTaskRead:
        """Get a specific case task by ID.

        Args:
            task_id: The task UUID.

        Returns:
            Task data.
        """
        return await self._client.get(f"/cases/tasks/{task_id}")

    async def list_tasks(self, case_id: str) -> list[types.CaseTaskRead]:
        """List all tasks for a case.

        Args:
            case_id: The case UUID or short ID.

        Returns:
            List of tasks.
        """
        return await self._client.get(f"/cases/{case_id}/tasks")

    async def update_task(
        self,
        task_id: str,
        *,
        title: str | Unset = UNSET,
        description: str | None | Unset = UNSET,
        priority: str | Unset = UNSET,
        status: str | Unset = UNSET,
        assignee_id: str | None | Unset = UNSET,
        workflow_id: str | None | Unset = UNSET,
        default_trigger_values: dict[str, Any] | None | Unset = UNSET,
    ) -> types.CaseTaskRead:
        """Update an existing case task.

        Args:
            task_id: The task UUID.
            title: Updated title.
            description: Updated description. Pass None to clear.
            priority: Updated priority.
            status: Updated status.
            assignee_id: Updated assignee ID. Pass None to unassign.
            workflow_id: Updated workflow ID. Pass None to clear.
            default_trigger_values: Updated default trigger values. Pass None to clear.

        Returns:
            Updated task data.
        """
        data: dict[str, Any] = {}
        if is_set(title):
            data["title"] = title
        if is_set(description):
            data["description"] = description
        if is_set(priority):
            data["priority"] = priority
        if is_set(status):
            data["status"] = status
        if is_set(assignee_id):
            data["assignee_id"] = assignee_id
        if is_set(workflow_id):
            data["workflow_id"] = workflow_id
        if is_set(default_trigger_values):
            data["default_trigger_values"] = default_trigger_values

        return await self._client.patch(f"/cases/tasks/{task_id}", json=data)

    async def run_task(
        self,
        case_id: str,
        task_id: str,
        *,
        inputs: dict[str, Any] | None | Unset = UNSET,
    ) -> types.CaseTaskRunRead:
        """Run the workflow linked to a case task.

        Args:
            case_id: The case UUID or short ID.
            task_id: The task UUID.
            inputs: Trigger inputs that override the task's default trigger values.

        Returns:
            The started workflow run.
        """
        data: dict[str, Any] = {}
        if is_set(inputs):
            data["inputs"] = inputs
        return await self._client.post(
            f"/cases/{case_id}/tasks/{task_id}/run", json=data
        )

    async def delete_task(self, task_id: str) -> None:
        """Delete a case task.

        Args:
            task_id: The task UUID.
        """
        await self._client.delete(f"/cases/tasks/{task_id}")

    async def list_case_rows(
        self,
        case_id: str,
        *,
        limit: int = 20,
        cursor: str | Unset = UNSET,
        reverse: bool | Unset = UNSET,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if is_set(cursor):
            params["cursor"] = cursor
        if is_set(reverse):
            params["reverse"] = reverse
        return await self._client.get(f"/cases/{case_id}/rows", params=params)

    async def list_linked_cases(
        self,
        table_id: str,
        row_id: str,
        *,
        limit: int = 20,
        cursor: str | Unset = UNSET,
        reverse: bool | Unset = UNSET,
        order_by: str | Unset = UNSET,
        sort: Literal["asc", "desc"] | Unset = UNSET,
        exclude_case_id: str | Unset = UNSET,
    ) -> types.CaseListResponse:
        """List the cases that link a table row.

        Args:
            table_id: Table ID.
            row_id: Row ID.
            limit: Maximum items per page.
            cursor: Pagination cursor.
            reverse: Reverse pagination direction.
            order_by: Case column to order by.
            sort: Sort direction.
            exclude_case_id: Case ID or short ID to leave out of the results.

        Returns:
            Paginated list of cases with cursor metadata.
        """
        params: dict[str, Any] = {"limit": limit}
        if is_set(cursor):
            params["cursor"] = cursor
        if is_set(reverse):
            params["reverse"] = reverse
        if is_set(order_by):
            params["order_by"] = order_by
        if is_set(sort):
            params["sort"] = sort
        if is_set(exclude_case_id):
            params["exclude_case_id"] = exclude_case_id
        return await self._client.get(
            f"/tables/{table_id}/rows/{row_id}/cases", params=params
        )

    async def link_case_row(
        self, case_id: str, *, table_id: str, row_id: str
    ) -> types.CaseTableRowRead:
        return await self._client.post(
            f"/cases/{case_id}/rows",
            json={"table_id": table_id, "row_id": row_id},
        )

    async def unlink_case_row(
        self, case_id: str, *, table_id: str, row_id: str
    ) -> None:
        await self._client.delete(f"/cases/{case_id}/rows/{table_id}/{row_id}")

    async def insert_case_row(
        self, case_id: str, *, table_id: str, row: dict[str, Any]
    ) -> types.CaseTableRowRead:
        return await self._client.post(
            f"/cases/{case_id}/rows/insert",
            json={"table_id": table_id, "row": {"data": row}},
        )
