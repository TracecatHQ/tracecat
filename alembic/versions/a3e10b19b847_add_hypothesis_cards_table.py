"""add hypothesis cards table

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
        "hypothesis_card",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "guidance",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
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
        sa.Column(
            "entities",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("level", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column(
            "search_tsv",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('pg_catalog.simple', "
                "coalesce(title, '') || ' ' || coalesce(description, '') || ' ' "
                "|| coalesce(guidance, ''))",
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
        "ix_hypothesis_card_technique",
        "hypothesis_card",
        ["workspace_id", "mitre_technique"],
        unique=False,
    )
    op.create_index(
        "ix_hypothesis_card_search_tsv",
        "hypothesis_card",
        ["search_tsv"],
        unique=False,
        postgresql_using="gin",
    )
    op.execute(enable_workspace_table_rls("hypothesis_card"))

    op.add_column(
        "case_hypothesis",
        sa.Column("card_id", sa.UUID(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_case_hypothesis_card_id_hypothesis_card"),
        "case_hypothesis",
        "hypothesis_card",
        ["card_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_case_hypothesis_card",
        "case_hypothesis",
        ["workspace_id", "card_id"],
        unique=False,
    )

    op.add_column(
        "case_triage_settings",
        sa.Column(
            "search_hypothesis_cards",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("case_triage_settings", "search_hypothesis_cards")
    op.drop_index("ix_case_hypothesis_card", table_name="case_hypothesis")
    op.drop_constraint(
        op.f("fk_case_hypothesis_card_id_hypothesis_card"),
        "case_hypothesis",
        type_="foreignkey",
    )
    op.drop_column("case_hypothesis", "card_id")
    op.execute(disable_workspace_table_rls("hypothesis_card"))
    op.drop_table("hypothesis_card")
