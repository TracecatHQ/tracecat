"""Throwaway: add a nullable column to prove the drop check runs on CI.

Revision ID: 5e1e22e46c31
Revises: e209ba9dfa6e
Create Date: 2026-12-09 00:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "5e1e22e46c31"
down_revision: str | None = "e209ba9dfa6e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_preset", sa.Column("ci_proof_note", sa.String()))


def downgrade() -> None:
    op.drop_column("agent_preset", "ci_proof_note")
