"""Eval-only switch between triage agent arms. Not a product setting.

``TRACECAT__TRIAGE_EVAL_ARM`` is read once per process. Unset (the default)
leaves the triage run exactly as shipped.

- ``plain``: only ``describe_telemetry`` and ``execute_sql``, a minimal prompt.
- ``hypotheses``: the full tool set and prompt with the engine's score hidden.
- ``engine``: the product path.

Every arm ends with the same forced structured answer, and past-hypothesis
search is off in every arm because it leaks cases of the same benchmark run.
"""

from __future__ import annotations

import os
from enum import StrEnum
from typing import Any


class EvalArm(StrEnum):
    PLAIN = "plain"
    HYPOTHESES = "hypotheses"
    ENGINE = "engine"


EVAL_ARM: EvalArm | None = (
    EvalArm(value) if (value := os.environ.get("TRACECAT__TRIAGE_EVAL_ARM")) else None
)

# A JSON Schema is an open-ended document, so it stays an untyped dictionary.
FINAL_ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["malicious", "benign"]},
        "p_malicious": {
            "type": "number",
            "minimum": 0,
            "maximum": 100,
            "description": "Probability from 0 to 100 that the case is malicious.",
        },
    },
    "required": ["verdict", "p_malicious"],
    "additionalProperties": False,
}

FINAL_ANSWER_INSTRUCTION = (
    "Your final answer is a JSON object with exactly two fields: `verdict`, "
    "either `malicious` or `benign` (there is no other option; pick the more "
    "likely one), and `p_malicious`, your probability from 0 to 100 that the "
    "case is malicious."
)
