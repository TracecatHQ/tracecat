import threading
from collections import OrderedDict

from lark import Lark, Token, Tree
from lark.exceptions import UnexpectedCharacters, UnexpectedEOF, UnexpectedInput

from tracecat.exceptions import TracecatExpressionError
from tracecat.expressions.parser.grammar import grammar
from tracecat.logger import logger

# Parsed Lark Tree[Token] instances are treated as read-only by evaluators and
# visitors, so sharing them across threads is safe. Bounds affect retention
# only; longer expressions remain valid and parse without caching.
_EXPR_PARSE_CACHE_MAXSIZE = 2048
_EXPR_PARSE_CACHE_MAX_EXPR_LENGTH = 512


class ExprParser:
    def __init__(
        self,
        start_rule: str = "root",
        *,
        cache_maxsize: int = _EXPR_PARSE_CACHE_MAXSIZE,
        cache_max_expr_length: int = _EXPR_PARSE_CACHE_MAX_EXPR_LENGTH,
    ) -> None:
        self.parser = Lark(grammar, start=start_rule, parser="lalr")
        self._cache: OrderedDict[str, Tree[Token]] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._cache_maxsize = cache_maxsize
        self._cache_max_expr_length = cache_max_expr_length

    def _get_cached(self, expression: str) -> Tree[Token] | None:
        with self._cache_lock:
            cached = self._cache.get(expression)
            if cached is not None:
                self._cache.move_to_end(expression)
            return cached

    def _cache_tree(self, expression: str, tree: Tree[Token]) -> None:
        with self._cache_lock:
            self._cache[expression] = tree
            self._cache.move_to_end(expression)
            if len(self._cache) > self._cache_maxsize:
                self._cache.popitem(last=False)

    def clear_cache(self) -> None:
        """Clear all cached expression parse trees."""
        with self._cache_lock:
            self._cache.clear()

    def parse(self, expression: str) -> Tree[Token] | None:
        cacheable = (
            self._cache_maxsize > 0 and len(expression) <= self._cache_max_expr_length
        )
        if cacheable and (cached := self._get_cached(expression)) is not None:
            return cached

        try:
            tree = self.parser.parse(expression)
        except (UnexpectedCharacters, UnexpectedEOF, UnexpectedInput) as e:
            # The diagnostic quotes the source, which can embed literal
            # credentials; callers decide whether the raised error is safe.
            logger.error("Failed to parse expression", kind=e.__class__.__name__)
            if hasattr(e, "allowed"):
                # Zero out the allowed attribute to hide allowed characters
                e.allowed = None  # ty: ignore[invalid-assignment]
            raise TracecatExpressionError(
                f"Failed to parse expression: {e}", detail=str(e)
            ) from e
        except Exception as e:
            logger.error("Unexpected error parsing expression", kind=type(e).__name__)
            raise TracecatExpressionError(
                f"Unexpected error when parsing expression: {e!r}"
            ) from e

        if cacheable and tree is not None:
            self._cache_tree(expression, tree)
        return tree


parser = ExprParser()
