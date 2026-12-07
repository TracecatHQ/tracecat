from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeVar

from lark import Token, Transformer, Tree, v_args
from lark.exceptions import VisitError

from tracecat.exceptions import TracecatExpressionError
from tracecat.expressions import functions
from tracecat.expressions.common import (
    MAX_VARS_PATH_DEPTH,
    ExprContext,
    ExprOperand,
    IterableExpr,
    JSONPathFinder,
    eval_jsonpath,
)
from tracecat.logger import logger

LiteralT = TypeVar("LiteralT", int, float, str, bool)


class ExprEvaluator(Transformer[Token, Any]):
    _visitor_name: str = "ExprEvaluator"

    def __init__(
        self,
        operand: ExprOperand[str] | None = None,
        strict: bool = False,
        *,
        observe: Callable[[Tree[Token], Any], None] | None = None,
        format_error: Callable[[Tree[Token], Exception], str] | None = None,
        find_jsonpath: JSONPathFinder | None = None,
    ) -> None:
        super().__init__()
        self._operand: ExprOperand[str] = operand or {}
        self._strict = strict
        self._observe = observe
        self._format_error = format_error
        self._find_jsonpath = find_jsonpath
        self.logger = logger.bind(visitor=self._visitor_name)

    def evaluate(self, tree: Tree[Token]) -> Any:
        try:
            return self.transform(tree)
        except VisitError as e:
            # The operand can be a secret value, so log the node type only.
            # The raised error is masked by the caller; a log line is not.
            logger.error(
                "Evaluation failed at node",
                node_type=type(e.obj).__name__,
                reason_type=type(e.orig_exc).__name__,
            )
            reason = (
                self._format_error(e.obj, e.orig_exc)
                if self._format_error is not None and isinstance(e.obj, Tree)
                else str(e)
            )
            raise TracecatExpressionError(
                f"[evaluator] Evaluation failed at node:\n```\n{tree.pretty()}\n```\nReason: {reason}",
                detail=reason,
            ) from e

    def _transform_tree(self, tree: Tree[Token]) -> Any:
        if tree.data == "ternary":
            true_node, condition_node, false_node = tree.children
            condition = self._transform_child(condition_node)
            selected_node = true_node if condition else false_node
            selected_value = self._transform_child(selected_node)
            self.logger.trace(
                "Visiting ternary",
                selected_branch="true" if condition else "false",
            )
            result = selected_value
        else:
            result = super()._transform_tree(tree)
        if self._observe is not None:
            self._observe(tree, result)
        return result

    def _transform_child(self, child: Tree[Token] | Token) -> Any:
        if isinstance(child, Tree):
            return self._transform_tree(child)
        return self._call_userfunc_token(child)

    @v_args(inline=True)
    def root(self, node: Tree[Token]) -> Tree[Token]:
        logger.trace("Visiting root")
        return node

    @v_args(inline=True)
    def trailing_typecast_expression(self, value: Any, typename: str):
        logger.trace("Visiting trailing_typecast_expression", typename=typename)
        return functions.cast(value, typename)

    @v_args(inline=True)
    def expression(self, value: Any):
        logger.trace("Visiting expression", value_type=type(value).__name__)
        return value

    @v_args(inline=True)
    def context(self, value: Any):
        logger.trace("Visiting context", value_type=type(value).__name__)
        return value

    @v_args(inline=True)
    def base_expr(self, value: Any):
        logger.trace("Visiting base_expr", value_type=type(value).__name__)
        return value

    @v_args(inline=True)
    def indexer(self, index: Any):
        logger.trace("Visiting indexer", index_type=type(index).__name__)
        return index

    @v_args(inline=True)
    def primary_expr(self, base: Any, *indexers: Any):
        logger.trace("Visiting primary_expr", indexer_count=len(indexers))
        result = base
        for index in indexers:
            result = self._apply_index(result, index)
        return result

    @v_args(inline=True)
    def iterator(self, iter_var_expr: str, collection: Any):
        self.logger.trace(
            "Visit iterator expression",
            iter_var_expr=iter_var_expr,
            collection_type=type(collection).__name__,
        )
        # Ensure that our collection is an iterable
        # We have to evaluate the collection expression
        if not hasattr(collection, "__iter__"):
            raise ValueError(
                f"Invalid iterator collection: {collection!r}. Must be an iterable."
            )

        # Reset the loop flag
        return IterableExpr(iter_var_expr, collection)

    @v_args(inline=True)
    def typecast(self, typename: str, value: Any):
        logger.trace("Visiting typecast", value_type=type(value).__name__)
        return functions.cast(value, typename)

    @v_args(inline=True)
    def ternary(self, true_value: Any, condition: bool, false_value: Any):
        logger.trace("Visiting ternary", condition=bool(condition))
        return true_value if condition else false_value

    @v_args(inline=True)
    def list(self, *args):
        logger.trace("Visiting list", arity=len(args))
        return list(*args)

    @v_args(inline=True)
    def dict(self, *args):
        logger.trace("Visiting dict", arity=len(args))
        return dict(args)

    @v_args(inline=True)
    def kvpair(self, *args):
        logger.trace("Visiting kvpair", arity=len(args))
        return args

    def _eval_jsonpath(self, expr: str) -> Any:
        return eval_jsonpath(
            expr, self._operand, strict=self._strict, find=self._find_jsonpath
        )

    @v_args(inline=True)
    def actions(self, jsonpath: str):
        logger.trace("Visiting actions:", length=len(jsonpath))
        expr = ExprContext.ACTIONS + jsonpath
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def secrets(self, path: str):
        logger.trace("Visiting secrets:", length=len(path))
        expr = ExprContext.SECRETS + path
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def vars(self, path: str):
        logger.trace("Visiting vars:", length=len(path))
        trimmed = path.lstrip(".")
        parts = trimmed.split(".") if trimmed else []
        key_segments = parts[1:] if len(parts) > 1 else []
        if len(key_segments) > MAX_VARS_PATH_DEPTH:
            formatted = ".".join(parts)
            raise TracecatExpressionError(
                "VARS expressions currently support at most one key segment "
                "(`VARS.<name>.<key>`). "
                f"Got VARS.{formatted!s} with {len(key_segments)} key segments after the variable name."
            )
        expr = ExprContext.VARS + path
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def env(self, jsonpath: str):
        logger.trace("Visiting env:", length=len(jsonpath))
        expr = ExprContext.ENV + jsonpath
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def local_vars(self, jsonpath: str):
        logger.trace("Visiting local_vars:", length=len(jsonpath))
        expr = ExprContext.LOCAL_VARS + jsonpath
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def local_vars_assignment(self, jsonpath: str):
        logger.trace("Visiting local_vars_assignment:", length=len(jsonpath))
        return jsonpath

    @v_args(inline=True)
    def trigger(self, jsonpath: str | None):
        logger.trace("Visiting trigger:", length=len(jsonpath or ""))
        expr = ExprContext.TRIGGER + (jsonpath or "")
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def run(self, jsonpath: str):
        logger.trace("Visiting run:", length=len(jsonpath))
        expr = ExprContext.RUN + jsonpath
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def template_action_inputs(self, jsonpath: str):
        logger.trace("Visiting template_action_inputs:", length=len(jsonpath))
        expr = ExprContext.TEMPLATE_ACTION_INPUTS + jsonpath
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def template_action_steps(self, jsonpath: str):
        logger.trace("Visiting template_action_steps:", length=len(jsonpath))
        expr = ExprContext.TEMPLATE_ACTION_STEPS + jsonpath
        return self._eval_jsonpath(expr)

    @v_args(inline=True)
    def function(self, fn_name: str, fn_args: Sequence[Any] | None):
        is_mapped = fn_name.endswith(".map")
        fn_name = fn_name.rsplit(".", 1)[0] if is_mapped else fn_name
        # Handle None args (empty function calls like FN.now())
        if fn_args is None:
            fn_args = ()
        self.logger.trace(
            "Visit function expression",
            fn_name=fn_name,
            arity=len(fn_args),
            is_mapped=is_mapped,
        )
        fn = functions.FUNCTION_MAPPING.get(fn_name)
        if fn is None:
            raise TracecatExpressionError(f"Unknown function {fn_name!r}")
        final_fn = fn.map if is_mapped else fn  # pyright: ignore[reportFunctionMemberAccess] # type: ignore[possibly-missing-attribute]
        result = final_fn(*fn_args)
        self.logger.trace(
            "Function returned",
            fn_name=fn_name,
            result_type=type(result).__name__,
        )
        return result

    @v_args(inline=True)
    def arg_list(self, *args):
        logger.trace("Visiting arg_list", arity=len(args))
        return args

    @v_args(inline=True)
    def literal(self, value: LiteralT) -> LiteralT:
        logger.trace("Visiting literal", value_type=type(value).__name__)
        return value

    @v_args(inline=True)
    def binary_op(self, lhs: Any, op: str, rhs: Any):
        logger.trace("Visiting binary_op", op=op)
        return functions.OPERATORS[op](lhs, rhs)

    # Logical operators
    @v_args(inline=True)
    def or_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting or_op")
        return functions.OPERATORS["||"](lhs, rhs)

    @v_args(inline=True)
    def and_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting and_op")
        return functions.OPERATORS["&&"](lhs, rhs)

    @v_args(inline=True)
    def not_op(self, value: Any):
        logger.trace("Visiting not_op")
        return not value

    # Comparison operators
    @v_args(inline=True)
    def eq_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting eq_op")
        return functions.OPERATORS["=="](lhs, rhs)

    @v_args(inline=True)
    def ne_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting ne_op")
        return functions.OPERATORS["!="](lhs, rhs)

    @v_args(inline=True)
    def gt_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting gt_op")
        return functions.OPERATORS[">"](lhs, rhs)

    @v_args(inline=True)
    def ge_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting ge_op")
        return functions.OPERATORS[">="](lhs, rhs)

    @v_args(inline=True)
    def lt_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting lt_op")
        return functions.OPERATORS["<"](lhs, rhs)

    @v_args(inline=True)
    def le_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting le_op")
        return functions.OPERATORS["<="](lhs, rhs)

    # Inclusion operators
    @v_args(inline=True)
    def in_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting in_op")
        return functions.OPERATORS["in"](lhs, rhs)

    @v_args(inline=True)
    def not_in_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting not_in_op")
        return functions.OPERATORS["not in"](lhs, rhs)

    # Identity operators
    @v_args(inline=True)
    def is_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting is_op")
        return functions.OPERATORS["is"](lhs, rhs)

    @v_args(inline=True)
    def is_not_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting is_not_op")
        return functions.OPERATORS["is not"](lhs, rhs)

    # Arithmetic operators
    @v_args(inline=True)
    def add_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting add_op")
        return functions.OPERATORS["+"](lhs, rhs)

    @v_args(inline=True)
    def sub_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting sub_op")
        return functions.OPERATORS["-"](lhs, rhs)

    @v_args(inline=True)
    def mul_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting mul_op")
        return functions.OPERATORS["*"](lhs, rhs)

    @v_args(inline=True)
    def div_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting div_op")
        return functions.OPERATORS["/"](lhs, rhs)

    @v_args(inline=True)
    def mod_op(self, lhs: Any, rhs: Any):
        logger.trace("Visiting mod_op")
        return functions.OPERATORS["%"](lhs, rhs)

    # Unary operators
    @v_args(inline=True)
    def neg_op(self, value: Any):
        logger.trace("Visiting neg_op")
        return -value

    @v_args(inline=True)
    def pos_op(self, value: Any):
        logger.trace("Visiting pos_op")
        return +value

    def PARTIAL_JSONPATH_EXPR(self, token: Token):
        logger.trace("Visiting PARTIAL_JSONPATH_EXPR:", length=len(token.value))
        return token.value

    """Terminals"""

    def JSONPATH(self, token: Token):
        logger.trace("Visiting jsonpath:", length=len(token.value))
        return token

    def JSONPATH_INDEX(self, token: Token):
        logger.trace("Visiting jsonpath_index:", length=len(token.value))
        return token.value

    def CNAME(self, token: Token):
        logger.trace("Visiting CNAME:", length=len(token.value))
        return token.value

    def OPERATOR(self, token: Token):
        logger.trace("Visiting OPERATOR:", length=len(token.value))
        return token.value

    def STRING_LITERAL(self, token: Token):
        # String literals can be credentials typed into a template.
        logger.trace("Visiting STRING_LITERAL:", length=len(token.value) - 2)
        return token.value[1:-1]

    def NUMERIC_LITERAL(self, token: Token):
        logger.trace("Visiting NUMERIC_LITERAL:", length=len(token.value))
        if token.value.isdigit():
            return int(token.value)
        return float(token.value)

    def TYPE_SPECIFIER(self, token: Token):
        logger.trace("Visiting TYPE_SPECIFIER:", length=len(token.value))
        return token.value

    def BOOL_LITERAL(self, token: Token):
        logger.trace("Visiting BOOL_LITERAL:", length=len(token.value))
        return functions.cast(token.value, "bool")

    def NONE_LITERAL(self, token: Token):
        logger.trace("Visiting NONE_LITERAL:", length=len(token.value))
        return None

    def FN_NAME_WITH_TRANSFORM(self, token: Token):
        logger.trace("Visiting FN_NAME_WITH_TRANSFORM:", length=len(token.value))
        return token.value

    def ATTRIBUTE_PATH(self, token: Token):
        logger.trace("Visiting ATTRIBUTE_PATH:", length=len(token.value))
        return token.value

    def ATTRIBUTE_ACCESS(self, token: Token):
        logger.trace("Visiting ATTRIBUTE_ACCESS:", length=len(token.value))
        return token.value

    def BRACKET_ACCESS(self, token: Token):
        logger.trace("Visiting BRACKET_ACCESS:", length=len(token.value))
        return token.value

    def _apply_index(self, value: Any, index: Any) -> Any:
        self.logger.trace("Applying index", index_type=type(index).__name__)
        if isinstance(value, Mapping):
            try:
                return value[index]
            except KeyError as exc:
                raise TracecatExpressionError(
                    f"Key {index!r} not found for mapping access"
                ) from exc
            except TypeError as exc:
                raise TracecatExpressionError(
                    f"Invalid key type {type(index).__name__!r} for mapping access"
                ) from exc

        if isinstance(value, Sequence):
            if not isinstance(index, int):
                raise TracecatExpressionError(
                    f"Sequence indices must be integers, got {type(index).__name__!r}"
                )
            try:
                return value[index]
            except IndexError as exc:
                raise TracecatExpressionError(
                    f"Sequence index {index} out of range"
                ) from exc

        raise TracecatExpressionError(
            f"Object of type {type(value).__name__!r} is not indexable"
        )
