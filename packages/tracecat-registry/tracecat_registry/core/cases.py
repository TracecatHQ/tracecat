import base64
from datetime import datetime
import posixpath
from typing import Annotated, Any, Literal
from urllib.parse import unquote, urlsplit
from uuid import UUID

import httpx
from typing_extensions import Doc

from tracecat_registry import config, ctx, registry, types
from tracecat_registry.sdk.exceptions import (
    TracecatValidationError,
)
from tracecat_registry.sdk.types import UNSET


PriorityType = Literal[
    "unknown",
    "low",
    "medium",
    "high",
    "critical",
    "other",
]

SeverityType = Literal[
    "unknown",
    "informational",
    "low",
    "medium",
    "high",
    "critical",
    "fatal",
    "other",
]

VerdictType = Literal[
    "unknown",
    "false_positive",
    "true_positive",
    "disregard",
    "suspicious",
    "benign",
    "test",
]

StatusType = Literal[
    "unknown",
    "new",
    "in_progress",
    "on_hold",
    "resolved",
    "closed",
    "other",
]


def _as_list_filter[T](value: T | list[T]) -> list[T]:
    return value if isinstance(value, list) else [value]


@registry.register(
    default_title="Aggregate cases",
    display_group="Cases",
    description=(
        "Filter, group, and summarize workspace cases. Returns groups and a "
        "truncated flag indicating whether more groups exist than the requested limit."
    ),
    namespace="core.cases",
)
async def aggregate_cases(
    group_by: Annotated[
        list[str | dict[str, Any]],
        Doc(
            "Choose how to split cases into groups. Use up to 3 fields, or `[]` for one "
            "total across all matching cases.\n"
            "\n"
            "Supply a field name such as `priority`, or an object with `field` and "
            "optional `bucket`, `timezone`, and `alias`. For example: ['priority', "
            "{'field': 'created_at', 'bucket': 'day'}]. An alias names the field in the "
            "result; it defaults to the field name. Output names must be unique and at "
            "most 63 UTF-8 bytes.\n"
            "\n"
            "Fields you can group by:\n"
            "\n"
            "- Built-in fields: `status`, `priority`, `severity`, `verdict`, and "
            "`assignee_id` (a user UUID).\n"
            "- Custom fields: `fields.region`, replacing `region` with a defined field name. URL "
            "fields use the URL, not the display label. LONG_TEXT fields work as text. "
            "Other JSONB fields and MULTI_SELECT fields are unsupported.\n"
            "- Dates and times: `created_at`, `updated_at`, and custom date/time fields. "
            "These require a `bucket`: `hour`, `day`, `week`, or `month`. Weeks start on "
            "Monday.\n"
            "\n"
            "Date and time settings:\n"
            "\n"
            "- Timestamps accept an IANA timezone name, such as `America/New_York`. The "
            "default is `UTC`; results always contain UTC timestamps.\n"
            "- DATE fields return `YYYY-MM-DD`. They do not accept a timezone, and even "
            "an `hour` bucket retains only date precision.\n"
            "\n"
            "How group values appear in results:\n"
            "\n"
            "- Missing values share one `null` group, including cases with no saved "
            "custom fields.\n"
            "- TEXT and SELECT values use only the first 256 characters. Values with the "
            "same prefix merge into one group.\n"
            "- NUMERIC values appear as exact decimal strings.\n"
            "\n"
            "If your server supports tag and dropdown aggregation:\n"
            "\n"
            "- Use `dropdowns.category` to group by option reference; replace `category` with your dropdown reference. This requires case "
            "add-ons. Missing or deleted options share the `null` group.\n"
            "- Use `tags` to group by tag reference. A case belongs to every tag group "
            "that applies to it; untagged cases share the `null` group. Adding the group "
            "counts can therefore count a case more than once."
        ),
    ],
    filters: Annotated[
        dict[str, Any] | None,
        Doc(
            "Choose which cases to include before grouping. Omit this input to include "
            "all cases.\n"
            "\n"
            "Write one condition as {field, op, value}. For example: {'field': 'status', "
            "'op': 'in', 'value': ['new', 'in_progress']}. Combine conditions with "
            "{'and': [...]}, {'or': [...]}, or {'not': {...}}.\n"
            "\n"
            "Choose an operator supported by the field type:\n"
            "\n"
            "- Equality: `eq` (equals), `ne` (does not equal).\n"
            "- Lists: `in` (matches any listed value), `not_in` (matches none). Supply a "
            "list as `value`.\n"
            "- Ranges: `gt`, `gte`, `lt`, `lte` (greater than, at least, less than, at "
            "most).\n"
            "- Text: `contains`, `starts_with`. Both ignore case and match literal text.\n"
            "- Missing values: `is_null`. Omit `value`; custom fields also match cases "
            "with no saved field row.\n"
            "\n"
            "You can filter on grouping fields, plus `summary`, `description`, and "
            "`case_number`. You cannot filter on `short_id` or `payload`. Use strings for "
            "exact decimals and ISO-formatted dates or timestamps.\n"
            "\n"
            "Built-in values must be lowercase:\n"
            "\n"
            "- Status: `unknown`, `new`, `in_progress`, `on_hold`, `resolved`, `closed`, "
            "`other`. Status does not support range comparisons.\n"
            "- Priority, from lowest to highest: `low`, `medium`, `high`, `critical`.\n"
            "- Severity, from lowest to highest: `informational`, `low`, `medium`, "
            "`high`, `critical`, `fatal`.\n"
            "- Verdict: `unknown`, `false_positive`, `true_positive`, `disregard`, "
            "`suspicious`, `benign`, `test`. Verdict does not support range "
            "comparisons; use `is_null` for cases without a verdict.\n"
            "- Priority and severity also accept `unknown` and `other` for equality or "
            "list matching. These values never match a range and cannot be range "
            "boundaries.\n"
            "\n"
            "Special cases and limits:\n"
            "\n"
            "- `ne` and `not_in` exclude missing values. An empty `not_in` list matches "
            "all cases; an empty `in` list matches none.\n"
            "- Where tag aggregation is supported, `tags` accepts `contains` (one tag "
            "reference), `in` (any listed reference), or `is_null` (untagged).\n"
            "- Filters allow up to 4 levels of nesting, 50 conditions, and 1000 total "
            "values. The server validates the request when the action runs."
        ),
    ] = None,
    aggs: Annotated[
        list[dict[str, Any]] | None,
        Doc(
            "Choose what to calculate for each group. Omit this input to count cases. "
            "Supply up to 8 calculations; an empty list is invalid.\n"
            "\n"
            "Each calculation is an object with `function`, optional `field`, and "
            "optional `alias`. For example: [{'function': 'sum', 'field': "
            "'fields.amount', 'alias': 'total'}].\n"
            "\n"
            "Available calculations:\n"
            "\n"
            "- `count`: Count cases when you omit `field`, or count non-null values when "
            "you supply it.\n"
            "- `count_distinct`: Count different non-null values.\n"
            "- `sum`, `mean`, `median`: Calculate the total, average, or middle value.\n"
            "- `min`, `max`: Return the smallest or largest value.\n"
            "\n"
            "Every function except `count` requires a field. Numeric custom fields "
            "support all functions. Text and date/time fields support `count`, "
            "`count_distinct`, `min`, and `max`. BOOLEAN and SELECT fields support only "
            "`count` and `count_distinct`.\n"
            "\n"
            "Naming and number formats:\n"
            "\n"
            "- Use `alias` to name a result, such as `total`. Otherwise the name is "
            "`count` or `function_field`, using the final part of the field name. All "
            "output names must be unique and at most 63 UTF-8 bytes.\n"
            "- Counts are integers. INTEGER/NUMERIC sums, all means and medians, and "
            "NUMERIC min/max use floating-point numbers and can lose precision. NUMERIC "
            "grouping values remain exact decimal strings.\n"
            "\n"
            "When grouping by tags, counts and `min_count` count each case once within "
            "each group. You cannot use `sum`, `mean`, or `median` with tag grouping."
        ),
    ] = None,
    limit: Annotated[
        int | None,
        Doc(
            "Set the maximum number of groups to return. Use at least 1, up to your "
            "server's configured maximum (normally 1000). Omit this input to use the "
            "server default (normally 100).\n"
            "\n"
            "If more groups exist, the result sets `truncated` to `true`. There is no "
            "next-page cursor."
        ),
    ] = None,
    min_count: Annotated[
        int | None, Doc("Only return groups with at least this many cases (minimum 1).")
    ] = None,
    order_by: Annotated[
        str | None,
        Doc(
            "Choose a group or calculation output name to sort by, including any alias "
            "you set.\n"
            "\n"
            "If omitted, results sort by the first date/time bucket, or by the first "
            "calculation when there is no date/time bucket."
        ),
    ] = None,
    sort: Annotated[
        Literal["asc", "desc"] | None,
        Doc(
            "Use `asc` for ascending order or `desc` for descending order.\n"
            "\n"
            "If omitted, the direction is `asc` when the action automatically sorts by a "
            "date/time bucket. Otherwise it is `desc`, including when you set `order_by` "
            "yourself. Missing values sort last; group values break ties."
        ),
    ] = None,
) -> types.AggregateResponse:
    # Recursive query models cannot be mirrored by action schemas. Keep the
    # specification as plain JSON and let the server validate it. Omitting limit
    # lets the server apply its configured default and maximum.
    spec: dict[str, Any] = {
        "group_by": group_by,
        "filters": filters,
        "aggs": aggs,
        "min_count": min_count,
        "order_by": order_by,
        "sort": sort,
    }
    if limit is not None:
        spec["limit"] = limit
    return await ctx.cases.aio.aggregate_cases(spec=spec)


