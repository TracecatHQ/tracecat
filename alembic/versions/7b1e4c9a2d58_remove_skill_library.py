"""remove skill library

Revision ID: 7b1e4c9a2d58
Revises: 3d7f2c1b9e40
Create Date: 2026-12-05 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "7b1e4c9a2d58"
down_revision: str | None = "3d7f2c1b9e40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The managed skill library is removed. Agents keep everything else; only
    # their library skill attachments and the workspace install rows are deleted.
    # Dropping the table also locks "workspace" through its foreign key. Take
    # that lock first so a concurrent workspace delete, which cascades into the
    # install table, waits instead of deadlocking with this migration.
    op.execute('LOCK TABLE "workspace" IN SHARE ROW EXCLUSIVE MODE')
    op.execute('DROP TABLE IF EXISTS "skill_library_install"')
    op.execute('ALTER TABLE "agent_preset" DROP COLUMN IF EXISTS "library_skills"')
    op.execute(
        'ALTER TABLE "agent_preset_version" DROP COLUMN IF EXISTS "library_skills"'
    )


def downgrade() -> None:
    raise NotImplementedError(
        "Database downgrade is unsupported: skill library installs and the "
        "library skills attached to agent presets and their versions are "
        "deleted and cannot be restored by this migration. Roll back the "
        "application only after restoring the database from a backup or snapshot."
    )
