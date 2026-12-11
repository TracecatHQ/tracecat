"""Arguments of the revert and check calls of a response action."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Any

from lark import Token, Tree, Visitor

from tracecat.exceptions import TracecatExpressionError, TracecatValidationError
from tracecat.expressions import patterns
from tracecat.expressions.common import ExprContext, eval_jsonpath
from tracecat.expressions.eval import eval_templated_object
from tracecat.expressions.parser.core import parser
from tracecat.parse import traverse_expressions
from tracecat.response_actions.enums import ResponseActionCallKind
from tracecat.response_actions.types import (
    AgentCallArgs,
    BuiltCallPayload,
    ResponseActionTarget,
)

RUN_INPUTS_KEY = "inputs"
RUN_RESULT_KEY = "result"


class _Contexts(Visitor[Token]):
    """Collect the ``RUN`` and ``TRIGGER`` paths an expression reads, and its
    other contexts."""

    def __init__(self) -> None:
        self.found: set[str] = set()
        self.run_paths: set[str] = set()
        self.trigger_paths: set[str] = set()
        self.run_count = 0
        self.trigger_count = 0

    def run(self, node: Tree[Token]) -> None:
        self.found.add(ExprContext.RUN.value)
        self.run_paths.add(str(node.children[0]))
        self.run_count += 1

    def actions(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.ACTIONS.value)

    def secrets(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.SECRETS.value)

    def vars(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.VARS.value)

    def env(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.ENV.value)

    def local_vars(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.LOCAL_VARS.value)

    def trigger(self, node: Tree[Token]) -> None:
        self.found.add(ExprContext.TRIGGER.value)
        if node.children and node.children[0] is not None:
            self.trigger_paths.add(str(node.children[0]))
        self.trigger_count += 1

    def template_action_inputs(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.TEMPLATE_ACTION_INPUTS.value)

    def template_action_steps(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.TEMPLATE_ACTION_STEPS.value)


# An action evaluates its arguments when it runs, where secrets are available
_ACTION_CONTEXTS = frozenset(
    {ExprContext.SECRETS.value, ExprContext.VARS.value, ExprContext.ENV.value}
)
# Every call reads the inputs of the run from TRIGGER, and what a finished run
# returned from RUN.result
_CALL_CONTEXTS = frozenset({ExprContext.TRIGGER.value, ExprContext.RUN.value})
# A quoted string, RUN where it starts a path, or TRIGGER
_RUN_TOKEN = re.compile(
    r"""'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|(?<![\w.])RUN(?=\s*[.\[])"""
    r"""|(?<![\w.])TRIGGER(?!\w)"""
)
# RUN.result, RUN["result"] or RUN['result'], alone or followed by a path
_RUN_RESULT_PATH = re.compile(
    rf"""(?:\.{RUN_RESULT_KEY}|\[\s*(['"]){RUN_RESULT_KEY}\1\s*\])(?=$|[.\[])"""
)


def _is_result_path(path: str) -> bool:
    return _RUN_RESULT_PATH.match(path) is not None


def _check_contexts(
    visited: _Contexts, *, allowed: frozenset[str] | set[str], what: str
) -> None:
    if extra := visited.found - allowed:
        raise TracecatValidationError(
            f"{what.capitalize()} can read only "
            + ", ".join(sorted(allowed | {ExprContext.FN.value}))
            + ", not "
            + ", ".join(sorted(extra))
        )
    if other := sorted(
        ExprContext.RUN + path
        for path in visited.run_paths
        if not _is_result_path(path)
    ):
        raise TracecatValidationError(
            f"{what.capitalize()} can read only RUN.result of the run, not "
            + ", ".join(other)
            + ". Read the inputs of the run from TRIGGER"
        )


def _visit(args: Any, *, what: str) -> _Contexts:
    visitor = _Contexts()
    for expr in traverse_expressions(args):
        try:
            tree = parser.parse(expr)
        except TracecatExpressionError as e:
            raise TracecatValidationError(
                f"Invalid expression in {what}: {expr!r}"
            ) from e
        if tree is not None:
            visitor.visit(tree)
    return visitor


