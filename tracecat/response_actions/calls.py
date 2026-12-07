"""Arguments of the revert and check calls of a response action."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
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

RUN_INPUTS_KEY = "inputs"
RUN_RESULT_KEY = "result"


class _Contexts(Visitor[Token]):
    """Collect the ``RUN`` paths an expression reads, and its other contexts."""

    def __init__(self) -> None:
        self.found: set[str] = set()
        self.run_paths: set[str] = set()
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

    def trigger(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.TRIGGER.value)
        self.trigger_count += 1

    def template_action_inputs(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.TEMPLATE_ACTION_INPUTS.value)

    def template_action_steps(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.TEMPLATE_ACTION_STEPS.value)


# An action evaluates its arguments when it runs, where secrets are available
_ACTION_CONTEXTS = frozenset(
    {ExprContext.SECRETS.value, ExprContext.VARS.value, ExprContext.ENV.value}
)
_CALL_CONTEXT = {
    ResponseActionCallKind.REVERT: ExprContext.RUN.value,
    ResponseActionCallKind.CHECK: ExprContext.TRIGGER.value,
}
# A quoted string, or RUN where it starts a path
_RUN_TOKEN = re.compile(
    r"""'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|(?<![\w.])RUN(?=\s*[.\[])"""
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

    Revert args read the reverted run from ``RUN``, and check args read the
    inputs of the run to come from ``TRIGGER``. An action's arguments may also
    read ``SECRETS``, ``VARS`` and ``ENV``, as they do in a workflow.

    Raises:
        TracecatValidationError: If an expression does not parse, or reads
            another context.
    """
    if not args:
        return
    what = f"{call.value} args"
    allowed = {_CALL_CONTEXT[call]} | (_ACTION_CONTEXTS if is_action else set())
    if extra := _visit(args, what=what).found - allowed:
        raise TracecatValidationError(
            f"{what.capitalize()} can read only "
            + ", ".join(sorted(allowed | {ExprContext.FN.value}))
            + ", not "
            + ", ".join(sorted(extra))
        )


def validate_prompt(prompt: str, *, context: ExprContext, what: str = "prompt") -> None:
    """Check that an agent's prompt reads only the context of its call.

    A prompt is sent to a model, so it reads the run's inputs or the reverted
    run, and never ``SECRETS``.

    Raises:
        TracecatValidationError: If an expression does not parse, or reads
            another context.
    """
    if extra := _visit(prompt, what=what).found - {context.value}:
        raise TracecatValidationError(
            f"{what.capitalize()} can read only "
            + ", ".join(sorted({context.value, ExprContext.FN.value}))
            + ", not "
            + ", ".join(sorted(extra))
        )


def call_context(call: ResponseActionCallKind) -> ExprContext:
    """The context the arguments or prompt of a revert or a check read."""
    return ExprContext(_CALL_CONTEXT[call])


AGENT_PROMPT_ARG = "user_prompt"
"""Argument of ``ai.preset_agent`` that holds the prompt of an agent target."""


def agent_call_args(
    *, agent: str, prompt: str | None, session_id: uuid.UUID
) -> dict[str, Any]:
    """Arguments of the ``ai.preset_agent`` step that runs an agent target.

    Raises:
        TracecatValidationError: If the agent target has no prompt.
    """
    if prompt is None:
        raise TracecatValidationError("The agent has no prompt")
    return {"preset": agent, AGENT_PROMPT_ARG: prompt, "session_id": str(session_id)}


def reads_run_result(revert_args: Mapping[str, Any] | None) -> bool:
    """Whether revert args read the result of the run they revert."""
    if not revert_args:
        return False
    # Any path that is not plainly under the inputs may reach the result
    inputs = "." + RUN_INPUTS_KEY
    return not all(
        path == inputs or path.startswith((inputs + ".", inputs + "["))
        for path in _visit(revert_args, what="revert args").run_paths
    )


def _check_run_paths(
    revert_args: Mapping[str, Any], operand: Mapping[str | StrEnum, Any]
) -> None:
    missing: list[str] = []
    for path in sorted(_visit(revert_args, what="revert args").run_paths):
        try:
            eval_jsonpath(ExprContext.RUN + path, operand, strict=True)
        except TracecatExpressionError:
            missing.append(ExprContext.RUN + path)
    if missing:
        raise TracecatValidationError(
            "The run does not have what its revert args read: " + ", ".join(missing)
        )


def build_revert_inputs(
    revert_args: Mapping[str, Any] | None, *, inputs: Any, result: Any
) -> Any:
    """Inputs of the workflow run that reverts a run with these inputs and result.

    Without revert args, the revert runs with the inputs of the run it reverts.

    Raises:
        TracecatValidationError: If the reverted run lacks a value the revert
            args read.
    """
    if not revert_args:
        return inputs
    operand: dict[str | StrEnum, Any] = {
        ExprContext.RUN: {RUN_INPUTS_KEY: inputs, RUN_RESULT_KEY: result}
    }
    _check_run_paths(revert_args, operand)
    try:
        return eval_templated_object(dict(revert_args), operand=operand)
    except TracecatExpressionError as e:
        raise TracecatValidationError(
            f"The run does not have what its revert args read: {e}"
        ) from e


def build_revert_action_call(
    revert_args: Mapping[str, Any] | None, *, inputs: Any, result: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Arguments and trigger inputs of the action run that reverts a run.

    The action evaluates its arguments when it runs, so the reverted run is
    handed to it as trigger inputs and ``RUN`` in the arguments is read from
    ``TRIGGER``. Values of the reverted run are never written into the
    arguments, where they would be evaluated as expressions.

    Raises:
        TracecatValidationError: If the reverted run lacks a value the revert
            args read.
    """
    run = {RUN_INPUTS_KEY: inputs, RUN_RESULT_KEY: result}
    if not revert_args:
        return {}, run
    _check_run_paths(revert_args, {ExprContext.RUN: run})
    args = _map_expressions(
        dict(revert_args),
        lambda expr: _RUN_TOKEN.sub(
            lambda m: ExprContext.TRIGGER.value if m.group(0) == "RUN" else m.group(0),
            expr,
        ),
    )
    before = _visit(revert_args, what="revert args")
    after = _visit(args, what="revert args")
    if after.run_count or after.trigger_count != before.run_count:
        raise TracecatValidationError("Revert args read RUN in an unsupported way")
    return args, run


def _map_expressions(value: Any, rewrite: Any) -> Any:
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


def build_check_inputs(check_args: Mapping[str, Any] | None, *, inputs: Any) -> Any:
    """Inputs of the workflow run that checks a run with these inputs.

    Without check args, the check runs with the inputs themselves.

    Raises:
        TracecatValidationError: If the check args cannot be evaluated.
    """
    if not check_args:
        return inputs
    try:
        return eval_templated_object(
            dict(check_args), operand={ExprContext.TRIGGER: inputs}
        )
    except TracecatExpressionError as e:
        raise TracecatValidationError(f"Could not evaluate check args: {e}") from e
