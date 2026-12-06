"""Add package scoping and workspace eligibility fields for managed content pack.

Expand-only migration:
- Adds ``managed_resource.package`` (non-null VARCHAR(64) defaulting to
  ``'managed_rollout'``) and a concurrent ``(workspace_id, package)`` index so
  Cloud rollouts and the single-tenant OSS built-in content pack share the
  managed-resource lock/detach machinery while staying strictly scoped.
- Adds ``workspace.content_pack_auto_install_eligible`` (non-null BOOLEAN with
  DB ``server_default=false`` and ORM ``default=True``). Existing workspaces —
  and any workspace created by an old pod mid-deploy — receive ``false`` and
  use the explicit "Install built-in resources" action (accepted).
- Adds ``workspace.content_pack_blocked_version`` (nullable VARCHAR(64)) to
  persist collision/failure markers per pack version and prevent automatic GET
  retry loops.

Revision ID: c4e8a2f79b13
Revises: 14b8c67bd1aa
Create Date: 2026-12-06 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e8a2f79b13"
down_revision: str | None = "14b8c67bd1aa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PACKAGE_INDEX = "ix_managed_resource_workspace_package"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "managed_resource",
        sa.Column(
            "package",
            sa.String(length=64),
            server_default=sa.text("'managed_rollout'"),
            nullable=False,
        ),
    )
    op.add_column(
        "workspace",
        sa.Column(
            "content_pack_auto_install_eligible",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "workspace",
        sa.Column(
            "content_pack_blocked_version",
            sa.String(length=64),
            nullable=True,
        ),
    )
    with op.get_context().autocommit_block():
        # A failed concurrent build leaves an invalid index; rebuild cleanly on retry.
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_PACKAGE_INDEX}"')
        op.execute(
            f'CREATE INDEX CONCURRENTLY "{_PACKAGE_INDEX}" '
            "ON managed_resource (workspace_id, package)"
        )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    bind = op.get_bind()
    has_content_pack = bind.execute(
        sa.text("SELECT 1 FROM managed_resource WHERE package = 'content_pack' LIMIT 1")
    ).first()
    if has_content_pack is not None:
        raise NotImplementedError(
            "Cannot downgrade while managed_resource contains rows with "
            "package = 'content_pack': dropping the package column would "
            "expose built-in content-pack resources to managed rollout deletes. "
            "Application rollback does not require a database downgrade; "
            "restore from backup/snapshot or remove content-pack managed rows "
            "first. No rows were modified."
        )
    with op.get_context().autocommit_block():
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_PACKAGE_INDEX}"')
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("workspace", "content_pack_blocked_version")
    op.drop_column("workspace", "content_pack_auto_install_eligible")
    op.drop_column("managed_resource", "package")
