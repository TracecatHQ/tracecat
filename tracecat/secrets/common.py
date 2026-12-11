from __future__ import annotations

import re
import traceback
from collections.abc import Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from tracecat.exceptions import TracecatException
from tracecat.secrets.constants import MASK_VALUE

DEFAULT_MASK_MAX_DEPTH: Final = 256


class MaskTraversalLimitError(TracecatException):
    """Raised when secret masking exceeds node or nesting-depth guardrails."""


@dataclass(slots=True)
class _MaskWalkBudget:
    remaining_nodes: int | None
    max_depth: int

    def consume(self, depth: int) -> None:
        if depth > self.max_depth:
            raise MaskTraversalLimitError(
                f"Object nesting exceeded maximum secret-masking depth ({self.max_depth})"
            )
        if self.remaining_nodes is not None:
            if self.remaining_nodes <= 0:
                raise MaskTraversalLimitError(
                    "Object size exceeded maximum secret-masking node budget"
                )
            self.remaining_nodes -= 1


def _compile_mask_pattern(
    masks: Iterable[str], *, include_short: bool = False
) -> re.Pattern[str] | None:
    """Compile a reusable pattern for the provided secret values."""
    # Result masking historically excludes short values. Error diagnostics opt
    # in because there is no blanket withholding fallback. Never match empties.
    filtered_masks = [
        mask for mask in masks if mask and (include_short or len(mask) > 1)
    ]
    if not filtered_masks:
        return None

    if include_short:
        # Preserve the replacement token on subsequent masking passes, even
        # when a secret or observed slice contains a single asterisk.
        filtered_masks.append(MASK_VALUE)

    # Sort longest-first so a longer secret is not partially matched by a
    # shorter substring that happens to appear earlier in the alternation.
    filtered_masks.sort(key=len, reverse=True)
    return re.compile("|".join(map(re.escape, filtered_masks)))


def _apply_mask_pattern(value: str, pattern: re.Pattern[str] | None) -> str:
    if pattern is None:
        return value
    return pattern.sub(MASK_VALUE, value)


def apply_masks(value: str, masks: Iterable[str]) -> str:
    return _apply_mask_pattern(value, _compile_mask_pattern(masks))


def _apply_masks_object[T](
    obj: T,
    pattern: re.Pattern[str] | None,
    *,
    mask_keys: bool = False,
    budget: _MaskWalkBudget | None = None,
    depth: int = 0,
) -> T:
    if pattern is None:
        return obj
    active_budget = (
        budget
        if budget is not None
        else _MaskWalkBudget(remaining_nodes=None, max_depth=DEFAULT_MASK_MAX_DEPTH)
    )
    active_budget.consume(depth)
    match obj:
        case str():
            return _apply_mask_pattern(obj, pattern)  # ty: ignore[invalid-explicit-return]
        case bytes() | bytearray():
            return obj
        case Sequence():
            masked_sequence = (
                _apply_masks_object(
                    item,
                    pattern,
                    mask_keys=mask_keys,
                    budget=active_budget,
                    depth=depth + 1,
                )
                for item in obj
            )
            return type(obj)(masked_sequence)  # ty: ignore[too-many-positional-arguments]
        case Mapping():
            masked_items = (
                (
                    _apply_masks_object(
                        k,
                        pattern,
                        mask_keys=True,
                        budget=active_budget,
                        depth=depth + 1,
                    )
                    if mask_keys
                    else k,
                    _apply_masks_object(
                        v,
                        pattern,
                        mask_keys=mask_keys,
                        budget=active_budget,
                        depth=depth + 1,
                    ),
                )
                for k, v in obj.items()
            )
            return type(obj)(masked_items)  # ty: ignore[too-many-positional-arguments]
        case _:
            return obj