@registry.register(
    default_title="Create case",
    display_group="Cases",
    description="Create a new case.",
    namespace="core.cases",
)
async def create_case(
    summary: Annotated[
        str,
        Doc("The summary of the case."),
    ],
    description: Annotated[
        str,
        Doc("The description of the case."),
    ],
    priority: Annotated[
        PriorityType,
        Doc("The priority of the case."),
    ] = "unknown",
    severity: Annotated[
        SeverityType,
        Doc("The severity of the case."),
    ] = "unknown",
    status: Annotated[
        StatusType,
        Doc("The status of the case."),
    ] = "unknown",
    verdict: Annotated[
        VerdictType | None,
        Doc("The verdict of the case. Leave unset for no verdict."),
    ] = None,
    fields: Annotated[
        dict[str, Any] | None,
        Doc("Custom fields for the case."),
    ] = None,
    payload: Annotated[
        dict[str, Any] | None,
        Doc("Payload for the case."),
    ] = None,
    dropdown_values: Annotated[
        list[types.CaseDropdownValueInput] | None,
        Doc(
            "Dropdown selections to set on the case. "
            "Each item must include either definition_id or definition_ref, and either option_id or option_ref (or null to clear)."
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        Doc("List of tag identifiers (IDs or refs) to add to the case."),
    ] = None,
    create_missing_tags: Annotated[
        bool,
        Doc("If true, create any tags that do not already exist."),
    ] = False,
    parent_case_id: Annotated[
        str | None,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of a top-level case to create "
            "this case under as a sub-case."
        ),
    ] = None,
    case_type: Annotated[
        str | None,
        Doc(
            "Name of the case type to create the case with. The case gets the "
            "type's latest version and keeps it: only the type's fields can be "
            "set and its tasks come from the type. Leave unset for the default "
            "type."
        ),
    ] = None,
) -> types.Case:
    params: dict[str, Any] = {}
    if case_type is not None:
        params["case_type"] = case_type
    if summary is not None:
        params["summary"] = summary
    if description is not None:
        params["description"] = description
    if priority is not None:
        params["priority"] = priority
    if severity is not None:
        params["severity"] = severity
    if status is not None:
        params["status"] = status
    if verdict is not None:
        params["verdict"] = verdict
    if fields is not None:
        params["fields"] = fields
    if payload is not None:
        params["payload"] = payload
    if dropdown_values is not None:
        params["dropdown_values"] = dropdown_values
    if tags is not None:
        params["tags"] = tags
    if create_missing_tags:
        params["create_missing_tags"] = create_missing_tags
    if parent_case_id is not None:
        params["parent_case_id"] = parent_case_id
    return await ctx.cases.aio.create_case_simple(**params)


