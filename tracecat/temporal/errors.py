"""Temporal transport for the versioned Tracecat runtime error contract.

Classified failures travel as ``ErrorTransportDetail`` values: a required
discriminator, a ``RuntimeErrorClassification``, and an optional
workflow-specific diagnostic. Terminal workflow errors use the established
``{ref: ErrorTransportDetail}`` map. The transport stays diagnostic-agnostic;
workflow layers specialize and validate their own diagnostic models.
Classification is structural — a payload either parses as one of those shapes
or it is unclassified; there is no partially classified state. Bare legacy
payloads (pre-classification histories) therefore fall through as unclassified
by construction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Literal, Never

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from temporalio.exceptions import ApplicationError, is_cancelled_exception

from tracecat.logger import logger
from tracecat.observability.sentry import capture_activity_failure
from tracecat.observability.types import PlatformErrorCapture
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorOwner,
    TracecatRuntimeError,
)
from tracecat.temporal.error_chain import iter_error_chain

ERROR_TRANSPORT_DETAIL_SCHEMA = "tracecat.temporal_error.v1"
WORKFLOW_USER_RETRY_MARKER_SCHEMA = "tracecat.workflow_user_retry.v1"


class WorkflowUserRetryMarker(BaseModel):
    """Transport marker signaling the workflow to own user-level retries.

    Attached when an executor activity fails with a retryable user-budget error
    under workflow-owned user retries (Design X1): Temporal receives
    ``non_retryable=True`` so activity retries stop immediately, while
    ``RuntimeErrorClassification.retry_disposition`` remains ``RETRYABLE`` and
    this marker instructs ``DSLWorkflow`` to sleep and re-dispatch within the
    action's user retry budget.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True)

    schema_: Literal["tracecat.workflow_user_retry.v1"] = Field(alias="schema")
    retry_delay_seconds: float | None = Field(default=None)


def build_workflow_user_retry_marker(
    *, retry_delay_seconds: float | None = None
) -> WorkflowUserRetryMarker:
    """Build a transport marker signaling workflow-owned user retry handling."""
    return WorkflowUserRetryMarker.model_validate(
        {
            "schema": WORKFLOW_USER_RETRY_MARKER_SCHEMA,
            "retry_delay_seconds": retry_delay_seconds,
        }
    )


def _parse_workflow_user_retry_marker(
    value: object,
) -> WorkflowUserRetryMarker | None:
    if isinstance(value, WorkflowUserRetryMarker):
        return value
    try:
        return WorkflowUserRetryMarker.model_validate(value)
    except ValidationError:
        return None


def extract_workflow_user_retry_marker(
    error: BaseException,
) -> WorkflowUserRetryMarker | None:
    """Extract the workflow-owned user-retry marker from an exception chain."""
    for current in iter_error_chain(error, include_implicit_context=False):
        if not isinstance(current, ApplicationError):
            continue
        for detail in current.details:
            if (marker := _parse_workflow_user_retry_marker(detail)) is not None:
                return marker
    return None


class ErrorTransportDetail[DiagnosticT](BaseModel):
    """A classified transport detail with an optional typed diagnostic."""

    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True)

    # Required so validation itself rejects undiscriminated payloads and the
    # discriminator always survives ``exclude_unset`` serialization.
    schema_: Literal["tracecat.temporal_error.v1"] = Field(alias="schema")
    classification: RuntimeErrorClassification
    diagnostic: DiagnosticT | None = None


# The two classified transport shapes: a single detail, or the established
# terminal workflow ``{ref: detail}`` map. Anything else —
# including bare legacy diagnostic payloads — is unclassified. The transport
# parser deliberately treats the diagnostic as opaque; workflow-specific
# adapters validate it before consumption or preservation.
type OpaqueErrorTransportDetail = ErrorTransportDetail[object]
type ClassifiedErrorPayload = (
    OpaqueErrorTransportDetail | dict[str, OpaqueErrorTransportDetail]
)

_CLASSIFIED_ERROR_PAYLOAD_ADAPTER: TypeAdapter[ClassifiedErrorPayload] = TypeAdapter(
    ClassifiedErrorPayload
)


def build_error_transport_detail[DiagnosticT](
    classification: RuntimeErrorClassification,
    diagnostic: DiagnosticT | None = None,
) -> ErrorTransportDetail[DiagnosticT]:
    """Build a transport detail from a classification and typed diagnostic."""
    return ErrorTransportDetail[DiagnosticT].model_validate(
        {
            "schema": ERROR_TRANSPORT_DETAIL_SCHEMA,
            "classification": classification,
            "diagnostic": diagnostic,
        }
    )


