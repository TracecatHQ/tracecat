"""Allow agent presets to inherit the workspace/organization default model.

Adds `inherit_default_model` (non-null boolean defaulting to `false`) to
`agent_preset` and `agent_preset_version`.

Expand-only compatibility: `model_name` and `model_provider` remain NOT NULL so
previous-version pods can keep reading every preset written during a rolling
deploy or application rollback (inheriting rows store the documented
`__workspace_default__` sentinel and treat `inherit_default_model` as the
source of truth). Dropping NOT NULL can happen in a later contract migration.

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


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in ("agent_preset_version", "agent_preset"):
        op.drop_column(table, "inherit_default_model")