@registry.register(
    default_title="Update case",
    display_group="Cases",
    description="Update an existing case.",
    namespace="core.cases",
)
async def update_case(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to update."),
    ],
    summary: Annotated[
        str | None,
        Doc("The updated summary of the case."),
    ] = None,
    description: Annotated[
        str | None,
        Doc("The updated description of the case."),
    ] = None,
    priority: Annotated[
        PriorityType | None,
        Doc("The updated priority of the case."),
    ] = None,
    severity: Annotated[
        SeverityType | None,
        Doc("The updated severity of the case."),
    ] = None,
    status: Annotated[
        StatusType | None,
        Doc("The updated status of the case."),
    ] = None,
    verdict: Annotated[
        VerdictType | Literal["none"] | None,
        Doc('The updated verdict of the case. Use "none" to clear the verdict.'),
    ] = None,
    fields: Annotated[
        dict[str, Any] | None,
        Doc("Updated custom fields for the case."),
    ] = None,
    payload: Annotated[
        dict[str, Any] | None,
        Doc("Updated payload for the case."),
    ] = None,
    dropdown_values: Annotated[
        list[types.CaseDropdownValueInput] | None,
        Doc(
            "Dropdown selections to set or clear. "
            "Each item must include either definition_id or definition_ref, and either option_id or option_ref (or null to clear)."
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        Doc(
            "List of tag identifiers (IDs or refs) to set on the case. This will replace all existing tags."
        ),
    ] = None,
    create_missing_tags: Annotated[
        bool,
        Doc("If true, create any tags that do not already exist."),
    ] = False,
    append: Annotated[
        bool,
        Doc(
            "If true, append the provided description to the existing description when it is not empty."
        ),
    ] = False,
) -> types.Case:
    client_params: dict[str, Any] = {}
    if summary is not None:
        client_params["summary"] = summary
    if description is not None:
        client_params["description"] = description
    if priority is not None:
        client_params["priority"] = priority
    if severity is not None:
        client_params["severity"] = severity
    if status is not None:
        client_params["status"] = status
    if verdict is not None:
        client_params["verdict"] = None if verdict == "none" else verdict
    if fields is not None:
        # Empty dict or None means fields are not updated
        # You must explicitly set fields to None to remove their values
        # If we don't pass fields, the service will not try to update the fields
        client_params["fields"] = fields
    if payload is not None:
        client_params["payload"] = payload
    if dropdown_values is not None:
        client_params["dropdown_values"] = dropdown_values
    if tags is not None:
        client_params["tags"] = tags
    if create_missing_tags:
        client_params["create_missing_tags"] = create_missing_tags
    if append and description is not None:
        client_params["append_description"] = True
    return await ctx.cases.aio.update_case_simple(case_id, **client_params)


@registry.register(
    default_title="Create case comment",
    display_group="Cases",
    description="Add a comment to an existing case.",
    namespace="core.cases",
)
async def create_comment(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to comment on."),
    ],
    content: Annotated[
        str,
        Doc("The comment content."),
    ],
    parent_id: Annotated[
        str | None,
        Doc("The ID of the parent comment if this is a reply."),
    ] = None,
    workflow_id: Annotated[
        str | None,
        Doc("The ID of the workflow to run when the comment is created."),
    ] = None,
) -> types.CaseComment:
    params: dict[str, Any] = {"content": content}
    if parent_id is not None:
        params["parent_id"] = parent_id
    if workflow_id is not None:
        params["workflow_id"] = workflow_id
    return await ctx.cases.aio.create_comment_simple(case_id, **params)


@registry.register(
    default_title="Reply to comment",
    display_group="Cases",
    description="Reply to a top-level case comment.",
    namespace="core.cases",
)
async def reply_to_comment(
    case_id: Annotated[
        str,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of the case containing the parent comment."
        ),
    ],
    parent_comment_id: Annotated[
        str,
        Doc("The ID of the top-level comment to reply to."),
    ],
    content: Annotated[
        str,
        Doc("The reply content."),
    ],
) -> types.CaseComment:
    return await ctx.cases.aio.reply_to_comment(
        case_id,
        parent_comment_id=parent_comment_id,
        content=content,
    )


@registry.register(
    default_title="Update case comment",
    display_group="Cases",
    description="Update an existing case comment.",
    namespace="core.cases",
)
async def update_comment(
    comment_id: Annotated[
        str,
        Doc("The ID of the comment to update."),
    ],
    content: Annotated[
        str,
        Doc("The updated comment content."),
    ],
) -> types.CaseComment:
    return await ctx.cases.aio.update_comment_simple(
        comment_id,
        content=content,
    )


@registry.register(
    default_title="Delete case comment",
    display_group="Cases",
    description=(
        "Delete a case comment. Workspace admins and workflows can delete any "
        "comment, not just their own."
    ),
    namespace="core.cases",
)
async def delete_comment(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case containing the comment."),
    ],
    comment_id: Annotated[
        str,
        Doc("The ID of the comment to delete."),
    ],
) -> None:
    """Delete a case comment.

    The comment is soft-deleted: hidden from the thread but kept as a case event.
    """
    await ctx.cases.aio.delete_comment(case_id, comment_id)


@registry.register(
    default_title="Get case",
    display_group="Cases",
    description="Get details of a specific case by ID.",
    namespace="core.cases",
)
async def get_case(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to retrieve."),
    ],
) -> types.CaseRead:
    return await ctx.cases.aio.get_case(case_id)


@registry.register(
    default_title="Get linked case rows",
    display_group="Cases",
    description="Get linked rows for a specific case by ID.",
    namespace="core.cases",
)
async def get_linked_case_rows(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to retrieve."),
    ],
) -> list[types.CaseTableRowRead]:
    case = await ctx.cases.aio.get_case(case_id, include_rows=True)
    return case["rows"]


@registry.register(
    default_title="List cases by row",
    display_group="Cases",
    description="List the cases that link a table row.",
    namespace="core.cases",
)
async def list_cases_by_row(
    table_id: Annotated[
        str,
        Doc("The ID of the table that contains the row."),
    ],
    row_id: Annotated[
        str,
        Doc("The ID of the linked row."),
    ],
    exclude_case_id: Annotated[
        str | None,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of a case to leave out, "
            "usually the current case."
        ),
    ] = None,
    limit: Annotated[
        int,
        Doc("Maximum number of cases to return."),
    ] = 100,
    cursor: Annotated[
        str | None,
        Doc("Pagination cursor used to fetch a specific page when paginate=true."),
    ] = None,
    order_by: Annotated[
        Literal[
            "created_at",
            "updated_at",
            "priority",
            "severity",
            "verdict",
            "status",
            "tasks",
            "assignee",
            "tags",
        ]
        | None,
        Doc(
            "The field to order by. Assignee uses lowercase email; tags uses the first normalized tag alphabetically. Missing values sort last."
        ),
    ] = None,
    sort: Annotated[
        Literal["asc", "desc"] | None,
        Doc("The direction to order the cases by."),
    ] = None,
    paginate: Annotated[
        bool,
        Doc("If true, return cursor pagination metadata along with items."),
    ] = False,
) -> list[types.CaseReadMinimal] | types.CaseListResponse:
    if limit > config.TRACECAT__LIMIT_CURSOR_MAX:
        raise TracecatValidationError(
            detail=f"Limit cannot be greater than {config.TRACECAT__LIMIT_CURSOR_MAX}"
        )

    params: dict[str, Any] = {"limit": limit}
    if paginate and cursor is not None:
        params["cursor"] = cursor
    if order_by is not None:
        params["order_by"] = order_by
    if sort is not None:
        params["sort"] = sort
    if exclude_case_id is not None:
        params["exclude_case_id"] = exclude_case_id
    response = await ctx.cases.aio.list_linked_cases(table_id, row_id, **params)
    if paginate:
        return response
    return response["items"]


