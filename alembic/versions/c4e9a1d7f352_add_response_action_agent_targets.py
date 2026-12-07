"""Add response action agent targets.

Revision ID: c4e9a1d7f352
Revises: b7d2f4a81c63
Create Date: 2026-12-07 10:00:00.000000

Additive: nullable columns, check constraints widened to allow an agent
target, and new ones that pair each agent with a prompt. An agent preset that a
response action points at cannot be deleted, so the foreign keys take no action
on delete. Every row the previous app version writes still satisfies them, so it
keeps running against the migrated schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "c4e9a1d7f352"
down_revision: str | None = "b7d2f4a81c63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTION = "response_action"
_CALLS = ("revert", "check")
# Column prefix of the run, revert and check targets
_TARGETS = ("", "revert_", "check_")

_KIND_TARGET = (
    "(kind = 'workflow' AND workflow_id IS NOT NULL AND action_name IS NULL)"
    " OR (kind = 'action' AND action_name IS NOT NULL AND workflow_id IS NULL)"
)
_AGENT_KIND_TARGET = (
    " OR (kind = 'agent' AND agent_preset_id IS NOT NULL"
    " AND workflow_id IS NULL AND action_name IS NULL)"
)


def _replace_check(name: str, condition: str) -> None:
    constraint = op.f(f"ck_response_action_{name}")
    op.drop_constraint(constraint, _ACTION, type_="check")
    op.create_check_constraint(constraint, _ACTION, condition)


def upgrade() -> None:
    for prefix in _TARGETS:
        column = f"{prefix}agent_preset_id"
        op.add_column(
            _ACTION,
            sa.Column(column, postgresql.UUID(as_uuid=True), nullable=True),
        )
        op.add_column(_ACTION, sa.Column(f"{prefix}prompt", sa.Text(), nullable=True))
        op.create_foreign_key(
            op.f(f"fk_response_action_{column}_agent_preset"),
            _ACTION,
            "agent_preset",
            [column],
            ["id"],
        )
        op.create_index(op.f(f"ix_response_action_{column}"), _ACTION, [column])
        # An agent target has a prompt, and nothing else does
        op.create_check_constraint(
            op.f(f"ck_response_action_{prefix}agent_prompt"),
            _ACTION,
            f"({column} IS NULL) = ({prefix}prompt IS NULL)",
        )
    _replace_check("kind_target", _KIND_TARGET + _AGENT_KIND_TARGET)
    for call in _CALLS:
        _replace_check(
            f"{call}_target",
            f"num_nonnulls({call}_workflow_id, {call}_action_name,"
            f" {call}_agent_preset_id) <= 1",
        )


def downgrade() -> None:
    # The previous schema cannot hold an agent target, and dropping the
    # columns would silently delete them
    in_use = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM response_action WHERE kind = 'agent'"
            " OR revert_agent_preset_id IS NOT NULL"
            " OR check_agent_preset_id IS NOT NULL)"
        )
    )
    if in_use:
        raise RuntimeError(
            "Response actions run, revert or check with an agent. Remove those"
            " agent targets before downgrading."
        )
    for call in _CALLS:
        _replace_check(
            f"{call}_target",
            f"{call}_workflow_id IS NULL OR {call}_action_name IS NULL",
        )
    _replace_check("kind_target", _KIND_TARGET)
    for prefix in reversed(_TARGETS):
        column = f"{prefix}agent_preset_id"
        op.drop_constraint(
            op.f(f"ck_response_action_{prefix}agent_prompt"), _ACTION, type_="check"
        )
        op.drop_index(op.f(f"ix_response_action_{column}"), table_name=_ACTION)
        op.drop_constraint(
            op.f(f"fk_response_action_{column}_agent_preset"),
            _ACTION,
            type_="foreignkey",
        )
        op.drop_column(_ACTION, f"{prefix}prompt")
        op.drop_column(_ACTION, column)
