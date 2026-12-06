"""Allow agent presets to inherit the workspace/organization default model.

Adds `inherit_default_model` (non-null boolean defaulting to `false`) and makes
`model_name` and `model_provider` nullable on `agent_preset` and
`agent_preset_version`. Existing rows and writes from the previous app version
keep `inherit_default_model = false` with non-null model fields.

Revision ID: 14b8c67bd1aa
Revises: c4e1a7d93b52
Create Date: 2026-12-06 00:45:30.801646
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "14b8c67bd1aa"
down_revision: str | None = "c4e1a7d93b52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in ("agent_preset", "agent_preset_version"):
        op.add_column(
            table,
            sa.Column(
                "inherit_default_model",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
        )
        op.alter_column(
            table,
            "model_name",
            existing_type=sa.String(length=120),
            nullable=True,
        )
        op.alter_column(
            table,
            "model_provider",
            existing_type=sa.String(length=120),
            nullable=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("agent_preset", "agent_preset_version"):
        incompatible = bind.execute(
            sa.text(
                f"SELECT 1 FROM {table} "
                "WHERE inherit_default_model IS TRUE "
                "OR model_name IS NULL "
                "OR model_provider IS NULL "
                "LIMIT 1"
            )
        ).first()
        if incompatible is not None:
            raise NotImplementedError(
                f"Cannot downgrade while {table} contains rows inheriting the "
                "default model or with NULL model fields: the previous schema "
                "requires non-null model_name and model_provider. Restore the "
                "database from a backup or snapshot before rolling the "
                "application back, or assign explicit models to those presets "
                "first. No rows have been modified by this migration."
            )

    for table in ("agent_preset_version", "agent_preset"):
        op.alter_column(
            table,
            "model_provider",
            existing_type=sa.String(length=120),
            nullable=False,
        )
        op.alter_column(
            table,
            "model_name",
            existing_type=sa.String(length=120),
            nullable=False,
        )
        op.drop_column(table, "inherit_default_model")
