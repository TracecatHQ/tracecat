import functools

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
    def __init__(self, start_rule: str = "root") -> None:
        self.parser = Lark(grammar, start=start_rule, parser="lalr")
        # Failed parses raise, so lru_cache never retains them.
        self._parse_cached = functools.lru_cache(maxsize=_EXPR_PARSE_CACHE_MAXSIZE)(
            self._parse
        )

    def parse(self, expression: str) -> Tree[Token] | None:
        if len(expression) <= _EXPR_PARSE_CACHE_MAX_EXPR_LENGTH:
            return self._parse_cached(expression)
        return self._parse(expression)

    def _parse(self, expression: str) -> Tree[Token] | None:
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

        return tree


parser = ExprParser()