def apply_masks_object[T](
    obj: T,
    masks: Iterable[str],
    *,
    include_short: bool = False,
    mask_keys: bool = False,
    max_nodes: int | None = None,
    max_depth: int = DEFAULT_MASK_MAX_DEPTH,
) -> T:
    """Mask secret values in strings, sequences, and mappings."""
    pattern = _compile_mask_pattern(masks, include_short=include_short)
    if pattern is None:
        return obj
    budget = _MaskWalkBudget(remaining_nodes=max_nodes, max_depth=max_depth)
    return _apply_masks_object(
        obj,
        pattern,
        mask_keys=mask_keys,
        budget=budget,
    )


@dataclass(frozen=True, slots=True)
class CapturedFailure:
    """Where a masked exception originally failed, and what it was.

    Captured before the original traceback is dropped: frame objects retain
    their locals, which is where the resolved secret lives, so the traceback
    cannot be carried over just to keep the location.
    """

    original_type: str
    filename: str
    function: str
    lineno: int | None = None

    @classmethod
    def from_exc(cls, exc: BaseException) -> CapturedFailure:
        """Capture the last traceback frame, or an unknown site when there is none."""
        if frames := traceback.extract_tb(exc.__traceback__):
            last = frames[-1]
            return cls(
                original_type=type(exc).__name__,
                filename=last.filename,
                function=last.name,
                lineno=last.lineno,
            )
        return cls(
            original_type=type(exc).__name__,
            filename="<unknown>",
            function="<unknown>",
        )


class MaskedSecretError(TracecatException):
    """An error whose message has had secret values masked out."""

    captured: CapturedFailure | None = None
    """The original failure, or None when it could not be determined."""


def mask_exception(exc: BaseException, masks: Iterable[str]) -> Exception:
    """Rebuild an exception with secret values masked out of its message.

    Returns a plain wrapper rather than the original type: re-instantiating an
    arbitrary exception is not safe when its __init__ takes a custom signature.

    The returned object carries no plaintext: its message and detail are masked,
    and it holds neither the original's cause, context, nor traceback (frame
    objects retain their locals, which is where the resolved secret lives).

    It does NOT follow that the raised exception is safe for any renderer. Two
    things remain the caller's responsibility:

    - Raise it only AFTER the `except` block has exited, as
      `call_with_masked_errors` / `await_with_masked_errors` do. Python attaches
      the in-flight exception as `__context__` at raise time, so raising in
      place re-links the plaintext regardless of what this builds.
    - `raise` builds a NEW traceback rooted at the raising frame. That frame's
      locals typically still hold the resolved secrets, and Sentry defaults to
      include_local_variables=True, so it captures them. Masking cannot reach
      those; only disabling local capture can.

    The failing location is copied out first so callers keep it.
    """
    pattern = _compile_mask_pattern(masks, include_short=True)
    masked_message = _apply_mask_pattern(str(exc), pattern)
    detail = getattr(exc, "detail", None)
    masked = MaskedSecretError(masked_message)
    if detail is not None:
        try:
            masked.detail = _apply_masks_object(detail, pattern, mask_keys=True)
        except MaskTraversalLimitError:
            masked.detail = None
    if exc.__traceback__ is not None:
        masked.captured = CapturedFailure.from_exc(exc)
    return masked


def call_with_masked_errors[T](fn: Callable[[], T], *, masks: Iterable[str]) -> T:
    """Run ``fn``; any failure is re-raised as a masked copy with no chain.

    Owns the capture-then-raise contract for :func:`mask_exception`: Python
    attaches the in-flight exception as ``__context__`` at raise time (and
    ``raise ... from None`` clears only ``__cause__``), so the masked copy is
    built inside the handler but raised only after the handler has exited,
    leaving neither the plaintext exception nor its frame locals reachable
    through the chain.
    """
    try:
        return fn()
    except Exception as e:
        error = mask_exception(e, masks)
    raise error


async def await_with_masked_errors[T](
    coro: Coroutine[Any, Any, T], *, masks: Iterable[str]
) -> T:
    """Awaiting counterpart of :func:`call_with_masked_errors`."""
    try:
        return await coro
    except Exception as e:
        error = mask_exception(e, masks)
    raise error