def validate_call_args(
    args: Mapping[str, Any] | None,
    *,
    call: ResponseActionCallKind,
    is_action: bool,
) -> None:
    """Check the contexts that the arguments of a revert or check read.

    Both read the inputs of the run from ``TRIGGER``, as the run itself does,
    and what a finished run returned from ``RUN.result``. An action's arguments
    may also read ``SECRETS``, ``VARS`` and ``ENV``, as they do in a workflow.

    Raises:
        TracecatValidationError: If an expression does not parse, or reads
            another context.
    """
    if not args:
        return
    what = f"{call.value} args"
    allowed = _CALL_CONTEXTS | (_ACTION_CONTEXTS if is_action else frozenset())
    _check_contexts(_visit(args, what=what), allowed=allowed, what=what)


def validate_prompt(
    prompt: str,
    *,
    call: ResponseActionCallKind | None = None,
    what: str = "prompt",
) -> None:
    """Check that an agent's prompt reads only the contexts of its call.

    A prompt is sent to a model, so it reads the run's inputs from ``TRIGGER``
    and, in a revert or a check, a finished run's ``RUN.result``, and never
    ``SECRETS``. Without a call, the prompt is that of the run itself.

    Raises:
        TracecatValidationError: If an expression does not parse, or reads
            another context.
    """
    allowed = (
        _CALL_CONTEXTS if call is not None else frozenset({ExprContext.TRIGGER.value})
    )
    _check_contexts(_visit(prompt, what=what), allowed=allowed, what=what)


AGENT_PROMPT_ARG = "user_prompt"
"""Argument of ``ai.preset_agent`` that holds the prompt of an agent target."""


def agent_call_args(
    *, agent: str, prompt: str | None, session_id: uuid.UUID
) -> AgentCallArgs:
    """Arguments of the ``ai.preset_agent`` step that runs an agent target.

    Raises:
        TracecatValidationError: If the agent target has no prompt.
    """
    if prompt is None:
        raise TracecatValidationError("The agent has no prompt")
    return {"preset": agent, "user_prompt": prompt, "session_id": str(session_id)}


def call_args_of(
    target: ResponseActionTarget, call: ResponseActionCallKind
) -> dict[str, Any] | None:
    """The args of a revert or check; an agent's prompt is evaluated the way an
    action's arguments are.

    Raises:
        TracecatValidationError: If there is no such call, or its agent has no prompt.
    """
    if not target.is_set:
        raise TracecatValidationError(f"The response action has no {call.value}")
    if target.agent_preset_id is None:
        return target.args
    if target.prompt is None:
        raise TracecatValidationError(f"The {call.value} agent has no prompt")
    return {AGENT_PROMPT_ARG: target.prompt}


def build_call_payload(
    target: ResponseActionTarget,
    call_args: Mapping[str, Any] | None,
    *,
    call: ResponseActionCallKind,
    inputs: Any,
    result: Any,
    keep_case_task: bool,
) -> BuiltCallPayload:
    """Action args (``None`` for a workflow or agent) and trigger payload of a
    revert or check. With ``keep_case_task``, a workflow's payload keeps the
    ``case_id`` and ``task_id`` of the run's inputs; each caller decides when
    that applies.
    """
    if target.agent_preset_id is not None:
        rewritten_args, run_payload = build_action_call(
            call_args, call=call, inputs=inputs, result=result
        )
        raw_prompt = rewritten_args.get(AGENT_PROMPT_ARG)
        agent_prompt = raw_prompt if isinstance(raw_prompt, str) else None
        return BuiltCallPayload(
            action_args=None, payload=run_payload, agent_prompt=agent_prompt
        )
    if target.runs_as_action:
        action_args, run_payload = build_action_call(
            call_args, call=call, inputs=inputs, result=result
        )
        return BuiltCallPayload(action_args=action_args, payload=run_payload)
    payload = build_call_inputs(call_args, call=call, inputs=inputs, result=result)
    if keep_case_task and isinstance(inputs, dict) and isinstance(payload, dict):
        # The call runs on the same case task as the run it calls on
        payload = {
            **payload,
            **{key: inputs[key] for key in ("case_id", "task_id") if key in inputs},
        }
    return BuiltCallPayload(action_args=None, payload=payload)


