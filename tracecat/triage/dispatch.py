"""Starts the triage run for a case.

The service layer calls ``dispatch_triage`` after the ``case_triage`` row is
committed as pending. The runner plugs in behind this function.
"""

from __future__ import annotations

import uuid

from tracecat.auth.types import Role
from tracecat.logger import logger
from tracecat.triage.enums import TriageTrigger


async def dispatch_triage(
    role: Role, case_id: uuid.UUID, trigger: TriageTrigger
) -> None:
    """Start the triage run of a case whose ``case_triage`` row is pending."""
    logger.info(
        "Case triage requested",
        case_id=str(case_id),
        workspace_id=str(role.workspace_id),
        trigger=trigger.value,
    )