@registry.register(
    default_title="List cases",
    display_group="Cases",
    description="List all cases.",
    namespace="core.cases",
)
async def list_cases(
    limit: Annotated[
        int,
        Doc("Maximum number of cases to return."),
    ] = 100,
    cursor: Annotated[
        str | None,
        Doc("Pagination cursor used to fetch a specific page when paginate=true."),
    ] = None,
    reverse: Annotated[
        bool,
        Doc("Reverse pagination direction when paginate=true."),
    ] = False,
    order_by: Annotated[
        Literal[
            "created_at",
            "updated_at",
            "priority",
            "severity",
            "verdict",
            "status",
            "tasks",
            "assignee",
            "tags",
        ]
        | None,
        Doc(
            "The field to order by. Assignee uses lowercase email; tags uses the first normalized tag alphabetically. Missing values sort last."
        ),
    ] = None,
    sort: Annotated[
        Literal["asc", "desc"] | None,
        Doc("The direction to order the cases by."),
    ] = None,
    paginate: Annotated[
        bool,
        Doc("If true, return cursor pagination metadata along with items."),
    ] = False,
    include_payload: Annotated[
        bool,
        Doc(
            "Return the full payload when both payload selectors are omitted or empty."
        ),
    ] = False,
    payload_fields: Annotated[
        list[str] | None,
        Doc(
            "Return only these top-level payload keys, e.g. ['alert_id', 'score']. "
            "Automatically includes the subset regardless of include_payload. "
            "Dots are literal; selected objects are returned whole. Missing keys "
            "are omitted and null values preserved. An empty list acts as omitted; "
            "an empty string selects the literal empty key."
        ),
    ] = None,
    payload_paths: Annotated[
        list[list[str]] | None,
        Doc(
            "Up to 100 nested object paths, e.g. [['alert', 'source', 'ip']]. Each path "
            "contains 1 to 32 literal keys. Preserves nesting and combines with "
            "payload_fields, including the subset automatically. Selected parents "
            "include their whole value; missing paths are omitted and nulls preserved. "
            "Arrays are selected whole, without index traversal. An empty list is omitted."
        ),
    ] = None,
) -> list[types.CaseReadMinimal] | types.CaseListResponse:
    if limit > config.TRACECAT__LIMIT_CURSOR_MAX:
        raise TracecatValidationError(
            detail=f"Limit cannot be greater than {config.TRACECAT__LIMIT_CURSOR_MAX}"
        )

    params: dict[str, Any] = {"limit": limit}
    if paginate and cursor is not None:
        params["cursor"] = cursor
    if paginate and reverse:
        params["reverse"] = reverse
    if order_by is not None:
        params["order_by"] = order_by
    if sort is not None:
        params["sort"] = sort
    if include_payload:
        params["include_payload"] = include_payload
    if payload_fields:
        params["payload_fields"] = payload_fields
    if payload_paths:
        params["payload_paths"] = payload_paths
    response = await ctx.cases.aio.list_cases(**params)
    if paginate:
        return response
    return response["items"]


