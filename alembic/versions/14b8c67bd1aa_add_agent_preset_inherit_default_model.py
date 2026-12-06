"""Allow agent presets to inherit the workspace/organization default model.

Adds `inherit_default_model` (non-null boolean defaulting to `false`) to
`agent_preset` and `agent_preset_version`.

Expand-only compatibility: `model_name` and `model_provider` remain NOT NULL so
previous-version pods can keep reading every preset written during a rolling
deploy or application rollback (inheriting rows store the documented
`__workspace_default__` sentinel and treat `inherit_default_model` as the
source of truth). Dropping NOT NULL can happen in a later contract migration.

Revision ID: 14b8c67bd1aa
Revises: a9c3e5f17b24
Create Date: 2026-12-06 00:45:30.801646
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "14b8c67bd1aa"
down_revision: str | None = "a9c3e5f17b24"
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


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    bind = op.get_bind()
    for table in ("agent_preset", "agent_preset_version"):
        incompatible = bind.execute(
            sa.text(
                f"SELECT 1 FROM {table} WHERE inherit_default_model IS TRUE LIMIT 1"
            )
        ).first()
        if incompatible is not None:
            raise NotImplementedError(
                f"Cannot downgrade while {table} contains rows with "
                "inherit_default_model = true: dropping the column would leave "
                "those rows storing the '__workspace_default__' compatibility "
                "sentinel as a literal model name/provider. Application "
                "rollback does not require a database downgrade; if a database "
                "downgrade is required, restore from backup/snapshot or assign "
                "explicit models to those presets first. No rows were modified."
            )
    for table in ("agent_preset_version", "agent_preset"):
        op.drop_column(table, "inherit_default_model")
