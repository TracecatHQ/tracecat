from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError
from temporalio.exceptions import ApplicationError

from tracecat import config
from tracecat.dsl import init_activities
from tracecat.dsl.init_activities import RunLimitsSnapshot, resolve_run_limits_activity
from tracecat.feature_flags.enums import FeatureFlag
from tracecat.observability.types import PlatformErrorCapture
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.temporal.errors import (
    extract_error_capture,
    extract_error_classification,
)
from tracecat.tiers.activities import (
    GetTierLimitsInput,
    get_tier_limits_activity,
)
from tracecat.tiers.exceptions import DefaultTierNotConfiguredError
from tracecat.tiers.schemas import EffectiveLimits

ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000000111")


@pytest.mark.anyio
async def test_get_tier_limits_activity_classifies_service_failure() -> None:
    diagnostic = "tier diagnostic must not enter history"
    mock_service = AsyncMock()
    mock_service.get_effective_limits.side_effect = RuntimeError(diagnostic)
    with (
        patch(
            "tracecat.tiers.activities.get_async_session_tenant_context_manager",
            return_value=AsyncMock(),
        ),
        patch("tracecat.tiers.activities.TierService", return_value=mock_service),
    ):
        with pytest.raises(ApplicationError) as exc_info:
            await get_tier_limits_activity(GetTierLimitsInput(org_id=ORG_ID))

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.WORKFLOW_BOOTSTRAP_UNAVAILABLE
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert diagnostic not in str(exc_info.value)


@pytest.mark.anyio
async def test_get_tier_limits_activity_maps_missing_default_tier() -> None:
    mock_service = AsyncMock()
    mock_service.get_effective_limits.side_effect = DefaultTierNotConfiguredError()
    with (
        patch(
            "tracecat.tiers.activities.get_async_session_tenant_context_manager",
            return_value=AsyncMock(),
        ),
        patch("tracecat.tiers.activities.TierService", return_value=mock_service),
    ):
        with pytest.raises(ApplicationError) as exc_info:
            await get_tier_limits_activity(GetTierLimitsInput(org_id=ORG_ID))

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.WORKFLOW_BOOTSTRAP_INVALID_DATA
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert "Run database migrations" not in str(exc_info.value)


@pytest.mark.anyio
async def test_get_tier_limits_activity_reads_tier_in_org_scope() -> None:
    """The activity has no ctx_role; a role-derived session would see no org tier."""
    limits = EffectiveLimits(
        api_rate_limit=None,
        api_burst_capacity=None,
        max_concurrent_workflows=3,
        max_action_executions_per_workflow=None,
        max_concurrent_actions=None,
    )
    mock_service = AsyncMock()
    mock_service.get_effective_limits.return_value = limits

    with (
        patch(
            "tracecat.tiers.activities.get_async_session_tenant_context_manager",
            return_value=AsyncMock(),
        ) as tenant_session,
        patch("tracecat.tiers.activities.TierService", return_value=mock_service),
    ):
        result = await get_tier_limits_activity(GetTierLimitsInput(org_id=ORG_ID))

    assert result == limits
    tenant_session.assert_called_once_with(organization_id=ORG_ID)
    mock_service.get_effective_limits.assert_awaited_once_with(ORG_ID)


@pytest.fixture
def limits_flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.WORKFLOW_CONCURRENCY_LIMITS}
    )


@pytest.mark.anyio
async def test_resolve_run_limits_activity_skips_lookup_when_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    lookup = AsyncMock()
    with patch.object(init_activities, "get_effective_limits", new=lookup):
        snapshot = await resolve_run_limits_activity(ORG_ID)

    assert snapshot == RunLimitsSnapshot()
    lookup.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.usefixtures("limits_flag_on")