@registry.register(
    default_title="Search cases",
    display_group="Cases",
    description="Search cases based on various criteria.",
    namespace="core.cases",
)
async def search_cases(
    view_id: Annotated[
        str | None,
        Doc(
            "Run a saved case view (its UUID) or the built-in assigned_to_me view. "
            "The view replaces the matching criteria: `filters` is ANDed with it and "
            "other matching inputs are rejected. Pass order_by to replace the view's "
            "saved order; without it the view's order applies and sort only sets the "
            "direction. Paging and result options still apply. A workflow has no "
            "signed-in user, so it can run shared views only, and views that use "
            "'me', such as assigned_to_me, fail there."
        ),
    ] = None,
    search_term: Annotated[
        str | None,
        Doc("Text to search for in case summary and description."),
    ] = None,
    search_mode: Annotated[
        Literal["full_text", "literal"] | None,
        Doc(
            "Explicit words/phrases or escaped substring. Omitted preserves legacy matching."
        ),
    ] = None,
    search_columns: Annotated[
        list[Literal["summary", "description"]] | None,
        Doc(
            "Search selected text fields; requires an explicit search_mode. Omitted searches both."
        ),
    ] = None,
    status: Annotated[
        StatusType | list[StatusType] | None,
        Doc("Filter by case status."),
    ] = None,
    priority: Annotated[
        PriorityType | list[PriorityType] | None,
        Doc("Filter by case priority."),
    ] = None,
    severity: Annotated[
        SeverityType | list[SeverityType] | None,
        Doc("Filter by case severity."),
    ] = None,
    tags: Annotated[
        list[str] | None,
        Doc("Filter by tag IDs or refs. Matches cases with any of the given tags."),
    ] = None,
    assignee_id: Annotated[
        str | list[str] | None,
        Doc("Filter by assignee ID or 'unassigned'."),
    ] = None,
    dropdown: Annotated[
        list[str] | None,
        Doc("Filter by dropdown values in definition_ref:option_ref format."),
    ] = None,
    start_time: Annotated[
        datetime | str | None,
        Doc("Filter cases created after this time."),
    ] = None,
    end_time: Annotated[
        datetime | str | None,
        Doc("Filter cases created before this time."),
    ] = None,
    updated_before: Annotated[
        datetime | str | None,
        Doc("Filter cases updated before this time."),
    ] = None,
    updated_after: Annotated[
        datetime | str | None,
        Doc("Filter cases updated after this time."),
    ] = None,
    created_by: Annotated[
        list[str] | None,
        Doc(
            "Users who created the case, as user IDs. 'me' needs a signed-in "
            "user, so it fails in workflows."
        ),
    ] = None,
    created_within: Annotated[
        dict[str, Any] | None,
        Doc(
            "Cases created in a window ending now, e.g. {'amount': 30, 'unit': 'day'}. "
            "Units: hour, day, week, month. Cannot be combined with start_time/end_time."
        ),
    ] = None,
    updated_within: Annotated[
        dict[str, Any] | None,
        Doc(
            "Cases updated in a window ending now, e.g. {'amount': 7, 'unit': 'day'}. "
            "Cannot be combined with updated_after/updated_before."
        ),
    ] = None,
    limit: Annotated[
        int,
        Doc("Maximum number of cases to return."),
    ] = 100,
    cursor: Annotated[
        str | None,
        Doc("Pagination cursor used to fetch a specific page when paginate=true."),
    ] = None,
    reverse: Annotated[
        bool,
        Doc("Reverse pagination direction when paginate=true."),
    ] = False,
    order_by: Annotated[
        Literal[
            "relevance",
            "created_at",
            "updated_at",
            "priority",
            "severity",
            "verdict",
            "status",
            "tasks",
            "assignee",
            "tags",
            "id",
            "short_id",
        ]
        | None,
        Doc(
            "The field to order by. Relevance requires search_mode='full_text' and descending sort. Assignee uses lowercase email; tags uses the first normalized tag alphabetically. Missing values sort last."
        ),
    ] = None,
    sort: Annotated[
        Literal["asc", "desc"] | None,
        Doc("The direction to order the cases by."),
    ] = None,
    short_id: Annotated[
        str | None, Doc("Exact short ID, such as CASE-0042 or 42.")
    ] = None,
    case_id: Annotated[str | None, Doc("Exact case UUID.")] = None,
    filters: Annotated[
        dict[str, Any] | None,
        Doc(
            "Shared AND/OR/NOT JSON filter tree. Tags use in/contains/is_null; scalar exclusions omit unset values unless ORed with is_null. Payload equality: {'field': 'payload.metadata.product.vendor_name', 'op': 'eq', 'value': 'Microsoft'}. Payload paths support only eq/ne/is_null. Use dot-separated literal keys or numeric array indices; keys containing dots are unsupported. Combine with and/or/not; JSON scalar types are preserved. is_null matches missing paths, not explicit JSON null."
        ),
    ] = None,
    hierarchy: Annotated[
        Literal["all", "top_level"], Doc("Case hierarchy scope.")
    ] = "all",
    parent_id: Annotated[
        str | None, Doc("Return sub-cases of this parent UUID.")
    ] = None,
    include_rows: Annotated[bool, Doc("Include linked table rows.")] = False,
    field_ids: Annotated[
        list[str] | None, Doc("Include requested custom field values.")
    ] = None,
    include_durations: Annotated[bool, Doc("Include duration values.")] = False,
    include_count: Annotated[
        bool,
        Doc("Include exact total_estimate. Only returned when paginate is true."),
    ] = True,
    paginate: Annotated[
        bool,
        Doc("If true, return cursor pagination metadata along with items."),
    ] = False,
    include_payload: Annotated[
        bool,
        Doc(
            "Return the full payload when both payload selectors are omitted or empty."
        ),
    ] = False,
    payload_fields: Annotated[
        list[str] | None,
        Doc(
            "Return only these top-level payload keys, e.g. ['alert_id', 'score']. "
            "Automatically includes the subset regardless of include_payload. "
            "Dots are literal; selected objects are returned whole. Missing keys "
            "are omitted and null values preserved. An empty list acts as omitted; "
            "an empty string selects the literal empty key."
        ),
    ] = None,
    payload_paths: Annotated[
        list[list[str]] | None,
        Doc(
            "Up to 100 nested object paths, e.g. [['alert', 'source', 'ip']]. Each path "
            "contains 1 to 32 literal keys. Preserves nesting and combines with "
            "payload_fields, including the subset automatically. Selected parents "
            "include their whole value; missing paths are omitted and nulls preserved. "
            "Arrays are selected whole, without index traversal. An empty list is omitted."
        ),
    ] = None,
) -> list[types.CaseReadMinimal] | types.CaseListResponse:
    """Search cases based on various criteria."""
    if limit > config.TRACECAT__LIMIT_CURSOR_MAX:
        raise TracecatValidationError(
            detail=f"Limit cannot be greater than {config.TRACECAT__LIMIT_CURSOR_MAX}"
        )

    params: dict[str, Any] = {"limit": limit}
    if paginate and cursor is not None:
        params["cursor"] = cursor
    if paginate and reverse:
        params["reverse"] = reverse
    if view_id is not None:
        params["view_id"] = view_id
    if search_term is not None:
        params["search_term"] = search_term
    if status is not None:
        params["status"] = _as_list_filter(status)
    if priority is not None:
        params["priority"] = _as_list_filter(priority)
    if severity is not None:
        params["severity"] = _as_list_filter(severity)
    if tags is not None:
        params["tags"] = tags
    if assignee_id is not None:
        params["assignee_id"] = _as_list_filter(assignee_id)
    if dropdown is not None:
        params["dropdown"] = dropdown
    if start_time is not None:
        params["start_time"] = start_time
    if end_time is not None:
        params["end_time"] = end_time
    if updated_before is not None:
        params["updated_before"] = updated_before
    if updated_after is not None:
        params["updated_after"] = updated_after
    if order_by is not None:
        params["order_by"] = order_by
    if sort is not None:
        params["sort"] = sort
    if payload_fields:
        params["payload_fields"] = payload_fields
    if payload_paths:
        params["payload_paths"] = payload_paths
    if hierarchy != "all":
        params["hierarchy"] = hierarchy
    if include_rows:
        params["include_rows"] = True
    if include_durations:
        params["include_durations"] = True
    if include_payload:
        params["include_payload"] = True
    # Without paginate only the items are returned, so an exact count would be
    # computed over every match and discarded.
    if not include_count or not paginate:
        params["include_count"] = False
    for name, value in (
        ("search_mode", search_mode),
        ("search_columns", search_columns),
        ("short_id", short_id),
        ("case_id", case_id),
        ("filters", filters),
        ("created_by", created_by),
        ("created_within", created_within),
        ("updated_within", updated_within),
        ("parent_id", parent_id),
        ("field_ids", field_ids),
    ):
        if value is not None:
            params[name] = value
    response = await ctx.cases.aio.search_cases(**params)
    if paginate:
        return response
    return response["items"]


