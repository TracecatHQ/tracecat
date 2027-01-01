"""The triage agent's forced final answer and its deterministic validation.

The agent ends a run with one structured answer: a verdict, a probability, a
summary and the hypotheses behind them, each citing tool calls of the run.
Nothing in the answer is trusted as written. A cited call must be a real
call of the run and a named argument must exist in its stored arguments;
what analysts see is always the stored value, never the model's retyping.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tracecat.cases.enums import CaseVerdict
from tracecat.exceptions import TracecatValidationError
from tracecat.triage.constants import (
    BPS_SCALE,
    MAX_ANSWER_HYPOTHESES,
    MAX_EXPLANATION_CHARS,
    MAX_HYPOTHESIS_TOOL_CALLS,
    MAX_INPUT_LABEL_CHARS,
    MAX_RESULT_SUMMARY_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_TOOL_CALL_HIGHLIGHTS,
    VERDICT_BENIGN,
    VERDICT_MALICIOUS,
)
from tracecat.triage.enums import (
    HypothesisKind,
    HypothesisStatus,
    MitreTactic,
    ToolCallStance,
)
from tracecat.triage.mitre import parent_technique_id, validate_mitre
from tracecat.triage.paths import PathError, normalize_path, resolve_path
from tracecat.triage.tool_calls import parse_tool_call_ref, tool_call_ref

MAX_ANSWER_PROBLEMS = 20
_FENCE_RE = re.compile(r"^```(?:json)?\s*(?P<body>.*?)\s*```$", re.DOTALL)
_TITLE_CHARS = 255

_ANSWERED_STATUSES = [
    HypothesisStatus.SUPPORTED.value,
    HypothesisStatus.REFUTED.value,
    HypothesisStatus.INCONCLUSIVE.value,
]

# A JSON Schema is an open-ended document, so it stays an untyped dictionary.
# Written out flat (no $ref, no length limits) so every provider's structured
# output mode accepts it; lengths are enforced by cutting, not rejecting.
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
        "summary": {
            "type": "string",
            "description": "Two or three sentences on what you found.",
        },
        "hypotheses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": [kind.value for kind in HypothesisKind],
                    },
                    "status": {"type": "string", "enum": _ANSWERED_STATUSES},
                    "explanation": {
                        "type": "string",
                        "description": "One line: why it has this status.",
                    },
                    "mitre_tactic": {
                        "type": "string",
                        "enum": [tactic.value for tactic in MitreTactic],
                    },
                    "mitre_technique": {
                        "type": "string",
                        "description": "Parent technique ID such as T1059.",
                    },
                    "analyst_hypothesis": {
                        "type": "integer",
                        "description": "Number of the analyst hypothesis this "
                        "answers. Omit for your own hypotheses.",
                    },
                    "tool_calls": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "tool_call": {
                                    "type": "string",
                                    "description": "The id attached to the "
                                    "call's result, such as c3.",
                                },
                                "stance": {
                                    "type": "string",
                                    "enum": [s.value for s in ToolCallStance],
                                },
                                "input_path": {
                                    "type": "string",
                                    "description": "Path into the call's "
                                    "arguments of its query or input, such "
                                    "as sql, query or iocs[0].",
                                },
                                "input_label": {
                                    "type": "string",
                                    "description": "Short name of that input, "
                                    "such as SQL, KQL, SPL or IOC.",
                                },
                                "result_summary": {
                                    "type": "string",
                                    "description": "One or two lines on what "
                                    "the result showed.",
                                },
                                "highlights": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Paths into the call's "
                                    "result of the rows or fields that "
                                    "mattered, such as [0] or [2].src_ip.",
                                },
                            },
                            "required": ["tool_call", "stance", "result_summary"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["title", "kind", "status", "explanation", "tool_calls"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "p_malicious", "summary", "hypotheses"],
    "additionalProperties": False,
}


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class _AnswerToolCall(_Model):
    tool_call: int | str
    stance: ToolCallStance
    input_path: str | None = Field(default=None)
    input_label: str | None = Field(default=None)
    result_summary: str = Field(default="")
    highlights: list[str] = Field(default_factory=list)


class _AnswerHypothesis(_Model):
    title: str = Field(min_length=1)
    kind: HypothesisKind
    status: Literal["supported", "refuted", "inconclusive"]
    explanation: str = Field(default="")
    mitre_tactic: str | None = Field(default=None)
    mitre_technique: str | None = Field(default=None)
    analyst_hypothesis: int | None = Field(default=None)
    tool_calls: list[_AnswerToolCall] = Field(default_factory=list)


class _Answer(_Model):
    verdict: Literal["malicious", "benign"]
    p_malicious: float = Field(ge=0, le=100)
    summary: str = Field(min_length=1)
    hypotheses: list[_AnswerHypothesis] = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class StoredToolCall:
    """What validation needs of one recorded call."""

    id: uuid.UUID
    seq: int
    arguments: Mapping[str, Any]
    result: object
    citable: bool = True
    """False for housekeeping and leads; see ``tool_calls.is_citable``."""


@dataclass(frozen=True, slots=True)
class ValidatedToolCall:
    tool_call_id: uuid.UUID
    stance: ToolCallStance
    input_path: str | None
    input_label: str | None
    result_summary: str
    highlights: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ValidatedHypothesis:
    title: str
    kind: HypothesisKind
    status: HypothesisStatus
    explanation: str
    mitre_tactic: MitreTactic | None
    mitre_technique: str | None
    analyst_hypothesis_id: uuid.UUID | None
    """The analyst's hypothesis this answers; None for the agent's own."""
    tool_calls: tuple[ValidatedToolCall, ...]


@dataclass(frozen=True, slots=True)
class ValidatedAnswer:
    verdict: CaseVerdict
    p_malicious_bps: int
    confidence_bps: int
    summary: str
    hypotheses: tuple[ValidatedHypothesis, ...]


class AnswerError(Exception):
    """The final answer is missing or invalid. ``problems`` says how."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _as_object(raw: object) -> Mapping[str, Any]:
    """The answer as a JSON object; a text answer is parsed, fences removed."""
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if (fenced := _FENCE_RE.match(text)) is not None:
            text = fenced.group("body")
        try:
            parsed = orjson.loads(text)
        except orjson.JSONDecodeError:
            parsed = None
        if isinstance(parsed, Mapping):
            return parsed
    raise AnswerError(["The final answer is not a JSON object"])


