"""add knowledge entry table

Revision ID: a3e10b19b847
Revises: a375fb7716e0
Create Date: 2027-01-01 07:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

# revision identifiers, used by Alembic.
revision: str = "a3e10b19b847"
down_revision: str | None = "a375fb7716e0"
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

    op.add_column(
        "case_hypothesis",
        sa.Column("knowledge_entry_id", sa.UUID(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_case_hypothesis_knowledge_entry_id_knowledge_entry"),
        "case_hypothesis",
        "knowledge_entry",
        ["knowledge_entry_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_case_hypothesis_knowledge_entry",
        "case_hypothesis",
        ["workspace_id", "knowledge_entry_id"],
        unique=False,
    )

    op.add_column(
        "case_triage_settings",
        sa.Column(
            "search_knowledge_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("case_triage_settings", "search_knowledge_enabled")
    op.drop_index("ix_case_hypothesis_knowledge_entry", table_name="case_hypothesis")
    op.drop_constraint(
        op.f("fk_case_hypothesis_knowledge_entry_id_knowledge_entry"),
        "case_hypothesis",
        type_="foreignkey",
    )
    op.drop_column("case_hypothesis", "knowledge_entry_id")
    op.execute(disable_workspace_table_rls("knowledge_entry"))
    op.drop_table("knowledge_entry")
