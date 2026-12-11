"""Add nullable reasoning_effort on presets and models.dev match columns on agent_catalog.

Expand-only:
- agent_preset and agent_preset_version gain nullable reasoning_effort,
  backfilled from enable_thinking (true -> high, false -> off) with a trigger
  keeping older enable_thinking writes in sync.
- agent_catalog gains nullable matched_base_model and matched_base_model_source
  so custom-provider models.dev links persist separately from model_metadata.

Revision ID: 2264bbb355b2
Revises: c4e7a2d91b05
Create Date: 2026-12-11 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "2264bbb355b2"
down_revision: str | None = "c4e7a2d91b05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("agent_preset", "agent_preset_version")
# Names both the trigger function and the trigger on each table.
_SYNC_NAME = "sync_reasoning_effort_from_enable_thinking"

# Writers that set only enable_thinking still change the level the agent runs.
_SYNC_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {_SYNC_NAME}()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NOT NEW.enable_thinking AND NEW.reasoning_effort IS DISTINCT FROM 'off' THEN
            NEW.reasoning_effort := 'off';
        END IF;
    ELSIF NEW.enable_thinking IS DISTINCT FROM OLD.enable_thinking
        AND NEW.reasoning_effort IS NOT DISTINCT FROM OLD.reasoning_effort THEN
        NEW.reasoning_effort := CASE WHEN NEW.enable_thinking THEN 'high' ELSE 'off' END;
    END IF;
    RETURN NEW;
END;
$$
"""


def upgrade() -> None:
    # Each ADD COLUMN takes a brief ACCESS EXCLUSIVE lock; fail fast rather
    # than queue preset reads behind a long-running transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column(
                "reasoning_effort",
                sa.String(length=16),
                nullable=True,
            ),
        )
        op.execute(
            f"UPDATE {table} SET reasoning_effort = "
            "CASE WHEN enable_thinking THEN 'high' ELSE 'off' END"
        )
    op.execute(_SYNC_FUNCTION_SQL)
    for table in _TABLES:
        op.execute(
            f"CREATE TRIGGER {_SYNC_NAME} BEFORE INSERT OR UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {_SYNC_NAME}()"
        )
    op.add_column(
        "agent_catalog",
        sa.Column("matched_base_model", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "agent_catalog",
        sa.Column("matched_base_model_source", sa.String(length=16), nullable=True),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("agent_catalog", "matched_base_model_source")
    op.drop_column("agent_catalog", "matched_base_model")
    for table in _TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {_SYNC_NAME} ON {table}")
        op.drop_column(table, "reasoning_effort")
    op.execute(f"DROP FUNCTION IF EXISTS {_SYNC_NAME}()")
