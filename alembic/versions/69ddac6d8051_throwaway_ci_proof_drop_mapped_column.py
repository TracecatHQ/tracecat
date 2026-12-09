"""Throwaway: drop a mapped column to prove the drop check fails on CI.

Revision ID: 69ddac6d8051
Revises: 5e1e22e46c31
Create Date: 2026-12-09 00:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "69ddac6d8051"
down_revision: str | None = "5e1e22e46c31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE agent_preset DROP COLUMN description")


def downgrade() -> None:
    raise NotImplementedError("Throwaway revision; never applied.")