@contextmanager
def activity_error_boundary(
    classify: Callable[[Exception], RuntimeErrorClassification],
) -> Iterator[None]:
    """Classify an exception at one platform-owned activity call boundary."""
    try:
        yield
    except asyncio.CancelledError:
        raise
    except Exception as error:
        if is_cancelled_exception(error):
            raise
        if extract_error_classifications(
            error,
            include_implicit_context=False,
        ):
            raise
        classification = classify(error)
        logger.warning(
            "Activity error boundary classified failure",
            error_type=type(error).__name__,
            kind=classification.kind,
            retry_disposition=classification.retry_disposition,
        )
        raise_wrapped_application_error(
            error,
            fallback_classification=classification,
            include_implicit_context=False,
        )


def parse_classified_error_payload(
    payload: Any,
) -> ClassifiedErrorPayload | None:
    """Parse a transport payload into its classified shape, or None."""
    if isinstance(payload, ErrorTransportDetail):
        payload = payload.model_dump(mode="json")
    try:
        return _CLASSIFIED_ERROR_PAYLOAD_ADAPTER.validate_python(payload)
    except ValidationError:
        return None


def is_classified_error_payload(payload: Any) -> bool:
    """Return whether a transport payload is explicitly classified."""
    return bool(_classifications_from_payload(payload))


def application_error_from_classification(
    classification: RuntimeErrorClassification,
    *details: Any,
    next_retry_delay: timedelta | None = None,
    capture: PlatformErrorCapture | None = None,
    transport_non_retryable: bool | None = None,
) -> ApplicationError:
    """Build an ``ApplicationError`` from a runtime error classification.

    The passed classification is authoritative for message, type, and
    retryability unless ``transport_non_retryable`` explicitly decouples the
    Temporal transport flag from the business ``RetryDisposition`` (used by
    workflow-owned user retries). Existing details remain in their original
    order. If none is classified, a transport detail without action diagnostics
    is appended.
    """
    transported_details = tuple(_serialized_detail(detail) for detail in details)
    if _classification_from_details(details) is None:
        transported_details = (
            *transported_details,
            build_error_transport_detail(classification).model_dump(mode="json"),
        )

    if (
        capture is not None
        and capture.classification == classification
        and not any(_parse_error_capture(detail) == capture for detail in details)
    ):
        transported_details = (*transported_details, capture.model_dump(mode="json"))

    non_retryable = (
        transport_non_retryable
        if transport_non_retryable is not None
        else classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    )
    if non_retryable and next_retry_delay is not None:
        raise ValueError("A non-retryable error cannot set next_retry_delay")

    return ApplicationError(
        classification.message,
        *transported_details,
        type=classification.kind.value,
        non_retryable=non_retryable,
        next_retry_delay=next_retry_delay,
    )


def raise_application_error_from_classification(
    classification: RuntimeErrorClassification,
    *details: Any,
    next_retry_delay: timedelta | None = None,
    capture: PlatformErrorCapture | None = None,
    transport_non_retryable: bool | None = None,
) -> Never:
    """Raise a classified error without serializing the active exception context.

    Temporal serializes exception chains into workflow history. Owning the raise
    here ensures callers cannot accidentally attach a sensitive caught exception
    through implicit chaining.
    """
    raise application_error_from_classification(
        classification,
        *details,
        next_retry_delay=next_retry_delay,
        capture=capture,
        transport_non_retryable=transport_non_retryable,
    ) from None


def raise_wrapped_application_error(
    error: BaseException,
    *,
    fallback_classification: RuntimeErrorClassification,
    details: Sequence[Any] = (),
    include_implicit_context: bool = True,
) -> Never:
    """Raise a history-safe application error preserving classification.

    Args:
        error: The error to wrap.
        fallback_classification: Classification to use when the error has none.
        details: Explicit history-safe transport details for the wrapped error.
        include_implicit_context: Whether incidental ``__context__`` may supply
            the preserved classification. Boundary callers should disable this
            so an unrelated error raised while handling a classified failure
            cannot inherit the older classification.
    """
    details_classification = (
        _classification_from_details(error.details)
        if isinstance(error, ApplicationError)
        else None
    )
    chain_classifications = extract_error_classifications(
        error,
        include_implicit_context=include_implicit_context,
    )
    classification = (
        details_classification
        or (chain_classifications[0] if chain_classifications else None)
        or fallback_classification
    )
    if isinstance(error, ApplicationError):
        wrapped_details = (
            tuple(error.details)
            if details_classification is not None and not details
            else tuple(details)
        )
        next_retry_delay = (
            error.next_retry_delay
            if classification.retry_disposition is RetryDisposition.RETRYABLE
            else None
        )
    else:
        wrapped_details = tuple(details)
        next_retry_delay = None

    raise_application_error_from_classification(
        classification,
        *wrapped_details,
        next_retry_delay=next_retry_delay,
        capture=(
            extract_error_capture(error, classification)
            or capture_activity_failure(
                error,
                classification,
                diagnostics=extract_error_diagnostics(error, classification),
            )
        ),
    )


