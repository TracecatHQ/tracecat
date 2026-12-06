"""Inputs of a run that reverts another run of a response action."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from lark import Token, Tree, Visitor

from tracecat.exceptions import TracecatExpressionError, TracecatValidationError
from tracecat.expressions.common import ExprContext, eval_jsonpath
from tracecat.expressions.eval import eval_templated_object
from tracecat.expressions.parser.core import parser
from tracecat.parse import traverse_expressions

RUN_INPUTS_KEY = "inputs"
RUN_RESULT_KEY = "result"


class _Contexts(Visitor[Token]):
    """Collect the ``RUN`` paths an expression reads, and its other contexts."""

    def __init__(self) -> None:
        self.found: set[str] = set()
        self.run_paths: set[str] = set()

    def run(self, node: Tree[Token]) -> None:
        self.run_paths.add(str(node.children[0]))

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

    def template_action_inputs(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.TEMPLATE_ACTION_INPUTS.value)

    def template_action_steps(self, _node: Tree[Token]) -> None:
        self.found.add(ExprContext.TEMPLATE_ACTION_STEPS.value)


def validate_revert_args(revert_args: Mapping[str, Any]) -> None:
    """Check that revert args read only the reverted run.

    Raises:
        TracecatValidationError: If an expression does not parse, or reads a
            context other than ``RUN`` and ``FN``.
    """
    _visit_revert_args(revert_args)


def _visit_revert_args(revert_args: Mapping[str, Any]) -> _Contexts:
    visitor = _Contexts()
    for expr in traverse_expressions(revert_args):
        try:
            tree = parser.parse(expr)
        except TracecatExpressionError as e:
            raise TracecatValidationError(
                f"Invalid expression in revert args: {expr!r}"
            ) from e
        if tree is not None:
            visitor.visit(tree)
    if visitor.found:
        raise TracecatValidationError(
            "Revert args can read only RUN and FN, not "
            + ", ".join(sorted(visitor.found))
        )
    return visitor


def reads_run_result(revert_args: Mapping[str, Any] | None) -> bool:
    """Whether revert args read the result of the run they revert."""
    if not revert_args:
        return False
    # Any path that is not plainly under the inputs may reach the result
    inputs = "." + RUN_INPUTS_KEY
    return not all(
        path == inputs or path.startswith((inputs + ".", inputs + "["))
        for path in _visit_revert_args(revert_args).run_paths
    )


def build_revert_inputs(
    revert_args: Mapping[str, Any] | None, *, inputs: Any, result: Any
) -> Any:
    """Inputs of the run that reverts a run with these inputs and result.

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
    missing: list[str] = []
    for path in sorted(_visit_revert_args(revert_args).run_paths):
        try:
            eval_jsonpath(ExprContext.RUN + path, operand, strict=True)
        except TracecatExpressionError:
            missing.append(ExprContext.RUN + path)
    if missing:
        raise TracecatValidationError(
            "The run does not have what its revert args read: " + ", ".join(missing)
        )
    try:
        return eval_templated_object(dict(revert_args), operand=operand)
    except TracecatExpressionError as e:
        raise TracecatValidationError(
            f"The run does not have what its revert args read: {e}"
        ) from e
