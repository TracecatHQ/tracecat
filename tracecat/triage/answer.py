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
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import orjson
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from tracecat.cases.enums import CasePriority, CaseSeverity, CaseVerdict
from tracecat.exceptions import TracecatValidationError
from tracecat.triage.constants import (
    ANSWER_PRIORITIES,
    ANSWER_SEVERITIES,
    BPS_SCALE,
    MAX_ACTION_RATIONALE_CHARS,
    MAX_ACTION_TITLE_CHARS,
    MAX_ANSWER_ENTITIES,
    MAX_ANSWER_HYPOTHESES,
    MAX_CASE_DESCRIPTION_CHARS,
    MAX_ENTITY_VALUE_CHARS,
    MAX_EXPLANATION_CHARS,
    MAX_HYPOTHESIS_TOOL_CALLS,
    MAX_INPUT_LABEL_CHARS,
    MAX_QUESTION_CHARS,
    MAX_RECOMMENDED_ACTIONS,
    MAX_RESULT_SUMMARY_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_TOOL_CALL_HIGHLIGHTS,
    VERDICT_BENIGN,
    VERDICT_MALICIOUS,
)
from tracecat.triage.enums import (
    EntityRole,
    EntitySource,
    EntityType,
    HypothesisKind,
    HypothesisStatus,
    MitreTactic,
    ToolCallPart,
    ToolCallStance,
    ToolCallStatus,
    ToolResultKind,
)
from tracecat.triage.mitre import parent_technique_id, validate_mitre
from tracecat.triage.paths import (
    PathError,
    normalize_path,
    render_path,
    resolve_path,
)
from tracecat.triage.tool_calls import parse_tool_call_ref, tool_call_ref

MAX_ANSWER_PROBLEMS = 20
_FENCE_RE = re.compile(r"^```(?:json)?\s*(?P<body>.*?)\s*```$", re.DOTALL)
_TITLE_CHARS = 255

_ANSWERED_STATUSES = [
    HypothesisStatus.SUPPORTED.value,
    HypothesisStatus.REFUTED.value,
    HypothesisStatus.INCONCLUSIVE.value,
]

_STRING = {"type": "string"}
_STRINGS = {"type": "array", "items": _STRING}

# A JSON Schema is an open-ended document, so it stays an untyped dictionary.
# Written out flat (no $ref, no length limits) so every provider's structured
# output mode accepts it; lengths are enforced by cutting, not rejecting.
# Keys are short and undescribed on purpose: the schema is sent with every
# model call and the keys are repeated in every answer. The system prompt
# says what each one means.
FINAL_ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["malicious", "benign"]},
        "p_malicious": {"type": "number", "minimum": 0, "maximum": 100},
        "summary": _STRING,
        "description": _STRING,
        "severity": {
            "type": "string",
            "enum": [severity.value for severity in ANSWER_SEVERITIES],
        },
        "priority": {
            "type": "string",
            "enum": [priority.value for priority in ANSWER_PRIORITIES],
        },
        "hypotheses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": _STRING,
                    "kind": {
                        "type": "string",
                        "enum": [kind.value for kind in HypothesisKind],
                    },
                    "status": {"type": "string", "enum": _ANSWERED_STATUSES},
                    "why": _STRING,
                    "tactic": {
                        "type": "string",
                        "enum": [tactic.value for tactic in MitreTactic],
                    },
                    "technique": _STRING,
                    "knowledge_entry_id": _STRING,
                    "analyst": {"type": "integer"},
                    "calls": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": _STRING,
                                "stance": {
                                    "type": "string",
                                    "enum": [s.value for s in ToolCallStance],
                                },
                                "q": _STRING,
                                "input": _STRING,
                                "label": _STRING,
                                "result": _STRING,
                                "rows": _STRINGS,
                            },
                            "required": ["id", "stance", "result"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["title", "kind", "status", "why", "calls"],
                "additionalProperties": False,
            },
        },
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"title": _STRING, "why": _STRING},
                "required": ["title"],
                "additionalProperties": False,
            },
        },
        "entities": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": [kind.value for kind in EntityType],
                    },
                    "value": _STRING,
                    "role": {
                        "type": "string",
                        "enum": [role.value for role in EntityRole],
                    },
                    "calls": {"type": "array", "items": _STRING},
                },
                "required": ["type", "value"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "p_malicious", "summary", "hypotheses"],
    "additionalProperties": False,
}