def _mitre(
    tactic: str | None, technique: str | None
) -> tuple[MitreTactic | None, str | None]:
    """The tactic and parent technique when they are valid ATT&CK, else dropped.

    MITRE is an optional label, so a bad one is removed rather than costing
    the run a correction.
    """
    try:
        known_tactic = MitreTactic(tactic) if tactic else None
    except ValueError:
        known_tactic = None
    parent = parent_technique_id(technique) if technique else None
    if parent is None:
        return known_tactic, None
    try:
        validate_mitre(None, parent)
    except TracecatValidationError:
        return known_tactic, None
    try:
        validate_mitre(known_tactic, parent)
    except TracecatValidationError:
        # The technique is real but under another tactic: keep the technique.
        return None, parent
    return known_tactic, parent


def _cut(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 3] + "..."


def _valid_highlights(result: object, paths: list[str]) -> tuple[str, ...]:
    """The highlight paths that resolve in the stored result; others are dropped.

    A stored result can be cut, so a path into a dropped row is not an
    error of the answer.
    """
    kept: dict[str, None] = {}
    for path in paths[:MAX_TOOL_CALL_HIGHLIGHTS]:
        try:
            resolve_path(result, path)
            kept[normalize_path(path)] = None
        except PathError:
            continue
    return tuple(kept)