def _parse_error_capture(value: object) -> PlatformErrorCapture | None:
    """Accept only the explicitly discriminated telemetry detail."""
    try:
        return PlatformErrorCapture.model_validate(value)
    except ValidationError:
        return None


def extract_error_capture(
    error: BaseException,
    classification: RuntimeErrorClassification,
) -> PlatformErrorCapture | None:
    """Find a source capture for this exact failure, excluding incidental context."""
    if classification.owner is not RuntimeErrorOwner.PLATFORM:
        return None
    for cause in iter_error_chain(error, include_implicit_context=False):
        if not isinstance(cause, ApplicationError):
            continue
        for detail in cause.details:
            capture = _parse_error_capture(detail)
            if capture is not None and capture.classification == classification:
                return capture
    return None


def extract_error_classification(
    error: BaseException,
) -> RuntimeErrorClassification | None:
    """Extract the first valid classification from an exception chain."""
    for current in iter_error_chain(error):
        if isinstance(current, TracecatRuntimeError):
            return current.classification
        if (
            isinstance(current, ApplicationError)
            and (classification := _classification_from_details(current.details))
            is not None
        ):
            return classification
    return None


def extract_error_classifications(
    error: BaseException,
    *,
    include_implicit_context: bool = True,
) -> tuple[RuntimeErrorClassification, ...]:
    """Extract every valid classification in exception-chain transport order.

    Args:
        error: The exception whose classification should be extracted.
        include_implicit_context: Whether to traverse Python's incidental
            ``__context__`` chain in addition to Temporal and explicit causes.
    """
    classifications: list[RuntimeErrorClassification] = []
    seen: set[RuntimeErrorClassification] = set()
    for current in iter_error_chain(
        error,
        include_implicit_context=include_implicit_context,
    ):
        if isinstance(current, TracecatRuntimeError):
            _append_unique_classification(
                classifications,
                seen,
                current.classification,
            )
        if isinstance(current, ApplicationError):
            for classification in extract_error_classifications_from_details(
                current.details
            ):
                _append_unique_classification(classifications, seen, classification)
    return tuple(classifications)


def extract_error_classifications_from_details(
    details: Sequence[Any],
) -> tuple[RuntimeErrorClassification, ...]:
    """Extract classifications only from explicitly classified details."""
    classifications: list[RuntimeErrorClassification] = []
    seen: set[RuntimeErrorClassification] = set()
    for detail in details:
        for classification in _classifications_from_payload(detail):
            _append_unique_classification(classifications, seen, classification)
    return tuple(classifications)


def extract_error_diagnostics(
    error: BaseException,
    classification: RuntimeErrorClassification,
) -> tuple[object, ...]:
    """Read opaque diagnostics for this failure, excluding incidental context.

    Reporting boundaries validate the domain-specific diagnostic models.
    Diagnostics never participate in classification selection.
    """
    diagnostics: list[object] = []
    for current in iter_error_chain(error, include_implicit_context=False):
        if not isinstance(current, ApplicationError):
            continue
        for detail in current.details:
            for transport in _transport_details_from_payload(detail):
                if (
                    transport.classification == classification
                    and transport.diagnostic is not None
                ):
                    diagnostics.append(transport.diagnostic)
    return tuple(diagnostics)


def _classification_from_details(
    details: Sequence[Any],
) -> RuntimeErrorClassification | None:
    for detail in details:
        if classifications := _classifications_from_payload(detail):
            return classifications[0]
    return None


def _transport_details_from_payload(
    payload: Any,
) -> tuple[OpaqueErrorTransportDetail, ...]:
    """Read a transport payload as its transport details, in transport order."""
    match parse_classified_error_payload(payload):
        case None:
            return ()
        case ErrorTransportDetail() as parsed:
            return (parsed,)
        case parsed:
            return tuple(parsed.values())


def _classifications_from_payload(
    payload: Any,
) -> tuple[RuntimeErrorClassification, ...]:
    return tuple(
        transport_detail.classification
        for transport_detail in _transport_details_from_payload(payload)
    )


def _serialized_detail(detail: Any) -> Any:
    if isinstance(
        detail,
        ErrorTransportDetail | PlatformErrorCapture | WorkflowUserRetryMarker,
    ):
        return detail.model_dump(mode="json")
    return detail


def _append_unique_classification(
    classifications: list[RuntimeErrorClassification],
    seen: set[RuntimeErrorClassification],
    classification: RuntimeErrorClassification,
) -> None:
    if classification not in seen:
        seen.add(classification)
        classifications.append(classification)
