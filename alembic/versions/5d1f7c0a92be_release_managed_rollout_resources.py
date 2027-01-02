"""Release resources installed by managed rollouts.

Revision ID: 5d1f7c0a92be
Revises: c4b8e2f19a37
Create Date: 2027-01-02 12:00:00.000000

Managed rollouts are removed; the built-in content pack is the only source of
managed resources. A resource a rollout installed would otherwise stay locked
with nothing left to update or release it. This deletes only its ownership
records, so the resource itself stays and becomes an ordinary, editable one.
Content pack rows are untouched.

The rollout tables and ``managed_resource.rollout_id`` stay for one more
release, because the previous app version still reads them while this runs.
"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5d1f7c0a92be"
down_revision: str | None = "c4b8e2f19a37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    conn = op.get_bind()
    previous = conn.execute(
        sa.text("SELECT current_setting('app.rls_bypass', true)")
    ).scalar()
    conn.execute(sa.text("SELECT set_config('app.rls_bypass', 'on', true)"))
    released = conn.execute(
        sa.text(
            "DELETE FROM managed_resource"
            " WHERE NOT starts_with(source_id, 'content_pack:')"
        )
    ).rowcount
    conn.execute(
        sa.text(
            """
            DELETE FROM managed_preset_skill_binding AS binding
            WHERE NOT EXISTS (
                SELECT 1 FROM managed_resource AS owner
                WHERE owner.workspace_id = binding.workspace_id
                  AND owner.resource_type = 'agent_preset'
                  AND owner.local_id = binding.preset_id
            )
            """
        )
    )
    # The sync mappings of rollouts; customer Git sync never reads them.
    conn.execute(
        sa.text(
            "DELETE FROM workspace_sync_resource_mapping WHERE provider = 'managed'"
        )
    )
    conn.execute(
        sa.text("SELECT set_config('app.rls_bypass', :previous, true)"),
        {"previous": previous or "off"},
    )
    if released:
        logger.warning(
            "Released %d resources installed by managed rollouts; they are now"
            " ordinary editable resources",
            released,
        )


def downgrade() -> None:
    """Leave the schema as it is, since ``upgrade`` did not change it.

    Ownership records are not recreated, so released resources stay editable.
    To restore them, restore the database from a backup taken before the upgrade.
    """
    logger.warning(
        "Resources released from managed rollouts stay unmanaged; restore a backup"
        " taken before the upgrade to recover their ownership records"
    )