_RETIRED_ENTRY_KEYS = ("knowledge_entry", "card", "card_id")


class _Model(BaseModel):
    # Each field also accepts its long name, so an answer that spells a key
    # out is not sent back for it.
    model_config = ConfigDict(
        extra="ignore", str_strip_whitespace=True, populate_by_name=True
    )


class _AnswerToolCall(_Model):
    tool_call: int | str = Field(validation_alias=AliasChoices("id", "tool_call"))
    stance: ToolCallStance
    question: str = Field(default="", validation_alias=AliasChoices("q", "question"))
    input_path: str | None = Field(
        default=None, validation_alias=AliasChoices("input", "input_path")
    )
    input_label: str | None = Field(
        default=None, validation_alias=AliasChoices("label", "input_label")
    )
    result_summary: str = Field(
        default="", validation_alias=AliasChoices("result", "result_summary")
    )
    highlights: list[str] = Field(
        default_factory=list, validation_alias=AliasChoices("rows", "highlights")
    )


class _AnswerAction(_Model):
    title: str = Field(min_length=1)
    rationale: str = Field(
        default="", validation_alias=AliasChoices("why", "rationale")
    )


class _AnswerEntity(_Model):
    type: EntityType
    value: str = Field(min_length=1)
    role: EntityRole | None = Field(default=None)
    calls: list[str] = Field(default_factory=list)
    """Ids of the calls the value was seen in; empty for the case payload."""