@registry.register(
    default_title="List case views",
    display_group="Cases",
    description=(
        "List built-in and shared saved case views. Pass a view's ID to "
        "Search cases to run it."
    ),
    namespace="core.cases",
)
async def list_case_views(
    include_builtins: Annotated[
        bool, Doc("Include built-in views, such as Assigned to me.")
    ] = True,
    limit: Annotated[int, Doc("Maximum number of saved views to return.")] = 100,
) -> list[types.CaseViewRead]:
    """List built-in and shared saved case views."""
    if limit < 1 or limit > config.TRACECAT__LIMIT_CURSOR_MAX:
        raise TracecatValidationError(
            detail=f"Limit must be between 1 and {config.TRACECAT__LIMIT_CURSOR_MAX}"
        )
    views = await ctx.cases.aio.list_builtin_views() if include_builtins else []
    # Follow the cursor so up to `limit` saved views are returned, not just the
    # first page.
    saved: list[types.CaseViewRead] = []
    cursor: str | None = None
    while len(saved) < limit:
        page = await ctx.cases.aio.list_views(
            limit=limit - len(saved), cursor=cursor or UNSET
        )
        saved.extend(page["items"])
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            break
    return [*views, *saved]


@registry.register(
    default_title="Add sub-cases",
    display_group="Cases",
    description=(
        "Group cases as sub-cases of a top-level parent case, e.g. to collect "
        "duplicates under one primary case. Returns a result for each case."
    ),
    namespace="core.cases",
)
async def add_sub_cases(
    parent_case_id: Annotated[
        str,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of the parent case. "
            "It must not be a sub-case itself."
        ),
    ],
    case_ids: Annotated[
        list[str],
        Doc(
            "IDs or short IDs of the cases to group under the parent (max 1000). "
            "An empty list does nothing. "
            "Cases under another parent are moved. Cases with their own "
            "sub-cases fail and are reported in the results."
        ),
    ],
) -> types.CaseBatchResponse:
    # A dedup search that finds nothing yields []; the API requires at least one ID.
    if not case_ids:
        return {"results": [], "succeeded": 0, "failed": 0}
    return await ctx.cases.aio.batch_set_parent(
        case_ids=case_ids, parent_case_id=parent_case_id
    )


@registry.register(
    default_title="Remove sub-cases",
    display_group="Cases",
    description=(
        "Remove cases from their parent case, returning them to the top level. "
        "Returns a result for each case."
    ),
    namespace="core.cases",
)
async def remove_sub_cases(
    case_ids: Annotated[
        list[str],
        Doc(
            "IDs or short IDs of the sub-cases to remove from their parent "
            "(max 1000). An empty list does nothing."
        ),
    ],
) -> types.CaseBatchResponse:
    # The API requires at least one ID; an empty list is a no-op here.
    if not case_ids:
        return {"results": [], "succeeded": 0, "failed": 0}
    return await ctx.cases.aio.batch_clear_parent(case_ids=case_ids)


@registry.register(
    default_title="Delete case",
    display_group="Cases",
    description="Delete a case.",
    namespace="core.cases",
)
async def delete_case(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to delete."),
    ],
) -> None:
    await ctx.cases.aio.delete_case(case_id)


@registry.register(
    default_title="List case events",
    display_group="Cases",
    description="List all events for a case in chronological order.",
    namespace="core.cases",
)
async def list_case_events(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to get events for."),
    ],
) -> types.CaseEventsWithUsers:
    return await ctx.cases.aio.list_events(case_id)


@registry.register(
    default_title="List case comments",
    display_group="Cases",
    description="List all comments for a case.",
    namespace="core.cases",
)
async def list_comments(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to get comments for."),
    ],
) -> list[types.CaseCommentRead]:
    return await ctx.cases.aio.list_comments(case_id)


@registry.register(
    default_title="List comment threads",
    display_group="Cases",
    description="List comment threads for a case.",
    namespace="core.cases",
)
async def list_comment_threads(
    case_id: Annotated[
        str,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of the case to get comment threads for."
        ),
    ],
) -> list[types.CaseCommentThreadRead]:
    return await ctx.cases.aio.list_comment_threads(case_id)


@registry.register(
    default_title="Get comment thread",
    display_group="Cases",
    description="Get the full thread for a comment ID.",
    namespace="core.cases",
)
async def get_comment_thread(
    comment_id: Annotated[
        str,
        Doc("The ID of a comment within the thread."),
    ],
) -> types.CaseCommentThreadRead:
    return await ctx.cases.aio.get_comment_thread(comment_id)


@registry.register(
    default_title="Assign user to case",
    display_group="Cases",
    description="Assign a user to an existing case.",
    namespace="core.cases",
)
async def assign_user(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to assign a user to."),
    ],
    assignee_id: Annotated[
        str,
        Doc("The ID of the user to assign to the case."),
    ],
) -> types.Case:
    return await ctx.cases.aio.assign_user_simple(
        case_id,
        assignee_id=assignee_id,
    )


@registry.register(
    default_title="Assign user by email to case",
    display_group="Cases",
    description="Assign a user to an existing case by email.",
    namespace="core.cases",
)
async def assign_user_by_email(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to assign a user to."),
    ],
    assignee_email: Annotated[
        str,
        Doc("The email of the user to assign to the case."),
    ],
) -> types.Case:
    return await ctx.cases.aio.assign_user_by_email(
        case_id,
        email=assignee_email,
    )


@registry.register(
    default_title="Add tag to case",
    display_group="Cases",
    description="Add a tag to a case by tag ID or ref.",
    namespace="core.cases",
)
async def add_case_tag(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to add a tag to."),
    ],
    tag: Annotated[
        str,
        Doc("The tag identifier (ID or ref) to add to the case."),
    ],
    create_if_missing: Annotated[
        bool,
        Doc("If true, create the tag if it does not exist."),
    ] = False,
) -> types.TagRead:
    return await ctx.cases.aio.add_tag(
        case_id,
        tag_id=tag,
        create_if_missing=create_if_missing,
    )


@registry.register(
    default_title="Remove tag from case",
    display_group="Cases",
    description="Remove a tag from a case by tag ID or ref.",
    namespace="core.cases",
)
async def remove_case_tag(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to remove a tag from."),
    ],
    tag: Annotated[
        str,
        Doc("The tag identifier (ID or ref) to remove from the case."),
    ],
) -> None:
    await ctx.cases.aio.remove_tag(case_id, tag_id=tag)


@registry.register(
    default_title="Delete case tag",
    display_group="Cases",
    description=(
        "Delete a case tag from the workspace by tag ID or ref. "
        "This also removes the tag from every case."
    ),
    namespace="core.cases",
)
async def delete_case_tag(
    tag: Annotated[
        str,
        Doc("The tag identifier (ID or ref) to delete."),
    ],
) -> None:
    await ctx.cases.aio.delete_case_tag(tag)


