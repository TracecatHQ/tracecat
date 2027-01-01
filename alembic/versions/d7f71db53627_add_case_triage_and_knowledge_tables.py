"""add case triage and knowledge tables

Revision ID: d7f71db53627
Revises: c4b8e2f19a37
Create Date: 2027-01-01 18:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

_TABLES = (
    "case_triage_settings",
    "case_hypothesis",
    "case_triage",
    "case_triage_tool_call",
    "case_hypothesis_tool_call",
)

# revision identifiers, used by Alembic.
revision: str = "d7f71db53627"
down_revision: str | None = "c4b8e2f19a37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "knowledge_entry",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("body", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("signal", sa.String(length=32), nullable=False),
        sa.Column(
            "entities",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "alternatives",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "classification",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("log_source", sa.String(length=255), nullable=True),
        sa.Column("level", sa.String(length=32), nullable=True),
        sa.Column("valid_until", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'active'"),
            nullable=False,
        ),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column("icon", sa.String(length=255), nullable=True),
        sa.Column("icon_color", sa.String(length=7), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column(
            "search_tsv",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('pg_catalog.simple', "
                "coalesce(title, '') || ' ' || coalesce(body, '')) || "
                "jsonb_to_tsvector('pg_catalog.simple', alternatives, '[\"string\"]')",
                persisted=True,
            ),
            nullable=True,
        ),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_knowledge_entry_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["user.id"],
            name=op.f("fk_knowledge_entry_created_by_user"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_knowledge_entry")),
        sa.UniqueConstraint("workspace_id", "slug", name="uq_knowledge_entry_slug"),
    )
    op.create_index(
        op.f("ix_knowledge_entry_id"), "knowledge_entry", ["id"], unique=True
    )
    op.create_index(
        "ix_knowledge_entry_search_tsv",
        "knowledge_entry",
        ["search_tsv"],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index(
        "ix_knowledge_entry_entity_values",
        "knowledge_entry",
        [sa.text("(jsonb_path_query_array(entities, '$[*].value'::jsonpath))")],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index(
        "ix_knowledge_entry_classification",
        "knowledge_entry",
        ["classification"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"classification": "jsonb_path_ops"},
    )
    op.create_index(
        "ix_knowledge_entry_attack_parents",
        "knowledge_entry",
        [
            sa.text(
                "(regexp_replace(coalesce(classification -> 'attack', '[]'::jsonb)"
                "::text, '\\.\\d{3}', '', 'g')::jsonb)"
            )
        ],
        unique=False,
        postgresql_using="gin",
    )
    op.execute(enable_workspace_table_rls("knowledge_entry"))
    op.create_table(
        "case_triage_settings",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("agent_preset_id", sa.UUID(), nullable=True),
        sa.Column(
            "require_payload",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "retriage_on_payload_change",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "search_past_cases",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "auto_close_rules",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("prompt_template", sa.Text(), nullable=True),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column(
            "search_knowledge_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "malicious_min_confidence_bps",
            sa.Integer(),
            server_default=sa.text("9000"),
            nullable=False,
        ),
        sa.Column(
            "benign_min_confidence_bps",
            sa.Integer(),
            server_default=sa.text("9000"),
            nullable=False,
        ),
        sa.Column(
            "needs_review_verdicts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("""'["suspicious", "unknown"]'::jsonb"""),
            nullable=False,
        ),
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "malicious_min_confidence_bps BETWEEN 5000 AND 10000",
            name=op.f("ck_case_triage_settings_malicious_min_confidence_bps_range"),
        ),
        sa.CheckConstraint(
            "benign_min_confidence_bps BETWEEN 5000 AND 10000",
            name=op.f("ck_case_triage_settings_benign_min_confidence_bps_range"),
        ),
        sa.ForeignKeyConstraint(
            ["agent_preset_id"],
            ["agent_preset.id"],
            name=op.f("fk_case_triage_settings_agent_preset_id_agent_preset"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_triage_settings_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_triage_settings")),
        sa.UniqueConstraint("workspace_id", name="uq_case_triage_settings_workspace"),
    )
    op.create_index(
        op.f("ix_case_triage_settings_id"), "case_triage_settings", ["id"], unique=True
    )
    op.create_table(
        "case_hypothesis",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("agent_session_id", sa.UUID(), nullable=True),
        sa.Column(
            "position", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("mitre_tactic", sa.String(length=64), nullable=True),
        sa.Column("mitre_technique", sa.String(length=16), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("knowledge_entry_id", sa.UUID(), nullable=True),
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_entry_id"],
            ["knowledge_entry.id"],
            name=op.f("fk_case_hypothesis_knowledge_entry_id_knowledge_entry"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["agent_session_id"],
            ["agent_session.id"],
            name=op.f("fk_case_hypothesis_agent_session_id_agent_session"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["case.id"],
            name=op.f("fk_case_hypothesis_case_id_case"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["user.id"],
            name=op.f("fk_case_hypothesis_created_by_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_hypothesis_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_hypothesis")),
    )
    op.create_index(
        "ix_case_hypothesis_knowledge_entry",
        "case_hypothesis",
        ["workspace_id", "knowledge_entry_id"],
        unique=False,
    )
    op.create_index(
        "ix_case_hypothesis_case",
        "case_hypothesis",
        ["workspace_id", "case_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_case_hypothesis_id"), "case_hypothesis", ["id"], unique=True
    )
    op.create_table(
        "case_triage",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("trigger", sa.String(length=32), nullable=False),
        sa.Column(
            "run_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("agent_preset_id", sa.UUID(), nullable=True),
        sa.Column("agent_session_id", sa.UUID(), nullable=True),
        sa.Column("answer_session_id", sa.UUID(), nullable=True),
        sa.Column("triage_verdict", sa.String(length=32), nullable=True),
        sa.Column("p_malicious_bps", sa.Integer(), nullable=True),
        sa.Column("confidence_bps", sa.Integer(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column(
            "recommended_actions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "injection_signals",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "entities",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "verdict_supported",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "case_writes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "reopened", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "correction_turns",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "answer_rejected",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "auto_closed", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("completed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("first_started_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("first_verdict_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("triage_class", sa.String(length=16), nullable=True),
        sa.Column(
            "needs_review",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "verdict_mapping",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "closed_outside_auto_close",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "confidence_bps IS NULL OR confidence_bps BETWEEN 0 AND 10000",
            name=op.f("ck_case_triage_confidence_bps_range"),
        ),
        sa.CheckConstraint(
            "p_malicious_bps IS NULL OR p_malicious_bps BETWEEN 0 AND 10000",
            name=op.f("ck_case_triage_p_malicious_bps_range"),
        ),
        sa.ForeignKeyConstraint(
            ["agent_preset_id"],
            ["agent_preset.id"],
            name=op.f("fk_case_triage_agent_preset_id_agent_preset"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["agent_session_id"],
            ["agent_session.id"],
            name=op.f("fk_case_triage_agent_session_id_agent_session"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["answer_session_id"],
            ["agent_session.id"],
            name=op.f("fk_case_triage_answer_session_id_agent_session"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["case.id"],
            name=op.f("fk_case_triage_case_id_case"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_triage_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_triage")),
        sa.UniqueConstraint("case_id", name="uq_case_triage_case"),
    )
    op.create_index(op.f("ix_case_triage_id"), "case_triage", ["id"], unique=True)
    op.create_index(
        "ix_case_triage_workspace_status",
        "case_triage",
        ["workspace_id", "status"],
        unique=False,
    )
    op.create_table(
        "case_triage_tool_call",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("agent_session_id", sa.UUID(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("tool_name", sa.String(length=255), nullable=False),
        sa.Column(
            "arguments",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "arguments_truncated",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "result_columns",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("result_kind", sa.String(length=32), nullable=False),
        sa.Column(
            "result_truncated",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("result_size", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("completed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "injection_signals",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("subagent_id", sa.String(length=255), nullable=True),
        sa.Column("subagent_type", sa.String(length=255), nullable=True),
        sa.Column("parent_seq", sa.Integer(), nullable=True),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["agent_session_id"],
            ["agent_session.id"],
            name=op.f("fk_case_triage_tool_call_agent_session_id_agent_session"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["case.id"],
            name=op.f("fk_case_triage_tool_call_case_id_case"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_triage_tool_call_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_triage_tool_call")),
        sa.UniqueConstraint(
            "agent_session_id", "seq", name="uq_case_triage_tool_call_session_seq"
        ),
    )
    op.create_index(
        "ix_case_triage_tool_call_case",
        "case_triage_tool_call",
        ["workspace_id", "case_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_case_triage_tool_call_id"),
        "case_triage_tool_call",
        ["id"],
        unique=True,
    )
    op.create_table(
        "case_hypothesis_tool_call",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("hypothesis_id", sa.UUID(), nullable=False),
        sa.Column("tool_call_id", sa.UUID(), nullable=False),
        sa.Column(
            "position", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("stance", sa.String(length=32), nullable=False),
        sa.Column("input_path", sa.String(length=512), nullable=True),
        sa.Column("input_label", sa.String(length=32), nullable=True),
        sa.Column("result_summary", sa.Text(), nullable=False),
        sa.Column("question", sa.String(length=200), server_default="", nullable=False),
        sa.Column(
            "highlights",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["case_hypothesis.id"],
            name=op.f("fk_case_hypothesis_tool_call_hypothesis_id_case_hypothesis"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tool_call_id"],
            ["case_triage_tool_call.id"],
            name=op.f(
                "fk_case_hypothesis_tool_call_tool_call_id_case_triage_tool_call"
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_hypothesis_tool_call_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "surrogate_id", name=op.f("pk_case_hypothesis_tool_call")
        ),
        sa.UniqueConstraint(
            "hypothesis_id", "tool_call_id", name="uq_case_hypothesis_tool_call"
        ),
    )
    op.create_index(
        op.f("ix_case_hypothesis_tool_call_id"),
        "case_hypothesis_tool_call",
        ["id"],
        unique=True,
    )
    op.create_index(
        "ix_case_hypothesis_tool_call_tool_call",
        "case_hypothesis_tool_call",
        ["tool_call_id"],
        unique=False,
    )
    for table in _TABLES:
        op.execute(enable_workspace_table_rls(table))


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.execute(disable_workspace_table_rls(table))
        op.drop_table(table)
    op.execute(disable_workspace_table_rls("knowledge_entry"))
    op.drop_table("knowledge_entry")
