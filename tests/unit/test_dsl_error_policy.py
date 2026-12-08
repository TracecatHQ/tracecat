"""Terminal and child aggregate DSL error policy tests."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from temporalio.exceptions import ApplicationError, CancelledError

from tests.shared import capture_application_error as _capture_application_error
from tracecat.dsl.error_policy import raise_child_failures_application_error
from tracecat.dsl.error_transport import (
    ActionErrorTransportDetail,
    parse_classified_action_error_payload,
)
from tracecat.dsl.types import ActionErrorInfo, TaskExceptionInfo
from tracecat.dsl.workflow import DSLWorkflow, _raise_workflow_application_error
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.temporal.errors import (
    build_error_transport_detail,
    extract_error_classification,
    extract_error_classifications,
)


def _action_error_info(
    classification: RuntimeErrorClassification,
    *,
    ref: str,
) -> ActionErrorInfo:
    """Build the classification-free payload for a classified failure."""
    return ActionErrorInfo(
        ref=ref,
        message=classification.message,
        type=classification.cause_type or "ApplicationError",
    )


def _capture_workflow_application_error(
    task_exceptions: dict[str, TaskExceptionInfo],
) -> ApplicationError:
    with pytest.raises(ApplicationError) as exc_info:
        _raise_workflow_application_error(task_exceptions)
    return exc_info.value


def _capture_child_failures_application_error(
    *,
    task_ref: str,
    failures: list[tuple[int, BaseException]],
) -> ApplicationError:
    with pytest.raises(ApplicationError) as exc_info:
        raise_child_failures_application_error(
            task_ref=task_ref,
            failures=failures,
        )
    return exc_info.value


def test_workflow_error_selects_one_classification_from_one_aggregate() -> None:
    user_classification = RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
        message="The action failed",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )
    platform_classification = RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
        message="Tracecat could not execute the action",
        retry_disposition=RetryDisposition.RETRYABLE,
    )
    user_detail = _action_error_info(user_classification, ref="fanout[0]")
    platform_detail = _action_error_info(platform_classification, ref="fanout[1]")
    aggregate_error = _capture_application_error(
        user_classification,
        build_error_transport_detail(user_classification, user_detail),
        build_error_transport_detail(platform_classification, platform_detail),
    )

    error = _capture_workflow_application_error(
        {
            "fanout": TaskExceptionInfo(
                exception=aggregate_error,
                details=user_detail,
            )
        }
    )

    assert extract_error_classifications(error) == (platform_classification,)


def test_mixed_child_failures_use_unclassified_aggregate_with_every_child() -> None:
    user_classification = RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
        message="The child action failed",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )

    error = _capture_child_failures_application_error(
        task_ref="fanout",
        failures=[
            (3, _capture_application_error(user_classification)),
            (4, RuntimeError("Legacy platform failure")),
        ],
    )

    assert error.message == "2 child workflow(s) failed"
    assert error.type == ApplicationError.__name__
    assert error.non_retryable is True
    assert extract_error_classifications(error) == ()
    assert len(error.details) == 1
    assert isinstance(error.details[0], dict)
    aggregate = ActionErrorInfo.model_validate(error.details[0]["fanout"])
    assert aggregate.children is not None
    assert [child.ref for child in aggregate.children] == ["fanout[3]", "fanout[4]"]
    assert [child.message for child in aggregate.children] == [
        user_classification.message,
        "Legacy platform failure",
    ]
    with patch("tracecat.dsl.workflow.workflow.patched") as patched_mock:
        DSLWorkflow._upsert_terminal_error_owner(error)
    patched_mock.assert_not_called()


def test_child_cancellation_does_not_erase_classified_causal_failure() -> None:
    user_classification = RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
        message="The child action failed",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )

    error = _capture_child_failures_application_error(
        task_ref="fanout",
        failures=[
            (3, _capture_application_error(user_classification)),
            (4, CancelledError()),
        ],
    )

    classification = extract_error_classification(error)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.cause_type == "ChildWorkflowAggregateError"
    aggregate_transport = parse_classified_action_error_payload(error.details[0])
    assert isinstance(aggregate_transport, ActionErrorTransportDetail)
    assert aggregate_transport.diagnostic is not None
    assert aggregate_transport.diagnostic.children is not None
    assert [child.ref for child in aggregate_transport.diagnostic.children] == [
        "fanout[3]",
        "fanout[4]",
    ]
    assert aggregate_transport.diagnostic.children[1].type == "CancelledError"


def test_legacy_workflow_error_shape_is_unchanged() -> None:
    detail = ActionErrorInfo(ref="action", message="Failed", type="ValueError")
    error = _capture_workflow_application_error(
        {
            "action": TaskExceptionInfo(
                exception=ApplicationError("Failed", non_retryable=True),
                details=detail,
            )
        }
    )

    assert error.non_retryable is True
    assert error.details == ({"action": detail},)
    assert extract_error_classification(error) is None


def test_terminal_cancellation_does_not_erase_classified_causal_failure() -> None:
    user_classification = RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
        message="The action failed",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )
    user_detail = _action_error_info(user_classification, ref="user_action")
    cancelled_detail = ActionErrorInfo(
        ref="cancelled_action",
        message="Cancelled",
        type="CancelledError",
    )

    error = _capture_workflow_application_error(
        {
            "user_action": TaskExceptionInfo(
                exception=_capture_application_error(user_classification),
                details=user_detail,
            ),
            "cancelled_action": TaskExceptionInfo(
                exception=CancelledError(),
                details=cancelled_detail,
            ),
        }
    )

    assert extract_error_classification(error) == user_classification
    assert error.details[0] == {
        "user_action": user_detail,
        "cancelled_action": cancelled_detail,
    }
    assert len(error.details) == 2
