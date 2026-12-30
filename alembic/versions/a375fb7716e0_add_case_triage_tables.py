"""add case triage tables

Revision ID: a375fb7716e0
Revises: a4c81f7e2d96
Create Date: 2026-12-30 11:32:55.225504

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
    "hypothesis_card",
    "case_triage",
    "case_hypothesis",
    "case_intent",
    "case_triage_query",
    "case_fact",
    "case_evidence",
)

# revision identifiers, used by Alembic.
revision: str = "a375fb7716e0"
down_revision: str | None = "a4c81f7e2d96"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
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
            "severity_priors_bps",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "auto_close_rules",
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
        "hypothesis_card",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("mitre_tactic", sa.String(length=64), nullable=True),
        sa.Column("mitre_technique", sa.String(length=16), nullable=True),
        sa.Column("log_source", sa.String(length=255), nullable=True),
        sa.Column(
            "false_positives",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("level", sa.String(length=32), nullable=False),
        sa.Column(
            "enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column(
            "search_tsv",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('pg_catalog.simple', coalesce(title, '') || ' ' || coalesce(description, ''))",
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
            name=op.f("fk_hypothesis_card_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_hypothesis_card")),
        sa.UniqueConstraint("workspace_id", "slug", name="uq_hypothesis_card_slug"),
    )
    op.create_index(
        op.f("ix_hypothesis_card_id"), "hypothesis_card", ["id"], unique=True
    )
    op.create_index(
        "ix_hypothesis_card_search_tsv",
        "hypothesis_card",
        ["search_tsv"],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index(
        "ix_hypothesis_card_technique",
        "hypothesis_card",
        ["workspace_id", "mitre_technique"],
        unique=False,
    )
    op.create_table(
        "case_hypothesis",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("parent_id", sa.UUID(), nullable=True),
        sa.Column("card_id", sa.UUID(), nullable=True),
        sa.Column("depth", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("mitre_tactic", sa.String(length=64), nullable=True),
        sa.Column("mitre_technique", sa.String(length=16), nullable=True),
        sa.Column(
            "entities",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column(
            "search_tsv",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('pg_catalog.simple', coalesce(title, '') || ' ' || coalesce(statement, ''))",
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
            ["card_id"],
            ["hypothesis_card.id"],
            name=op.f("fk_case_hypothesis_card_id_hypothesis_card"),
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
        "ix_case_hypothesis_case",
        "case_hypothesis",
        ["workspace_id", "case_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_case_hypothesis_created",
        "case_hypothesis",
        ["workspace_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_case_hypothesis_entities",
        "case_hypothesis",
        ["entities"],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index(
        op.f("ix_case_hypothesis_id"), "case_hypothesis", ["id"], unique=True
    )
    # Self-reference needs the unique index on id to exist first.
    op.create_foreign_key(
        op.f("fk_case_hypothesis_parent_id_case_hypothesis"),
        "case_hypothesis",
        "case_hypothesis",
        ["parent_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_case_hypothesis_search_tsv",
        "case_hypothesis",
        ["search_tsv"],
        unique=False,
        postgresql_using="gin",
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
        sa.Column("prior_bps", sa.Integer(), nullable=True),
        sa.Column("posterior_bps", sa.Integer(), nullable=True),
        sa.Column("confidence_bps", sa.Integer(), nullable=True),
        sa.Column("engine_verdict", sa.String(length=32), nullable=True),
        sa.Column("engine_version", sa.String(length=32), nullable=True),
        sa.Column(
            "auto_closed", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("completed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("first_started_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("first_scored_at", sa.TIMESTAMP(timezone=True), nullable=True),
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
        sa.CheckConstraint(
            "confidence_bps IS NULL OR confidence_bps BETWEEN 0 AND 10000",
            name=op.f("ck_case_triage_confidence_bps_range"),
        ),
        sa.CheckConstraint(
            "posterior_bps IS NULL OR posterior_bps BETWEEN 0 AND 10000",
            name=op.f("ck_case_triage_posterior_bps_range"),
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
        "case_intent",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("hypothesis_id", sa.UUID(), nullable=True),
        sa.Column("agent_session_id", sa.UUID(), nullable=True),
        sa.Column("question", sa.String(length=200), nullable=False),
        sa.Column("supports_if", sa.Text(), nullable=False),
        sa.Column("refutes_if", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=True),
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
            name=op.f("fk_case_intent_agent_session_id_agent_session"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["case.id"],
            name=op.f("fk_case_intent_case_id_case"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["case_hypothesis.id"],
            name=op.f("fk_case_intent_hypothesis_id_case_hypothesis"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_intent_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_intent")),
    )
    op.create_index(
        "ix_case_intent_case",
        "case_intent",
        ["workspace_id", "case_id", "created_at"],
        unique=False,
    )
    op.create_index(op.f("ix_case_intent_id"), "case_intent", ["id"], unique=True)
    op.create_table(
        "case_triage_query",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("hypothesis_id", sa.UUID(), nullable=True),
        sa.Column("intent_id", sa.UUID(), nullable=True),
        sa.Column("agent_session_id", sa.UUID(), nullable=True),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("sql", sa.Text(), nullable=False),
        sa.Column(
            "columns",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "rows",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "row_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "truncated", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "duration_ms", sa.Integer(), server_default=sa.text("0"), nullable=False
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
            ["agent_session_id"],
            ["agent_session.id"],
            name=op.f("fk_case_triage_query_agent_session_id_agent_session"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["case.id"],
            name=op.f("fk_case_triage_query_case_id_case"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["case_hypothesis.id"],
            name=op.f("fk_case_triage_query_hypothesis_id_case_hypothesis"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["case_intent.id"],
            name=op.f("fk_case_triage_query_intent_id_case_intent"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_triage_query_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_triage_query")),
    )
    op.create_index(
        "ix_case_triage_query_case",
        "case_triage_query",
        ["workspace_id", "case_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_case_triage_query_id"), "case_triage_query", ["id"], unique=True
    )
    op.create_table(
        "case_fact",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("intent_id", sa.UUID(), nullable=True),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("citation_type", sa.String(length=32), nullable=False),
        sa.Column("citation_ref", sa.Text(), nullable=False),
        sa.Column("citation_key", sa.String(length=512), nullable=False),
        sa.Column(
            "cited", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("query_id", sa.UUID(), nullable=True),
        sa.Column("query_row_index", sa.Integer(), nullable=True),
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
            ["case_id"],
            ["case.id"],
            name=op.f("fk_case_fact_case_id_case"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["intent_id"],
            ["case_intent.id"],
            name=op.f("fk_case_fact_intent_id_case_intent"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["query_id"],
            ["case_triage_query.id"],
            name=op.f("fk_case_fact_query_id_case_triage_query"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_fact_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_fact")),
        sa.UniqueConstraint("case_id", "citation_key", name="uq_case_fact_citation"),
    )
    op.create_index(
        "ix_case_fact_case",
        "case_fact",
        ["workspace_id", "case_id", "created_at"],
        unique=False,
    )
    op.create_index(op.f("ix_case_fact_id"), "case_fact", ["id"], unique=True)
    op.create_table(
        "case_evidence",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("fact_id", sa.UUID(), nullable=False),
        sa.Column("hypothesis_id", sa.UUID(), nullable=False),
        sa.Column("stance", sa.String(length=32), nullable=False),
        sa.Column("level", sa.String(length=32), nullable=False),
        sa.Column("reasoning", sa.Text(), nullable=False),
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
            ["case_id"],
            ["case.id"],
            name=op.f("fk_case_evidence_case_id_case"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["fact_id"],
            ["case_fact.id"],
            name=op.f("fk_case_evidence_fact_id_case_fact"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["case_hypothesis.id"],
            name=op.f("fk_case_evidence_hypothesis_id_case_hypothesis"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_evidence_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_evidence")),
        sa.UniqueConstraint(
            "fact_id", "hypothesis_id", name="uq_case_evidence_fact_hypothesis"
        ),
    )
    op.create_index(
        "ix_case_evidence_case",
        "case_evidence",
        ["workspace_id", "case_id"],
        unique=False,
    )
    op.create_index(
        "ix_case_evidence_hypothesis",
        "case_evidence",
        ["hypothesis_id"],
        unique=False,
    )
    op.create_index(op.f("ix_case_evidence_id"), "case_evidence", ["id"], unique=True)
    for table in _TABLES:
        op.execute(enable_workspace_table_rls(table))


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.execute(disable_workspace_table_rls(table))
        op.drop_table(table)
