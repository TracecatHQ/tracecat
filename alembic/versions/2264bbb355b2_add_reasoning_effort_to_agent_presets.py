"""Add nullable reasoning_effort on presets and models.dev match columns on agent_catalog.

Expand-only:
- agent_preset and agent_preset_version gain nullable reasoning_effort
  (server_default 'high', backfilled to 'off' where enable_thinking is false)
  with a bidirectional trigger keeping enable_thinking and reasoning_effort in
  sync for both old and new writers during rollout.
- agent_catalog gains matched_model_id and match_suggestions_dismissed
  so custom-provider models.dev matches persist separately from model_metadata.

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

SYNC_TABLES = ("agent_preset", "agent_preset_version")
# Names both the trigger function and the trigger on each table.
SYNC_NAME = "sync_reasoning_effort_from_enable_thinking"

# Keep enable_thinking and reasoning_effort consistent across old and new writers:
# - Old writers omit reasoning_effort on INSERT so server_default ('high') fills it;
#   enable_thinking = false is then mapped to 'off', agreeing with the backfill.
# - New writers always pass reasoning_effort explicitly (NULL for model default,
#   'off' to disable, or a named level); 'off' sets enable_thinking = false.
# - On UPDATE, changing reasoning_effort updates enable_thinking and vice versa.
SYNC_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {SYNC_NAME}()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.reasoning_effort = 'off' THEN
            NEW.enable_thinking := FALSE;
        ELSIF NOT NEW.enable_thinking THEN
            IF NEW.reasoning_effort IS NULL OR NEW.reasoning_effort = 'high' THEN
                NEW.reasoning_effort := 'off';
            ELSE
                NEW.enable_thinking := TRUE;
            END IF;
        END IF;
    ELSIF NEW.reasoning_effort IS DISTINCT FROM OLD.reasoning_effort THEN
        NEW.enable_thinking := NEW.reasoning_effort IS DISTINCT FROM 'off';
    ELSIF NEW.enable_thinking IS DISTINCT FROM OLD.enable_thinking THEN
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
    for table in SYNC_TABLES:
        op.add_column(
            table,
            sa.Column(
                "reasoning_effort",
                sa.String(length=16),
                nullable=True,
                server_default=sa.text("'high'"),
            ),
        )
        op.execute(
            f"UPDATE {table} SET reasoning_effort = 'off' WHERE NOT enable_thinking"
        )
    op.execute(SYNC_FUNCTION_SQL)
    for table in SYNC_TABLES:
        op.execute(
            f"CREATE TRIGGER {SYNC_NAME} BEFORE INSERT OR UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {SYNC_NAME}()"
        )
    op.add_column(
        "agent_catalog",
        sa.Column("matched_model_id", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "agent_catalog",
        sa.Column(
            "match_suggestions_dismissed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("agent_catalog", "match_suggestions_dismissed")
    op.drop_column("agent_catalog", "matched_model_id")
    for table in SYNC_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {SYNC_NAME} ON {table}")
        op.drop_column(table, "reasoning_effort")
    op.execute(f"DROP FUNCTION IF EXISTS {SYNC_NAME}()")