async def test_resolve_run_limits_activity_returns_the_budget_and_action_limit() -> (
    None
):
    limits = EffectiveLimits(
        api_rate_limit=None,
        api_burst_capacity=None,
        max_concurrent_workflows=None,
        max_action_executions_per_workflow=12,
        max_concurrent_actions=3,
    )
    with patch.object(
        init_activities, "get_effective_limits", new=AsyncMock(return_value=limits)
    ):
        snapshot = await resolve_run_limits_activity(ORG_ID)

    assert snapshot == RunLimitsSnapshot(
        max_action_executions_per_workflow=12, max_concurrent_actions=3
    )


@pytest.mark.anyio
async def test_resolve_run_limits_activity_snapshots_workflow_owned_user_retries_when_limits_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__WORKFLOW_OWNED_USER_RETRIES", True)
    lookup = AsyncMock()
    with patch.object(init_activities, "get_effective_limits", new=lookup):
        snapshot = await resolve_run_limits_activity(ORG_ID)

    assert snapshot == RunLimitsSnapshot(workflow_owned_user_retries=True)
    lookup.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.usefixtures("limits_flag_on")
async def test_resolve_run_limits_activity_snapshots_workflow_owned_user_retries_when_limits_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__WORKFLOW_OWNED_USER_RETRIES", True)
    limits = EffectiveLimits(
        api_rate_limit=None,
        api_burst_capacity=None,
        max_concurrent_workflows=None,
        max_action_executions_per_workflow=12,
        max_concurrent_actions=3,
    )
    with patch.object(
        init_activities, "get_effective_limits", new=AsyncMock(return_value=limits)
    ):
        snapshot = await resolve_run_limits_activity(ORG_ID)

    assert snapshot == RunLimitsSnapshot(
        max_action_executions_per_workflow=12,
        max_concurrent_actions=3,
        workflow_owned_user_retries=True,
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("limits_flag_on")
@pytest.mark.parametrize(
    ("error", "kind", "disposition", "expected_non_retryable"),
    [
        (
            DefaultTierNotConfiguredError(),
            RuntimeErrorKind.WORKFLOW_BOOTSTRAP_INVALID_DATA,
            RetryDisposition.NON_RETRYABLE,
            True,
        ),
        (
            RuntimeError("db down"),
            RuntimeErrorKind.WORKFLOW_BOOTSTRAP_UNAVAILABLE,
            RetryDisposition.RETRYABLE,
            False,
        ),
        (
            ProgrammingError(
                "SELECT * FROM tier",
                {},
                Exception("column tier.missing does not exist"),
            ),
            RuntimeErrorKind.WORKFLOW_BOOTSTRAP_UNAVAILABLE,
            RetryDisposition.RETRYABLE,
            False,
        ),
        (
            OperationalError(
                "SELECT * FROM tier",
                {},
                Exception("connection refused"),
            ),
            RuntimeErrorKind.WORKFLOW_BOOTSTRAP_UNAVAILABLE,
            RetryDisposition.RETRYABLE,
            False,
        ),
    ],
    ids=[
        "default-tier-missing",
        "runtime-error",
        "programming-error",
        "operational-error",
    ],
)
async def test_resolve_run_limits_activity_classifies_lookup_failures(
    error: Exception,
    kind: RuntimeErrorKind,
    disposition: RetryDisposition,
    expected_non_retryable: bool,
) -> None:
    captured: list[tuple[BaseException, object]] = []

    event_id = "a" * 32

    def _fake_capture(err: BaseException, classification, **_kwargs):
        captured.append((err, classification))
        return PlatformErrorCapture.for_error(event_id, classification)

    with (
        patch.object(
            init_activities, "get_effective_limits", new=AsyncMock(side_effect=error)
        ),
        patch(
            "tracecat.temporal.errors.capture_activity_failure",
            side_effect=_fake_capture,
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await resolve_run_limits_activity(ORG_ID)

    assert exc_info.value.non_retryable is expected_non_retryable
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is kind
    assert classification.retry_disposition is disposition
    assert classification.cause_type == type(error).__name__
    assert "SELECT * FROM tier" not in str(exc_info.value)
    assert len(captured) == 1
    assert captured[0] == (error, classification)
    capture_detail = extract_error_capture(exc_info.value, classification)
    assert capture_detail is not None
    assert capture_detail.event_id == event_id
