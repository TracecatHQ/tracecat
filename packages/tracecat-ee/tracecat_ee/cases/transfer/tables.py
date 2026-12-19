"""The files of a case bundle and their columns.

Every table is one flat file. IDs are strings, JSON documents are JSON text,
and timestamps are UTC with microsecond precision, so a file reads the same in
Parquet and CSV. Names are stored beside IDs so a file is readable without the
source instance.
"""

from __future__ import annotations

from tracecat_ee.cases.transfer.types import Column, TableSpec

_TIMESTAMPS = (Column("created_at", "ts"), Column("updated_at", "ts"))

CASES = TableSpec(
    "cases",
    (
        Column("id", "uuid", "local"),
        Column("case_number", "int"),
        Column("summary", "str"),
        Column("description", "str"),
        Column("priority", "str"),
        Column("severity", "str"),
        Column("status", "str"),
        Column("verdict", "str"),
        Column("payload", "json"),
        Column("assignee_id", "uuid", "user"),
        Column("parent_id", "uuid", "local"),
        Column("case_type_version_id", "uuid"),
        Column("case_type_ref", "str"),
        Column("case_type_version", "int"),
        *_TIMESTAMPS,
    ),
)
CASE_FIELD_VALUES = TableSpec(
    "case_field_values",
    (Column("case_id", "uuid", "local"), Column("values", "json")),
)
CASE_TAGS = TableSpec(
    "case_tags",
    (
        Column("case_id", "uuid", "local"),
        Column("tag_id", "uuid"),
        Column("tag_ref", "str"),
        Column("tag_name", "str"),
        Column("tag_color", "str"),
    ),
)
CASE_DROPDOWN_VALUES = TableSpec(
    "case_dropdown_values",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("definition_id", "uuid"),
        Column("definition_ref", "str"),
        Column("definition_name", "str"),
        Column("option_id", "uuid"),
        Column("option_ref", "str"),
        Column("option_label", "str"),
    ),
)
CHANGE_SETS = TableSpec(
    "change_sets",
    (
        Column("id", "uuid", "local"),
        Column("actor_type", "str"),
        # A user, agent session or service account, by actor_type.
        Column("actor_id", "uuid"),
        Column("on_behalf_of_user_id", "uuid", "user"),
        Column("via", "str"),
        Column("wf_id", "uuid"),
        Column("wf_exec_id", "str"),
        *_TIMESTAMPS,
    ),
)
CASE_EVENTS = TableSpec(
    "case_events",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("type", "str"),
        Column("data", "json"),
        Column("user_id", "uuid", "user"),
        Column("change_set_id", "uuid", "local"),
        *_TIMESTAMPS,
    ),
)
CASE_EVENT_CHANGES = TableSpec(
    "case_event_changes",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("event_id", "uuid", "local"),
        Column("change_set_id", "uuid", "local"),
        Column("field_key", "str"),
        Column("old_value", "json"),
        Column("new_value", "json"),
        Column("supersedes_change_id", "uuid", "local"),
        Column("is_override", "bool"),
        Column("created_at", "ts"),
    ),
)
CASE_VERSIONS = TableSpec(
    "case_versions",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("field", "str"),
        Column("version", "int"),
        Column("content", "str"),
        Column("user_id", "uuid", "user"),
        *_TIMESTAMPS,
    ),
)
CASE_COMMENTS = TableSpec(
    "case_comments",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("content", "str"),
        Column("user_id", "uuid", "user"),
        Column("parent_id", "uuid", "local"),
        Column("workflow_id", "uuid"),
        Column("workflow_title", "str"),
        Column("workflow_alias", "str"),
        Column("workflow_action_name", "str"),
        Column("workflow_wf_exec_id", "str"),
        Column("workflow_status", "str"),
        Column("last_edited_at", "ts"),
        Column("deleted_at", "ts"),
        *_TIMESTAMPS,
    ),
)
CASE_COMMENT_MENTIONS = TableSpec(
    "case_comment_mentions",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("comment_id", "uuid", "local"),
        Column("target_type", "str"),
        Column("target_id", "uuid"),
        Column("label", "str"),
        *_TIMESTAMPS,
    ),
)
CASE_TASKS = TableSpec(
    "case_tasks",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("title", "str"),
        Column("description", "str"),
        Column("priority", "str"),
        Column("status", "str"),
        Column("assignee_id", "uuid", "user"),
        Column("workflow_id", "uuid"),
        Column("response_action_id", "uuid"),
        Column("response_action_ref", "str"),
        Column("default_trigger_values", "json"),
        Column("position", "int"),
        *_TIMESTAMPS,
    ),
)
CASE_TASK_RUNS = TableSpec(
    "case_task_runs",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("task_id", "uuid", "local"),
        Column("wf_exec_id", "str"),
        Column("title", "str"),
        Column("description", "str"),
        *_TIMESTAMPS,
    ),
)
CASE_ATTACHMENTS = TableSpec(
    "case_attachments",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("file_id", "uuid", "local"),
        Column("sha256", "str"),
        Column("name", "str"),
        Column("content_type", "str"),
        Column("size", "int"),
        Column("creator_id", "uuid", "user"),
        Column("file_deleted_at", "ts"),
        Column("file_created_at", "ts"),
        *_TIMESTAMPS,
    ),
)
CASE_LINKED_ROWS = TableSpec(
    "case_linked_rows",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("table_id", "uuid"),
        Column("table_name", "str"),
        Column("row_id", "uuid"),
        Column("row_data", "json"),
        *_TIMESTAMPS,
    ),
)
AGENT_SESSIONS = TableSpec(
    "agent_sessions",
    (
        Column("id", "uuid", "local"),
        Column("case_id", "uuid", "local"),
        Column("title", "str"),
        Column("created_by", "uuid", "user"),
        Column("tools", "json"),
        Column("harness_type", "str"),
        Column("agent_preset_id", "uuid"),
        Column("last_error", "str"),
        *_TIMESTAMPS,
    ),
)
AGENT_SESSION_HISTORY = TableSpec(
    "agent_session_history",
    (
        Column("id", "uuid", "local"),
        Column("session_id", "uuid", "local"),
        Column("content", "json"),
        Column("raw_session_line", "bytes"),
        Column("kind", "str"),
        Column("author_id", "uuid", "user"),
        Column("origin", "str"),
        *_TIMESTAMPS,
    ),
)
USERS = TableSpec(
    "users",
    (
        Column("id", "uuid"),
        Column("email", "str"),
        Column("first_name", "str"),
        Column("last_name", "str"),
    ),
)
CASE_TYPES = TableSpec(
    "case_types",
    (
        Column("version_id", "uuid"),
        Column("ref", "str"),
        Column("name", "str"),
        Column("description", "str"),
        Column("icon", "str"),
        Column("icon_color", "str"),
        Column("version", "int"),
        Column("definition", "json"),
        *_TIMESTAMPS,
    ),
)
CASE_FIELDS = TableSpec(
    "case_fields",
    (
        Column("name", "str"),
        Column("display_name", "str"),
        Column("type", "str"),
        Column("kind", "str"),
        Column("options", "json"),
    ),
)
CASE_DROPDOWNS = TableSpec(
    "case_dropdowns",
    (
        Column("id", "uuid"),
        Column("ref", "str"),
        Column("name", "str"),
        Column("is_ordered", "bool"),
        Column("icon_name", "str"),
        Column("position", "int"),
    ),
)
CASE_DROPDOWN_OPTIONS = TableSpec(
    "case_dropdown_options",
    (
        Column("id", "uuid"),
        Column("definition_ref", "str"),
        Column("ref", "str"),
        Column("label", "str"),
        Column("icon_name", "str"),
        Column("color", "str"),
        Column("position", "int"),
    ),
)

SESSION_TABLES: tuple[TableSpec, ...] = (AGENT_SESSIONS, AGENT_SESSION_HISTORY)

#: Every table a bundle may hold, in the order import writes them.
TABLES: tuple[TableSpec, ...] = (
    USERS,
    CASE_FIELDS,
    CASE_DROPDOWNS,
    CASE_DROPDOWN_OPTIONS,
    CASE_TYPES,
    CASES,
    CASE_FIELD_VALUES,
    CASE_TAGS,
    CASE_DROPDOWN_VALUES,
    CHANGE_SETS,
    CASE_EVENTS,
    CASE_EVENT_CHANGES,
    CASE_VERSIONS,
    CASE_COMMENTS,
    CASE_COMMENT_MENTIONS,
    CASE_TASKS,
    CASE_TASK_RUNS,
    CASE_ATTACHMENTS,
    CASE_LINKED_ROWS,
    *SESSION_TABLES,
)
TABLES_BY_NAME: dict[str, TableSpec] = {table.name: table for table in TABLES}