class _AnswerHypothesis(_Model):
    title: str = Field(min_length=1)
    kind: HypothesisKind
    status: Literal["supported", "refuted", "inconclusive"]
    explanation: str = Field(
        default="", validation_alias=AliasChoices("why", "explanation")
    )
    mitre_tactic: str | None = Field(
        default=None, validation_alias=AliasChoices("tactic", "mitre_tactic")
    )
    mitre_technique: str | None = Field(
        default=None, validation_alias=AliasChoices("technique", "mitre_technique")
    )
    knowledge_entry_id: str | None = Field(
        default=None,
    )
    analyst_hypothesis: int | None = Field(
        default=None, validation_alias=AliasChoices("analyst", "analyst_hypothesis")
    )
    tool_calls: list[_AnswerToolCall] = Field(
        default_factory=list, validation_alias=AliasChoices("calls", "tool_calls")
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_retired_entry_keys(cls, data: object) -> object:
        # A retired key would otherwise be ignored and the link silently lost.
        if isinstance(data, Mapping):
            for key in _RETIRED_ENTRY_KEYS:
                if key in data:
                    raise ValueError(
                        f"'{key}' is not a field; use 'knowledge_entry_id'"
                    )
        return data


class _Answer(_Model):
    verdict: Literal["malicious", "benign"]
    p_malicious: float = Field(ge=0, le=100)
    summary: str = Field(min_length=1)
    description: str | None = Field(default=None)
    severity: CaseSeverity | None = Field(default=None)
    priority: CasePriority | None = Field(default=None)
    hypotheses: list[_AnswerHypothesis] = Field(min_length=1)
    recommended_actions: list[_AnswerAction] = Field(
        default_factory=list,
        validation_alias=AliasChoices("actions", "recommended_actions"),
    )
    entities: list[_AnswerEntity] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class StoredToolCall:
    """What validation needs of one recorded call."""

    id: uuid.UUID
    seq: int
    arguments: Mapping[str, Any]
    result: object
    citable: bool = True
    """False for housekeeping and leads; see ``tool_calls.is_citable``."""
    status: ToolCallStatus = ToolCallStatus.COMPLETED
    result_kind: ToolResultKind = ToolResultKind.OBJECT
    fetched: bool = True
    """False for a harness built-in: its result is the agent's own
    transform of data, not a read of an outside system."""


@dataclass(frozen=True, slots=True)
class ValidatedToolCall:
    tool_call_id: uuid.UUID
    stance: ToolCallStance
    question: str
    input_path: str | None
    input_label: str | None
    result_summary: str
    highlights: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RecommendedAction:
    title: str
    rationale: str


@dataclass(frozen=True, slots=True)
class ValidatedEntity:
    """An entity whose value was found in the case payload or a stored call."""

    type: EntityType
    value: str
    """The value as stored at the source, not as the agent typed it."""
    role: EntityRole | None
    source: EntitySource
    tool_call_id: uuid.UUID | None
    part: ToolCallPart | None
    path: str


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
    knowledge_entry_id: uuid.UUID | None = None
    """knowledge entry this hypothesis follows, when named and valid."""


@dataclass(frozen=True, slots=True)
class ValidatedAnswer:
    verdict: CaseVerdict
    p_malicious_bps: int
    confidence_bps: int
    summary: str
    hypotheses: tuple[ValidatedHypothesis, ...]
    recommended_actions: tuple[RecommendedAction, ...] = ()
    entities: tuple[ValidatedEntity, ...] = ()
    description: str | None = None
    """Case description the agent proposes; None to leave the case's."""
    severity: CaseSeverity | None = None
    priority: CasePriority | None = None
    verdict_supported: bool = False
    """A cited call that read an outside system backs the verdict: it
    supports a supported hypothesis of the verdict's kind, or refutes a
    refuted hypothesis of the other kind."""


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
    tactic: str | None, technique: str | None, *, tactic_required: bool = False
) -> tuple[MitreTactic | None, str | None]:
    """The tactic and parent technique when they are valid ATT&CK, else dropped.

    A bad label is removed rather than costing the run a correction. When
    the two disagree, the technique is kept, unless the tactic is required:
    then the tactic is kept and the technique dropped.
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
        if tactic_required and known_tactic is not None:
            return known_tactic, None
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


_STRUCTURED_KINDS = frozenset(
    {ToolResultKind.TABLE, ToolResultKind.OBJECT, ToolResultKind.LIST}
)


def _leaves(value: object, at: tuple[str | int, ...] = ()) -> Iterator[tuple[str, str]]:
    """Each leaf of a stored value as ``(path, text)``, in stored order."""
    match value:
        case Mapping():
            for key, item in value.items():
                yield from _leaves(item, (*at, str(key)))
        case list():
            for index, item in enumerate(value):
                yield from _leaves(item, (*at, index))
        case None:
            return
        case str():
            yield render_path(at), value
        case _:
            yield render_path(at), orjson.dumps(value, default=str).decode()


def _find(root: object, value: str) -> tuple[str, str] | None:
    """Where ``value`` is stored in ``root``, as ``(path, stored text)``.

    A field that holds exactly the value wins over one that only contains
    it, such as a command line or a query. Case is ignored.
    """
    wanted = value.lower()
    inside: tuple[str, str] | None = None
    for path, text in _leaves(root):
        lowered = text.lower()
        if lowered == wanted:
            return path, text
        if inside is None and (start := lowered.find(wanted)) >= 0:
            inside = path, text[start : start + len(value)]
    return inside


def _entity(
    entity: _AnswerEntity,
    *,
    payload: Mapping[str, Any],
    tool_calls: Mapping[int, StoredToolCall],
) -> ValidatedEntity:
    """Find where an entity's value is stored.

    The answer names the value and the calls it was seen in; the place is
    looked up here, so the answer cannot point at the wrong row. The calls
    it names are searched first (arguments, then result), then the case
    payload, then the run's other evidence calls.

    Raises:
        ValueError: The value is in none of them.
    """
    named = [
        seq for ref in entity.calls if (seq := parse_tool_call_ref(ref)) is not None
    ]
    others = [seq for seq in sorted(tool_calls) if seq not in named]

    def in_calls(seqs: Sequence[int]) -> ValidatedEntity | None:
        for seq in seqs:
            stored = tool_calls.get(seq)
            if (
                stored is None
                or not stored.citable
                or stored.status is not ToolCallStatus.COMPLETED
            ):
                continue
            for part, root in (
                (ToolCallPart.ARGUMENTS, stored.arguments),
                (ToolCallPart.RESULT, stored.result),
            ):
                if (found := _find(root, entity.value)) is not None:
                    return ValidatedEntity(
                        type=entity.type,
                        value=found[1][:MAX_ENTITY_VALUE_CHARS],
                        role=entity.role,
                        source=EntitySource.TOOL_CALL,
                        tool_call_id=stored.id,
                        part=part,
                        path=found[0],
                    )
        return None

    if (found := in_calls(named)) is not None:
        return found
    if (at := _find(payload, entity.value)) is not None:
        return ValidatedEntity(
            type=entity.type,
            value=at[1][:MAX_ENTITY_VALUE_CHARS],
            role=entity.role,
            source=EntitySource.PAYLOAD,
            tool_call_id=None,
            part=None,
            path=at[0],
        )
    if (found := in_calls(others)) is not None:
        return found
    raise ValueError(
        f"'{_cut(entity.value, 60)}' is not in the case payload or in the "
        "arguments or result of any call that can be cited; give the value "
        "exactly as it appears there, or leave the entity out"
    )


def validate_answer(
    raw: object,
    *,
    tool_calls: Mapping[int, StoredToolCall],
    analyst_hypotheses: Mapping[int, uuid.UUID],
    shown_knowledge_entry_ids: Collection[uuid.UUID] | None = None,
    payload: Mapping[str, Any] | None = None,
    lenient: bool = False,
) -> ValidatedAnswer:
    """Check a final answer against what the run actually did.

    Args:
        raw: The turn's output: a JSON object, or text holding one.
        tool_calls: The run's recorded calls by their number.
        analyst_hypotheses: The analyst hypotheses the run was asked about,
            by the number each was given in the prompt.
        payload: The case payload, for entities that point into it.
        lenient: Leave out an entity that is not where the answer says,
            and highlights that point at nothing, instead of rejecting the
            answer. Set for the correction turn, so a bad pointer to a
            display detail never costs the verdict.

    Raises:
        AnswerError: The answer is not an object of the right shape, its
            verdict contradicts its probability, it cites a call the run
            did not make or that failed, names an argument a call does not
            have, cites no call although the run made citable ones, marks
            a hypothesis against its verdict as supported, gives a
            malicious hypothesis no MITRE tactic, points an entity at a
            place it is not, or leaves an analyst hypothesis unanswered.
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
    # Answers to analyst hypotheses do not count against the cap: an analyst
    # may add more than the cap, and each still needs its answer.
    own = sum(1 for h in answer.hypotheses if h.analyst_hypothesis is None)
    if own > MAX_ANSWER_HYPOTHESES:
        problems.append(
            f"at most {MAX_ANSWER_HYPOTHESES} hypotheses of your own are allowed"
        )
    max_hypotheses = MAX_ANSWER_HYPOTHESES + len(analyst_hypotheses)

    hypotheses: list[ValidatedHypothesis] = []
    answered: set[int] = set()
    any_cited = False
    verdict_supported = False
    for index, hypothesis in enumerate(answer.hypotheses[:max_hypotheses]):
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
            if stored.status is not ToolCallStatus.COMPLETED:
                problems.append(
                    f"{at}.tool_call: {tool_call_ref(seq)} failed or did not "
                    "finish, so it shows nothing and cannot be cited"
                )
                continue
            if seq in cited:
                continue
            highlights = _valid_highlights(stored.result, citation.highlights)
            if (
                citation.highlights
                and not highlights
                and not lenient
                and stored.result_kind in _STRUCTURED_KINDS
            ):
                problems.append(
                    f"{at}.rows: none of these paths exists in the result of "
                    f"{tool_call_ref(seq)}; give paths such as [0] or "
                    "[0].field, or leave rows out"
                )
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
                question=_cut(citation.question, MAX_QUESTION_CHARS),
                input_path=input_path,
                input_label=_cut(label, MAX_INPUT_LABEL_CHARS) if label else None,
                result_summary=_cut(citation.result_summary, MAX_RESULT_SUMMARY_CHARS),
                highlights=highlights,
            )
            any_cited = True
            backs_verdict = (hypothesis.kind is HypothesisKind.MALICIOUS) == malicious
            if stored.fetched and (
                (
                    backs_verdict
                    and hypothesis.status == HypothesisStatus.SUPPORTED.value
                    and citation.stance is ToolCallStance.SUPPORTS
                )
                or (
                    not backs_verdict
                    and hypothesis.status == HypothesisStatus.REFUTED.value
                    and citation.stance is ToolCallStance.REFUTES
                )
            ):
                verdict_supported = True
        # An analyst's hypothesis keeps the mapping the analyst gave it.
        tactic_required = (
            hypothesis.kind is HypothesisKind.MALICIOUS
            and hypothesis.analyst_hypothesis is None
        )
        tactic, technique = _mitre(
            hypothesis.mitre_tactic,
            hypothesis.mitre_technique,
            tactic_required=tactic_required,
        )
        if tactic_required and tactic is None:
            problems.append(
                f"{where}.mitre_tactic: a malicious hypothesis needs a MITRE "
                "ATT&CK tactic"
            )
        knowledge_entry_id: uuid.UUID | None = None
        if hypothesis.knowledge_entry_id:
            try:
                parsed_entry_id = uuid.UUID(hypothesis.knowledge_entry_id)
            except ValueError:
                if not lenient:
                    problems.append(
                        f"{where}.knowledge_entry_id: '{_cut(hypothesis.knowledge_entry_id, 64)}' is not a "
                        "valid knowledge entry id"
                    )
            else:
                if (
                    shown_knowledge_entry_ids is not None
                    and parsed_entry_id not in shown_knowledge_entry_ids
                ):
                    if not lenient:
                        problems.append(
                            f"{where}.knowledge_entry_id: no knowledge entry '{parsed_entry_id}' "
                            "was returned by a knowledge search in this run"
                        )
                else:
                    knowledge_entry_id = parsed_entry_id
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
                knowledge_entry_id=knowledge_entry_id,
            )
        )
    supported_kinds = {
        hypothesis.kind
        for hypothesis in hypotheses
        if hypothesis.status is HypothesisStatus.SUPPORTED
    }
    if not malicious and HypothesisKind.MALICIOUS in supported_kinds:
        problems.append(
            "verdict is benign but a malicious hypothesis is marked supported"
        )
    if malicious and supported_kinds == {HypothesisKind.BENIGN}:
        problems.append(
            "verdict is malicious but only benign hypotheses are marked supported"
        )
    citable_calls = any(
        call.citable and call.status is ToolCallStatus.COMPLETED
        for call in tool_calls.values()
    )
    # A run that could read nothing citable may still answer from the case
    # alone; it is stored with no evidence and never closes a case.
    if citable_calls and not any_cited and not problems:
        problems.append(
            "the answer cites no tool call; cite the calls that decided the hypotheses"
        )
    if missing := sorted(set(analyst_hypotheses) - answered):
        problems.append(
            "every analyst hypothesis needs one answer; missing: "
            + ", ".join(str(ref) for ref in missing)
        )
    if len(answer.recommended_actions) > MAX_RECOMMENDED_ACTIONS:
        problems.append(
            f"at most {MAX_RECOMMENDED_ACTIONS} recommended actions are allowed"
        )
    if len(answer.entities) > MAX_ANSWER_ENTITIES:
        problems.append(f"at most {MAX_ANSWER_ENTITIES} entities are allowed")
    entities: dict[tuple[EntityType, str], ValidatedEntity] = {}
    for index, entity in enumerate(answer.entities[:MAX_ANSWER_ENTITIES]):
        try:
            found = _entity(entity, payload=payload or {}, tool_calls=tool_calls)
        except ValueError as e:
            if not lenient:
                problems.append(f"entities.{index}: {e}")
            continue
        entities.setdefault((found.type, found.value.lower()), found)
    if problems:
        raise AnswerError(problems[:MAX_ANSWER_PROBLEMS])

    p_malicious_bps = round(answer.p_malicious * BPS_SCALE / 100)
    return ValidatedAnswer(
        verdict=VERDICT_MALICIOUS if malicious else VERDICT_BENIGN,
        p_malicious_bps=p_malicious_bps,
        confidence_bps=p_malicious_bps if malicious else BPS_SCALE - p_malicious_bps,
        summary=_cut(answer.summary, MAX_SUMMARY_CHARS),
        hypotheses=tuple(hypotheses),
        recommended_actions=tuple(
            RecommendedAction(
                title=_cut(action.title, MAX_ACTION_TITLE_CHARS),
                rationale=_cut(action.rationale, MAX_ACTION_RATIONALE_CHARS),
            )
            for action in answer.recommended_actions
        ),
        entities=tuple(entities.values()),
        description=(
            _cut(answer.description, MAX_CASE_DESCRIPTION_CHARS)
            if answer.description
            else None
        ),
        severity=answer.severity if answer.severity in ANSWER_SEVERITIES else None,
        priority=answer.priority if answer.priority in ANSWER_PRIORITIES else None,
        verdict_supported=verdict_supported,
    )