def validate_answer(
    raw: object,
    *,
    tool_calls: Mapping[int, StoredToolCall],
    analyst_hypotheses: Mapping[int, uuid.UUID],
) -> ValidatedAnswer:
    """Check a final answer against what the run actually did.

    Args:
        raw: The turn's output: a JSON object, or text holding one.
        tool_calls: The run's recorded calls by their number.
        analyst_hypotheses: The analyst hypotheses the run was asked about,
            by the number each was given in the prompt.

    Raises:
        AnswerError: The answer is not an object of the right shape, its
            verdict contradicts its probability, it cites a call the run
            did not make, names an argument a call does not have, or leaves
            an analyst hypothesis unanswered.
    """
    try:
        answer = _Answer.model_validate(_as_object(raw))
    except ValidationError as e:
        raise AnswerError(
            [
                f"{'.'.join(str(part) for part in error['loc']) or 'answer'}: "
                f"{error['msg']}"
                for error in e.errors(include_url=False, include_input=False)
            ][:MAX_ANSWER_PROBLEMS]
        ) from e

    problems: list[str] = []
    malicious = answer.verdict == "malicious"
    if malicious and answer.p_malicious < 50:
        problems.append("verdict is malicious but p_malicious is below 50")
    if not malicious and answer.p_malicious > 50:
        problems.append("verdict is benign but p_malicious is above 50")
    if len(answer.hypotheses) > MAX_ANSWER_HYPOTHESES:
        problems.append(f"at most {MAX_ANSWER_HYPOTHESES} hypotheses are allowed")

    hypotheses: list[ValidatedHypothesis] = []
    answered: set[int] = set()
    for index, hypothesis in enumerate(answer.hypotheses[:MAX_ANSWER_HYPOTHESES]):
        where = f"hypotheses.{index}"
        analyst_id: uuid.UUID | None = None
        if (ref := hypothesis.analyst_hypothesis) is not None:
            if ref not in analyst_hypotheses:
                problems.append(
                    f"{where}.analyst_hypothesis: there is no analyst hypothesis {ref}"
                )
            elif ref in answered:
                problems.append(
                    f"{where}.analyst_hypothesis: analyst hypothesis {ref} is "
                    "answered twice"
                )
            else:
                answered.add(ref)
                analyst_id = analyst_hypotheses[ref]
        if len(hypothesis.tool_calls) > MAX_HYPOTHESIS_TOOL_CALLS:
            problems.append(
                f"{where}.tool_calls: at most {MAX_HYPOTHESIS_TOOL_CALLS} per hypothesis"
            )
        cited: dict[int, ValidatedToolCall] = {}
        for position, citation in enumerate(
            hypothesis.tool_calls[:MAX_HYPOTHESIS_TOOL_CALLS]
        ):
            at = f"{where}.tool_calls.{position}"
            seq = parse_tool_call_ref(citation.tool_call)
            stored = tool_calls.get(seq) if seq is not None else None
            if seq is None or stored is None:
                problems.append(
                    f"{at}.tool_call: this run made no tool call {citation.tool_call}"
                )
                continue
            if not stored.citable:
                problems.append(
                    f"{at}.tool_call: {tool_call_ref(seq)} is housekeeping or a "
                    "lead and cannot be cited; cite a call that checked this "
                    "case's own data"
                )
                continue
            if seq in cited:
                continue
            input_path: str | None = None
            if citation.input_path:
                try:
                    resolve_path(stored.arguments, citation.input_path)
                    input_path = normalize_path(citation.input_path)
                except PathError:
                    names = ", ".join(sorted(stored.arguments)) or "none"
                    problems.append(
                        f"{at}.input_path: {tool_call_ref(seq)} has no "
                        f"argument at '{_cut(citation.input_path, 80)}' "
                        f"(its arguments: {_cut(names, 200)})"
                    )
                    continue
            label = citation.input_label
            cited[seq] = ValidatedToolCall(
                tool_call_id=stored.id,
                stance=citation.stance,
                input_path=input_path,
                input_label=_cut(label, MAX_INPUT_LABEL_CHARS) if label else None,
                result_summary=_cut(citation.result_summary, MAX_RESULT_SUMMARY_CHARS),
                highlights=_valid_highlights(stored.result, citation.highlights),
            )
        tactic, technique = _mitre(hypothesis.mitre_tactic, hypothesis.mitre_technique)
        hypotheses.append(
            ValidatedHypothesis(
                title=_cut(hypothesis.title, _TITLE_CHARS),
                kind=hypothesis.kind,
                status=HypothesisStatus(hypothesis.status),
                explanation=_cut(hypothesis.explanation, MAX_EXPLANATION_CHARS),
                mitre_tactic=tactic,
                mitre_technique=technique,
                analyst_hypothesis_id=analyst_id,
                tool_calls=tuple(cited.values()),
            )
        )
    if missing := sorted(set(analyst_hypotheses) - answered):
        problems.append(
            "every analyst hypothesis needs one answer; missing: "
            + ", ".join(str(ref) for ref in missing)
        )
    if problems:
        raise AnswerError(problems[:MAX_ANSWER_PROBLEMS])

    p_malicious_bps = round(answer.p_malicious * BPS_SCALE / 100)
    return ValidatedAnswer(
        verdict=VERDICT_MALICIOUS if malicious else VERDICT_BENIGN,
        p_malicious_bps=p_malicious_bps,
        confidence_bps=p_malicious_bps if malicious else BPS_SCALE - p_malicious_bps,
        summary=_cut(answer.summary, MAX_SUMMARY_CHARS),
        hypotheses=tuple(hypotheses),
    )