async def _upload_attachment(
    case_id: str,
    file_name: str,
    content: bytes,
    content_type: str,
) -> types.CaseAttachmentRead:
    """Upload an attachment to a case."""
    content_base64 = base64.b64encode(content).decode("utf-8")
    return await ctx.cases.aio.create_attachment(
        case_id,
        filename=file_name,
        content_base64=content_base64,
        content_type=content_type,
    )


@registry.register(
    default_title="Upload attachment",
    display_group="Cases",
    description="Upload a file attachment to a case. File size and type restrictions apply for security.",
    namespace="core.cases",
)
async def upload_attachment(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to attach the file to."),
    ],
    file_name: Annotated[
        str,
        Doc("The original filename."),
    ],
    content_base64: Annotated[
        str,
        Doc("The file content encoded in base64."),
    ],
    content_type: Annotated[
        str,
        Doc("The MIME type of the file (e.g., 'application/pdf')."),
    ],
) -> types.CaseAttachmentRead:
    """Upload a file attachment to a case."""
    # Decode base64 content
    try:
        content = base64.b64decode(content_base64, validate=True)
    except Exception as e:
        raise TracecatValidationError(
            detail=f"Invalid base64 encoding: {str(e)}"
        ) from e

    return await _upload_attachment(case_id, file_name, content, content_type)


def _infer_filename_from_url(url: str) -> str:
    """Infer a safe filename from a URL path with conservative fallbacks."""
    parsed = urlsplit(url.strip())
    path = parsed.path.rstrip("/")

    if path:
        filename = unquote(posixpath.basename(path))
        if filename:
            return filename

    raise TracecatValidationError(detail=f"Unable to infer filename from URL: {url}")


@registry.register(
    default_title="Upload attachment from URL",
    display_group="Cases",
    description="Upload a file attachment to a case from a URL.",
    namespace="core.cases",
)
async def upload_attachment_from_url(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to attach the file to."),
    ],
    url: Annotated[
        str,
        Doc("The URL of the file to upload."),
    ],
    headers: Annotated[
        dict[str, str] | None,
        Doc("The headers to use when downloading the file."),
    ] = None,
    file_name: Annotated[
        str | None,
        Doc(
            "Filename of the file to upload. If not provided, the filename will be inferred from the URL."
        ),
    ] = None,
) -> types.CaseAttachmentRead:
    """Upload a file attachment to a case from a URL."""
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        content = response.content
        content_type = response.headers.get("Content-Type")

    if not content:
        raise TracecatValidationError(
            detail=f"No content found in response from URL: {url}"
        )

    if not content_type:
        raise TracecatValidationError(
            detail=f"No content type found in response from URL: {url}"
        )

    file_name = file_name or _infer_filename_from_url(url)

    return await _upload_attachment(case_id, file_name, content, content_type)


@registry.register(
    default_title="List attachments",
    display_group="Cases",
    description="List all attachments for a case.",
    namespace="core.cases",
)
async def list_attachments(
    case_id: Annotated[
        str,
        Doc("The ID or short ID (e.g. CASE-0042) of the case to list attachments for."),
    ],
) -> list[types.CaseAttachmentRead]:
    """List all attachments for a case."""
    return await ctx.cases.aio.list_attachments(case_id)


@registry.register(
    default_title="Download attachment",
    display_group="Cases",
    description="Download an attachment's content. File integrity is verified via SHA256.",
    namespace="core.cases",
)
async def download_attachment(
    case_id: Annotated[
        str,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of the case containing the attachment."
        ),
    ],
    attachment_id: Annotated[
        str,
        Doc("The ID of the attachment to download."),
    ],
) -> types.CaseAttachmentDownloadData:
    """Download an attachment's content.

    Returns the file content as base64 encoded string along with metadata.
    File integrity is automatically verified via SHA256 hash.
    """
    # Validate attachment ID format
    try:
        attachment_uuid = UUID(attachment_id)
    except ValueError as e:
        raise TracecatValidationError(
            detail=f"Invalid attachment ID format: {str(e)}"
        ) from e

    return await ctx.cases.aio.download_attachment(
        case_id,
        attachment_uuid,
    )


@registry.register(
    default_title="Get attachment",
    display_group="Cases",
    description="Get attachment metadata without downloading the content.",
    namespace="core.cases",
)
async def get_attachment(
    case_id: Annotated[
        str,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of the case containing the attachment."
        ),
    ],
    attachment_id: Annotated[
        str,
        Doc("The ID of the attachment to get."),
    ],
) -> types.CaseAttachmentRead:
    """Get attachment metadata without downloading the content."""
    # Validate attachment ID format
    try:
        attachment_uuid = UUID(attachment_id)
    except ValueError as e:
        raise TracecatValidationError(
            detail=f"Invalid attachment ID format: {str(e)}"
        ) from e

    return await ctx.cases.aio.get_attachment_metadata(
        case_id,
        attachment_uuid,
    )


@registry.register(
    default_title="Delete attachment",
    display_group="Cases",
    description="Delete an attachment from a case. Only the creator or admins can delete attachments.",
    namespace="core.cases",
)
async def delete_attachment(
    case_id: Annotated[
        str,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of the case containing the attachment."
        ),
    ],
    attachment_id: Annotated[
        str,
        Doc("The ID of the attachment to delete."),
    ],
) -> None:
    """Delete an attachment from a case.

    This performs a soft delete, preserving the audit trail while removing
    the file from storage. Only the attachment creator or admins can delete.
    """
    try:
        attachment_uuid = UUID(attachment_id)
    except ValueError as e:
        raise TracecatValidationError(
            detail=f"Invalid attachment ID format: {str(e)}"
        ) from e

    await ctx.cases.aio.delete_attachment(
        case_id,
        attachment_uuid,
    )


@registry.register(
    default_title="Get attachment download URL",
    display_group="Cases",
    description="Get a presigned S3 URL for downloading an attachment.",
    namespace="core.cases",
)
async def get_attachment_download_url(
    case_id: Annotated[
        str,
        Doc(
            "The ID or short ID (e.g. CASE-0042) of the case containing the attachment."
        ),
    ],
    attachment_id: Annotated[
        str,
        Doc("The ID of the attachment."),
    ],
    expiry: Annotated[
        int | None,
        Doc(
            "URL expiry time in seconds. If not provided, uses the default from configuration."
        ),
    ] = None,
) -> str:
    """Get a presigned S3 URL for downloading an attachment."""
    # Validate attachment ID format
    try:
        attachment_uuid = UUID(attachment_id)
    except ValueError as e:
        raise TracecatValidationError(
            detail=f"Invalid attachment ID format: {str(e)}"
        ) from e

    # Validate expiry if provided
    if expiry is not None:
        if expiry <= 0:
            raise TracecatValidationError(
                detail="Expiry must be a positive number of seconds"
            )
        if expiry > 86400:  # 24 hours
            raise TracecatValidationError(
                detail="Expiry cannot exceed 24 hours (86400 seconds)"
            )

    return await ctx.cases.aio.get_attachment_presigned_url(
        case_id,
        attachment_uuid,
        expiry=expiry,
    )


