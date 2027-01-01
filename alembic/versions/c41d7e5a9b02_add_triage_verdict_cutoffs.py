"""add triage verdict cut-offs and the agent's raw pick

Revision ID: c41d7e5a9b02
Revises: a3e10b19b847
Create Date: 2027-01-01 08:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c41d7e5a9b02"
down_revision: str | None = "a3e10b19b847"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CUTOFFS = ("malicious_min_confidence_bps", "benign_min_confidence_bps")


def upgrade() -> None:
    for column in _CUTOFFS:
        op.add_column(
            "case_triage_settings",
            sa.Column(
                column, sa.Integer(), server_default=sa.text("9000"), nullable=False
            ),
        )
        op.create_check_constraint(
            op.f(f"ck_case_triage_settings_{column}_range"),
            "case_triage_settings",
            f"{column} BETWEEN 5000 AND 10000",
        )
    op.add_column(
        "case_triage_settings",
        sa.Column(
            "needs_review_verdicts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("""'["suspicious", "unknown"]'::jsonb"""),
            nullable=False,
        ),
    )
    op.add_column(
        "case_triage",
        sa.Column("triage_class", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "case_triage",
        sa.Column(
            "needs_review",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "case_triage",
        sa.Column(
            "verdict_mapping",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "case_triage",
        sa.Column(
            "closed_outside_auto_close",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    # Until now the saved verdict was the pick itself.
    op.execute(
        """
        UPDATE case_triage
        SET triage_class = CASE triage_verdict
            WHEN 'true_positive' THEN 'malicious'
            WHEN 'benign' THEN 'benign'
        END
        WHERE triage_verdict IS NOT NULL
        """
    )


def downgrade() -> None:
    op.drop_column("case_triage", "closed_outside_auto_close")
    op.drop_column("case_triage", "verdict_mapping")
    op.drop_column("case_triage", "needs_review")
    op.drop_column("case_triage", "triage_class")
    op.drop_column("case_triage_settings", "needs_review_verdicts")
    for column in _CUTOFFS:
        op.drop_constraint(
            op.f(f"ck_case_triage_settings_{column}_range"),
            "case_triage_settings",
            type_="check",
        )
        op.drop_column("case_triage_settings", column)