def reads_run_result(call_args: Mapping[str, Any] | None) -> bool:
    """Whether revert or check args read the result of a finished run."""
    if not call_args:
        return False
    return bool(_visit(call_args, what="args").run_paths)


def _operand(inputs: Any, result: Any) -> dict[str | StrEnum, Any]:
    return {ExprContext.TRIGGER: inputs, ExprContext.RUN: {RUN_RESULT_KEY: result}}


def _check_paths(
    revert_args: Mapping[str, Any], operand: Mapping[str | StrEnum, Any]
) -> None:
    visited = _visit(revert_args, what="revert args")
    missing: list[str] = []
    for context, paths in (
        (ExprContext.TRIGGER, visited.trigger_paths),
        (ExprContext.RUN, visited.run_paths),
    ):
        for path in sorted(paths):
            try:
                eval_jsonpath(context + path, operand, strict=True)
            except TracecatExpressionError:
                missing.append(context + path)
    if missing:
        raise TracecatValidationError(
            "The run does not have what its revert args read: " + ", ".join(missing)
        )


def build_call_inputs(
    call_args: Mapping[str, Any] | None,
    *,
    call: ResponseActionCallKind,
    inputs: Any,
    result: Any = None,
) -> Any:
    """Inputs of the workflow run that reverts or checks a run.

    The args read the inputs of the run from ``TRIGGER`` and what a finished
    run returned from ``RUN.result``. Without args, the workflow runs with the
    inputs of the run.

    A revert fails when the run lacks a value its args read. A check reads a
    missing value as empty, so the check of a run that has not started can fall
    back from ``RUN.result`` to ``TRIGGER``.

    Raises:
        TracecatValidationError: If the args cannot be evaluated, or the
            reverted run lacks a value the revert args read.
    """
    if not call_args:
        return inputs
    operand = _operand(inputs, result)
    if call is ResponseActionCallKind.REVERT:
        _check_paths(call_args, operand)
    try:
        return eval_templated_object(dict(call_args), operand=operand)
    except TracecatExpressionError as e:
        raise TracecatValidationError(
            f"Could not evaluate {call.value} args: {e}"
        ) from e


def _to_action_trigger(match: re.Match[str]) -> str:
    match match.group(0):
        case "RUN":
            return ExprContext.TRIGGER.value
        case "TRIGGER":
            return f"{ExprContext.TRIGGER.value}.{RUN_INPUTS_KEY}"
        case quoted:
            return quoted


def build_action_call(
    call_args: Mapping[str, Any] | None,
    *,
    call: ResponseActionCallKind,
    inputs: Any,
    result: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Arguments and trigger inputs of the action run that reverts or checks a run.

    The action evaluates its arguments when it runs, so the run is handed to
    it as trigger inputs: ``TRIGGER`` in the arguments is read from
    ``TRIGGER.inputs`` and ``RUN.result`` from ``TRIGGER.result``. Values of
    the run are never written into the arguments, where they would be
    evaluated as expressions.

    Raises:
        TracecatValidationError: If the reverted run lacks a value the revert
            args read.
    """
    run = {RUN_INPUTS_KEY: inputs, RUN_RESULT_KEY: result}
    if not call_args:
        return {}, run
    what = f"{call.value} args"
    if call is ResponseActionCallKind.REVERT:
        _check_paths(call_args, _operand(inputs, result))
    args = _map_expressions(
        dict(call_args), lambda expr: _RUN_TOKEN.sub(_to_action_trigger, expr)
    )
    before = _visit(call_args, what=what)
    after = _visit(args, what=what)
    if (
        after.run_count
        or after.trigger_count != before.run_count + before.trigger_count
    ):
        raise TracecatValidationError(
            f"{what.capitalize()} read TRIGGER or RUN in an unsupported way"
        )
    return args, run


def _map_expressions(value: Any, rewrite: Callable[[str], str]) -> Any:
    match value:
        case str():
            return patterns.TEMPLATE_STRING.sub(
                lambda m: m.group(0).replace(
                    m.group("expr"), rewrite(m.group("expr")), 1
                ),
                value,
            )
        case dict():
            return {key: _map_expressions(item, rewrite) for key, item in value.items()}
        case list():
            return [_map_expressions(item, rewrite) for item in value]
        case _:
            return value