@registry.register(
    default_title="Link case row",
    display_group="Cases",
    description="Link an existing table row to a case.",
    namespace="core.cases",
)
async def link_row(
    case_id: Annotated[str, Doc("Case ID or short ID (e.g. CASE-0042)")],
    table_id: Annotated[str, Doc("Table ID")],
    row_id: Annotated[str, Doc("Row ID")],
) -> types.CaseTableRowRead:
    return await ctx.cases.aio.link_case_row(
        case_id,
        table_id=table_id,
        row_id=row_id,
    )


@registry.register(
    default_title="Unlink case row",
    display_group="Cases",
    description="Remove a linked table row from a case.",
    namespace="core.cases",
)
async def unlink_row(
    case_id: Annotated[str, Doc("Case ID or short ID (e.g. CASE-0042)")],
    table_id: Annotated[str, Doc("Table ID")],
    row_id: Annotated[str, Doc("Row ID")],
) -> None:
    await ctx.cases.aio.unlink_case_row(
        case_id,
        table_id=table_id,
        row_id=row_id,
    )


@registry.register(
    default_title="Insert case row",
    display_group="Cases",
    description="Insert a row into a table and link it to a case.",
    namespace="core.cases",
)
async def insert_row(
    case_id: Annotated[str, Doc("Case ID or short ID (e.g. CASE-0042)")],
    table_id: Annotated[str, Doc("Table ID")],
    row: Annotated[dict[str, Any], Doc("Row values")],
) -> types.CaseTableRowRead:
    return await ctx.cases.aio.insert_case_row(
        case_id,
        table_id=table_id,
        row=row,
    )


_CASE_TYPE_DEFINITION_DOC = (
    "The case type definition. Keys, all optional: `fields` (IDs of the custom "
    "fields a case of this type has), `tables` (names of tables always shown "
    "on the case, even with no rows), `task_groups` (`[{title, tasks}]`) and "
    "`tasks` (ungrouped, after the groups). A task is `{title, description, "
    "priority, response_action, args}`: `response_action` is a response "
    "action ID and `args` its static inputs. Titles may hold "
    "`${{ case.fields.<field> }}`; task descriptions may also hold "
    "`${{ case.tables.<table> }}`. Nothing else is allowed inside `${{ }}`. "
    "In a workflow, write the definition with a `core.transform.reshape` "
    "raw string or pass it from trigger inputs so the workflow does not "
    "evaluate these expressions itself."
)


@registry.register(
    default_title="List case types",
    display_group="Cases",
    description="List the workspace's case types by name.",
    namespace="core.cases",
    required_entitlements=["case_addons"],
)
async def list_case_types(
    search: Annotated[
        str | None, Doc("Text matched against the type name and title.")
    ] = None,
    limit: Annotated[int, Doc("Maximum number of case types to return.")] = 20,
    cursor: Annotated[str | None, Doc("`next_cursor` from a previous page.")] = None,
) -> dict[str, Any]:
    return await ctx.cases.aio.list_case_types(
        search=search, limit=limit, cursor=cursor
    )


@registry.register(
    default_title="Get case type",
    display_group="Cases",
    description=(
        "Get a case type version: its definition and `eligible_fields`, the "
        "definitions of the custom fields a case of this type can set."
    ),
    namespace="core.cases",
    required_entitlements=["case_addons"],
)
async def get_case_type(
    name: Annotated[
        str,
        Doc("The case type name, or `default` for the built-in default type."),
    ],
    version: Annotated[
        int | None, Doc("The version to read. Defaults to the latest.")
    ] = None,
) -> dict[str, Any]:
    return await ctx.cases.aio.get_case_type(name, version=version)


@registry.register(
    default_title="Create case type",
    display_group="Cases",
    description="Create a case type at version 1.",
    namespace="core.cases",
    required_entitlements=["case_addons"],
)
async def create_case_type(
    name: Annotated[
        str,
        Doc("Immutable slug used to create cases of this type, e.g. `phishing`."),
    ],
    title: Annotated[str, Doc("The display title.")],
    definition: Annotated[dict[str, Any], Doc(_CASE_TYPE_DEFINITION_DOC)],
    description: Annotated[str | None, Doc("A description of the type.")] = None,
) -> dict[str, Any]:
    return await ctx.cases.aio.create_case_type(
        name=name, title=title, definition=definition, description=description
    )


@registry.register(
    default_title="Update case type",
    display_group="Cases",
    description=(
        "Update a case type. A changed definition is saved as a new version; "
        "existing cases keep the version they were created with."
    ),
    namespace="core.cases",
    required_entitlements=["case_addons"],
)
async def update_case_type(
    name: Annotated[str, Doc("The case type name.")],
    title: Annotated[str | None, Doc("A new display title.")] = None,
    description: Annotated[str | None, Doc("A new description.")] = None,
    definition: Annotated[
        dict[str, Any] | None,
        Doc("Replaces the whole definition. " + _CASE_TYPE_DEFINITION_DOC),
    ] = None,
) -> dict[str, Any]:
    return await ctx.cases.aio.update_case_type(
        name, title=title, description=description, definition=definition
    )


@registry.register(
    default_title="Preview case type",
    display_group="Cases",
    description=(
        "Render a saved case type or an unsaved definition without saving "
        "anything. Returns each title and description as raw and rendered "
        "text, and the references that do not exist."
    ),
    namespace="core.cases",
    required_entitlements=["case_addons"],
)
async def preview_case_type(
    name: Annotated[
        str | None, Doc("A saved case type to render. Give this or `definition`.")
    ] = None,
    version: Annotated[
        int | None, Doc("Version of the saved type. Defaults to the latest.")
    ] = None,
    definition: Annotated[
        dict[str, Any] | None,
        Doc("An unsaved definition to render. Give this or `name`."),
    ] = None,
    case_id: Annotated[
        str | None,
        Doc(
            "The ID of a case whose field and linked table values fill the "
            "expressions. Without it each expression renders as a `{name}` "
            "placeholder."
        ),
    ] = None,
) -> dict[str, Any]:
    return await ctx.cases.aio.preview_case_type(
        name=name, version=version, definition=definition, case_id=case_id
    )
