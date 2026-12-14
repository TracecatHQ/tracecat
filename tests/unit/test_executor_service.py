import asyncio
import base64
import json
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.engine import Engine
from tracecat_ee.tunnels import routing as tunnel_routing
from tracecat_ee.tunnels.routing import TunnelTarget
from tracecat_registry._internal.models import (
    RegistryOAuthSecret,
    RegistrySecret,
    RegistrySecretType,
)

from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_secret_masks
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import (
    ActionRetryPolicy,
    ActionStatement,
    RunActionInput,
    RunContext,
)
from tracecat.exceptions import ExecutionError, TracecatCredentialsError
from tracecat.executor import secret_preprocessors
from tracecat.executor import service as executor_service
from tracecat.executor.schemas import (
    ActionImplementation,
    ExecutorActionErrorInfo,
    ExecutorResultSuccess,
    ResolvedContext,
)
from tracecat.executor.secret_preprocessors import SecretEnvProjection
from tracecat.executor.service import prepare_resolved_context
from tracecat.expressions.policy import build_provenance
from tracecat.identifiers import InternalServiceID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.integrations.enums import OAuthGrantType
from tracecat.logger import logger
from tracecat.registry.lock.types import RegistryLock
from tracecat.secrets import secrets_manager
from tracecat.secrets.constants import MASK_VALUE
from tracecat.secrets.masking import SecretMaskCollector
from tracecat.secrets.types import ActionSecrets


def test_flatten_secrets_supports_runtime_scalar_entries() -> None:
    flattened = secrets_manager.flatten_secrets(
        {
            "aws": {"AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/customer-role"},
            "TRACECAT_AWS_EXTERNAL_ID": "11111111111111111111111111111111",
        }
    )

    assert flattened == {
        "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/customer-role",
        "TRACECAT_AWS_EXTERNAL_ID": "11111111111111111111111111111111",
    }


def test_flatten_secrets_rejects_runtime_scalar_key_collisions() -> None:
    with pytest.raises(ValueError, match="TRACECAT_AWS_EXTERNAL_ID"):
        secrets_manager.flatten_secrets(
            {
                "aws": {"TRACECAT_AWS_EXTERNAL_ID": "customer-value"},
                "TRACECAT_AWS_EXTERNAL_ID": "11111111111111111111111111111111",
            }
        )


@pytest.mark.anyio
async def test_get_action_secrets_passes_sets_to_auth_sandbox(mocker):
    """Test that get_action_secrets correctly passes secrets as sets to AuthSandbox."""
    # Create registry secrets with both required and optional
    action_secrets: set[RegistrySecretType] = {
        RegistrySecret(name="required_secret1", keys=["REQ_KEY1"], optional=False),
        RegistrySecret(name="required_secret2", keys=["REQ_KEY2"], optional=False),
        RegistrySecret(name="optional_secret1", keys=["OPT_KEY1"], optional=True),
        RegistrySecret(name="optional_secret2", keys=["OPT_KEY2"], optional=True),
    }

    # Mock templated secrets from args
    mocker.patch(
        "tracecat.expressions.eval.extract_templated_secrets",
        return_value=["args_secret1", "args_secret2"],
    )
    mocker.patch(
        "tracecat.secrets.secrets_manager.get_runtime_env", return_value="test_env"
    )

    # Mock AuthSandbox to capture call arguments
    mock_sandbox = mocker.MagicMock()
    mock_sandbox.secrets = {}
    mock_sandbox.__aenter__.return_value = mock_sandbox
    mock_sandbox.__aexit__.return_value = None

    auth_sandbox_mock = mocker.patch("tracecat.secrets.secrets_manager.AuthSandbox")
    auth_sandbox_mock.return_value = mock_sandbox

    # Run the function
    await secrets_manager.get_action_secrets(
        secret_exprs={"args_secret1", "args_secret2"}, action_secrets=action_secrets
    )

    # Verify AuthSandbox was called with sets, not lists
    auth_sandbox_mock.assert_called_once()
    _call_args, call_kwargs = auth_sandbox_mock.call_args

    # Verify that secrets parameter is a set
    assert isinstance(call_kwargs["secrets"], set)
    expected_secrets = {
        "required_secret1",
        "required_secret2",
        "optional_secret1",
        "optional_secret2",
        "args_secret1",
        "args_secret2",
    }
    assert call_kwargs["secrets"] == expected_secrets

    # Verify that optional_secrets parameter is a set
    assert isinstance(call_kwargs["optional_secrets"], set)
    expected_optional_secrets = {"optional_secret1", "optional_secret2"}
    assert call_kwargs["optional_secrets"] == expected_optional_secrets

    # Verify environment parameter
    assert call_kwargs["environment"] == "test_env"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("explicit_env", "expected_env"),
    [
        ("environment_a", "environment_a"),
        ("", ""),
        (None, "runtime_env"),
    ],
)
async def test_get_action_secrets_uses_explicit_environment(
    mocker, explicit_env: str | None, expected_env: str
):
    """Explicit environment overrides ctx_run, and empty string does not fall back."""
    mocker.patch(
        "tracecat.secrets.secrets_manager.get_runtime_env", return_value="runtime_env"
    )
    mock_sandbox = mocker.MagicMock()
    mock_sandbox.secrets = {}
    mock_sandbox.__aenter__.return_value = mock_sandbox
    mock_sandbox.__aexit__.return_value = None
    auth_sandbox_mock = mocker.patch(
        "tracecat.secrets.secrets_manager.AuthSandbox", return_value=mock_sandbox
    )

    await secrets_manager.get_action_secrets(
        secret_exprs=set(), action_secrets=set(), environment=explicit_env
    )

    assert auth_sandbox_mock.call_args.kwargs["environment"] == expected_env


@pytest.mark.parametrize("secret_name", ["aws", "amazon_bedrock"])
@pytest.mark.anyio
async def test_get_action_secrets_injects_runtime_aws_external_id(
    mocker, secret_name: str
):
    action_secrets: set[RegistrySecretType] = {
        RegistrySecret(name=secret_name, keys=["AWS_ROLE_ARN"], optional=False),
    }
    mocker.patch(
        "tracecat.secrets.secrets_manager.get_runtime_env", return_value="test_env"
    )

    sandbox = mocker.AsyncMock()
    sandbox.secrets = {
        secret_name: {
            "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/customer-role",
        }
    }
    sandbox.__aenter__.return_value = sandbox
    sandbox.__aexit__.return_value = None
    mocker.patch("tracecat.secrets.secrets_manager.AuthSandbox", return_value=sandbox)
    mocker.patch(
        "tracecat.secrets.secrets_manager.build_workspace_external_id",
        return_value="tracecat-ws-deadbeef",
    )

    token = secrets_manager.ctx_role.set(
        Role(
            type="service",
            workspace_id=UUID("11111111-1111-1111-1111-111111111111"),
            service_id="tracecat-executor",
        )
    )
    try:
        secrets = await secrets_manager.get_action_secrets(
            secret_exprs=set(), action_secrets=action_secrets
        )
    finally:
        secrets_manager.ctx_role.reset(token)

    assert secrets["TRACECAT_AWS_EXTERNAL_ID"] == "tracecat-ws-deadbeef"


_AZURE_OAUTH_SECRETS: set[RegistrySecretType] = {
    RegistryOAuthSecret(
        provider_id="azure_log_analytics",
        grant_type="authorization_code",
    ),
    RegistryOAuthSecret(
        provider_id="azure_log_analytics",
        grant_type="client_credentials",
        optional=True,
    ),
}
_OAUTH_TOKENS = {
    OAuthGrantType.AUTHORIZATION_CODE: "user-token",
    OAuthGrantType.CLIENT_CREDENTIALS: "service-token",
}
_OAUTH_EXPIRIES = {
    OAuthGrantType.AUTHORIZATION_CODE: datetime(2030, 1, 1, 1, tzinfo=UTC),
    OAuthGrantType.CLIENT_CREDENTIALS: datetime(2030, 1, 1, 0, 30, tzinfo=UTC),
}


def _patch_oauth_secret_env(mocker, grant_types: list[OAuthGrantType]):
    mocker.patch("tracecat.expressions.eval.extract_templated_secrets", return_value=[])
    mocker.patch(
        "tracecat.secrets.secrets_manager.get_runtime_env", return_value="test_env"
    )

    sandbox = mocker.AsyncMock()
    sandbox.secrets = {}
    sandbox.__aenter__.return_value = sandbox
    sandbox.__aexit__.return_value = None
    mocker.patch("tracecat.secrets.secrets_manager.AuthSandbox", return_value=sandbox)

    integrations = []
    for grant_type in grant_types:
        integration = mocker.MagicMock()
        integration.provider_id = "azure_log_analytics"
        integration.grant_type = grant_type
        integration.expires_at = _OAUTH_EXPIRIES[grant_type]
        integrations.append(integration)

    service = mocker.AsyncMock()
    service.list_integrations.return_value = integrations
    service.refresh_token_if_needed.side_effect = lambda integration: integration
    service.get_access_token.side_effect = lambda integration: SecretStr(
        _OAUTH_TOKENS[integration.grant_type]
    )

    @asynccontextmanager
    async def service_cm():
        yield service

    mocker.patch(
        "tracecat.secrets.secrets_manager.IntegrationService.with_session",
        return_value=service_cm(),
    )
    return service


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("grant_types", "expected"),
    [
        pytest.param(
            [OAuthGrantType.AUTHORIZATION_CODE],
            {"AZURE_LOG_ANALYTICS_USER_TOKEN": "user-token"},
            id="skips_missing_optional_oauth",
        ),
        pytest.param(
            [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS],
            {
                "AZURE_LOG_ANALYTICS_USER_TOKEN": "user-token",
                "AZURE_LOG_ANALYTICS_SERVICE_TOKEN": "service-token",
            },
            id="merges_multiple_oauth_tokens",
        ),
    ],
)
async def test_get_action_secrets_resolves_oauth_tokens(
    mocker, grant_types: list[OAuthGrantType], expected: dict[str, str]
):
    _patch_oauth_secret_env(mocker, grant_types)

    secrets = await secrets_manager.get_action_secrets(
        secret_exprs=set(), action_secrets=_AZURE_OAUTH_SECRETS
    )

    assert secrets["azure_log_analytics_oauth"] == expected


@pytest.mark.anyio
async def test_resolve_action_secrets_reports_earliest_oauth_expiry(mocker):
    """The earliest token expiry bounds how long a loop may reuse the tokens."""
    _patch_oauth_secret_env(
        mocker, [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS]
    )

    resolved = await secrets_manager.resolve_action_secrets(
        secret_exprs=set(), action_secrets=_AZURE_OAUTH_SECRETS
    )

    assert resolved.expires_at == _OAUTH_EXPIRIES[OAuthGrantType.CLIENT_CREDENTIALS]


@pytest.mark.anyio
async def test_resolve_action_secrets_log_record_serializes(mocker):
    """The secrets log record survives Loguru's built-in JSON serialization."""
    _patch_oauth_secret_env(
        mocker, [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS]
    )
    messages: list[str] = []
    sink_id = logger.add(
        messages.append,
        level="INFO",
        serialize=True,
        catch=False,
        filter=lambda record: record["message"] == "Handling secrets",
    )
    try:
        await secrets_manager.resolve_action_secrets(
            secret_exprs={
                "azure_log_analytics_oauth.AZURE_LOG_ANALYTICS_SERVICE_TOKEN"
            },
            action_secrets=_AZURE_OAUTH_SECRETS,
        )
    finally:
        logger.remove(sink_id)

    [message] = messages
    extra = json.loads(message)["record"]["extra"]
    assert extra["oauth_provider_ids"] == [
        "azure_log_analytics (authorization_code)",
        "azure_log_analytics (client_credentials)",
    ]
    assert extra["args_oauth_token_names"] == {
        "azure_log_analytics (client_credentials)": "AZURE_LOG_ANALYTICS_SERVICE_TOKEN"
    }


@pytest.mark.parametrize(
    "failing_call",
    [
        pytest.param(lambda service: service.get_access_token, id="token"),
        pytest.param(lambda service: service.list_integrations, id="integrations"),
    ],
)
@pytest.mark.anyio
async def test_resolve_action_secrets_marks_skipped_oauth_lookup_partial(
    mocker, failing_call
):
    """A swallowed OAuth failure is reported so a loop does not share the gap."""
    _patch_oauth_secret_env(mocker, [OAuthGrantType.AUTHORIZATION_CODE])
    complete = await secrets_manager.resolve_action_secrets(
        secret_exprs=set(), action_secrets=_AZURE_OAUTH_SECRETS
    )

    service = _patch_oauth_secret_env(mocker, [OAuthGrantType.AUTHORIZATION_CODE])
    failing_call(service).side_effect = ConnectionError("transient")
    partial = await secrets_manager.resolve_action_secrets(
        secret_exprs=set(), action_secrets=_AZURE_OAUTH_SECRETS
    )

    assert complete.partial is False
    assert partial.partial is True
    assert "azure_log_analytics_oauth" not in partial.values


@pytest.mark.anyio
async def test_get_action_secrets_missing_required_oauth_raises(mocker):
    """Required OAuth integrations should surface a credentials error."""
    _patch_oauth_secret_env(mocker, [])

    with pytest.raises(TracecatCredentialsError):
        await secrets_manager.get_action_secrets(
            secret_exprs=set(),
            action_secrets={
                RegistryOAuthSecret(
                    provider_id="azure_log_analytics",
                    grant_type="authorization_code",
                )
            },
        )


@pytest.mark.anyio
async def test_invoke_once_offloads_root_secret_masking(mocker):
    role = Role(
        type="service",
        organization_id=UUID(int=1),
        service_id="tracecat-executor",
    )
    action_input = mocker.Mock()
    action_input.task.action = "core.transform.reshape"
    action_input.task.retry_policy = ActionRetryPolicy()
    action_input.registry_lock = {}
    action_input.exec_context = {}
    action_result = {"value": "secret"}
    masked_result = {"value": "***"}
    resolved_context = mocker.Mock(logical_time=mocker.sentinel.logical_time)
    prepared_context = executor_service.PreparedContext(
        resolved_context=resolved_context,
        mask_values={"secret"},
    )

    mocker.patch.object(
        executor_service.registry_resolver,
        "prefetch_lock",
        new=mocker.AsyncMock(),
    )
    mocker.patch.object(
        executor_service,
        "prepare_resolved_context",
        new=mocker.AsyncMock(return_value=prepared_context),
    )
    mocker.patch.object(
        executor_service,
        "_invoke_step",
        new=mocker.AsyncMock(return_value=action_result),
    )
    to_thread = mocker.patch.object(
        executor_service.asyncio,
        "to_thread",
        new=mocker.AsyncMock(return_value=masked_result),
    )

    result = await executor_service.invoke_once(
        backend=mocker.Mock(),
        input=action_input,
        ctx=executor_service.DispatchActionContext(role=role),
    )

    assert result == masked_result
    to_thread.assert_awaited_once_with(
        executor_service.apply_masks_object,
        action_result,
        masks={"secret"},
        mask_keys=True,
        max_nodes=config.TRACECAT__EXECUTOR_MAX_MASK_WALK_NODES,
    )


_RESULT_SECRET = "result-secret-value"
_OTHER_RESULT_SECRET = "other-result-secret"


async def _invoke_once_with_result(mocker, action_result: object) -> object:
    """Run invoke_once with a stubbed step result and the real masking offload."""
    role = Role(
        type="service",
        organization_id=UUID(int=1),
        service_id="tracecat-executor",
    )
    action_input = mocker.Mock()
    action_input.task.action = "core.transform.reshape"
    action_input.task.retry_policy = ActionRetryPolicy()
    action_input.registry_lock = {}
    action_input.exec_context = {}
    prepared_context = executor_service.PreparedContext(
        resolved_context=mocker.Mock(logical_time=mocker.sentinel.logical_time),
        mask_values={_RESULT_SECRET, _OTHER_RESULT_SECRET},
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "prefetch_lock",
        new=mocker.AsyncMock(),
    )
    mocker.patch.object(
        executor_service,
        "prepare_resolved_context",
        new=mocker.AsyncMock(return_value=prepared_context),
    )
    mocker.patch.object(
        executor_service,
        "_invoke_step",
        new=mocker.AsyncMock(return_value=action_result),
    )
    return await executor_service.invoke_once(
        backend=mocker.Mock(),
        input=action_input,
        ctx=executor_service.DispatchActionContext(role=role),
    )


@pytest.mark.anyio
async def test_invoke_once_masks_secret_result_keys(mocker):
    """A secret used as a result mapping key is persisted as the mask value."""
    result = await _invoke_once_with_result(mocker, {_RESULT_SECRET: "ok"})

    assert result == {MASK_VALUE: "ok"}


@pytest.mark.anyio
async def test_invoke_once_masks_nested_secret_result_keys(mocker):
    """Secret keys are masked inside mappings nested in lists and mappings."""
    result = await _invoke_once_with_result(
        mocker,
        {
            "items": [{f"prefix-{_RESULT_SECRET}": 1}],
            "outer": {"inner": {_RESULT_SECRET: [_RESULT_SECRET]}},
        },
    )

    assert result == {
        "items": [{f"prefix-{MASK_VALUE}": 1}],
        "outer": {"inner": {MASK_VALUE: [MASK_VALUE]}},
    }


@pytest.mark.anyio
async def test_invoke_once_leaves_non_secret_result_keys_unchanged(mocker):
    """Results without secrets keep their keys, values, and types."""
    action_result = {"status": "ok", "count": 2, "rows": [{"id": "a", "n": None}]}

    result = await _invoke_once_with_result(mocker, action_result)

    assert result == action_result


@pytest.mark.anyio
async def test_invoke_once_collapses_colliding_masked_result_keys(mocker):
    """Two secret keys mask to one key; the later entry's value wins."""
    result = await _invoke_once_with_result(
        mocker,
        {_RESULT_SECRET: "first", _OTHER_RESULT_SECRET: "second"},
    )

    assert result == {MASK_VALUE: "second"}


def _expression_policy_role(service_id: InternalServiceID) -> Role:
    return Role(
        type="service",
        organization_id=UUID(int=1),
        workspace_id=UUID(int=2),
        service_id=service_id,
    )


def _expression_policy_input(
    action_name: str, args: Mapping[str, object]
) -> RunActionInput:
    wf_id = WorkflowUUID.new_uuid4()
    return RunActionInput(
        task=ActionStatement(ref="a", action=action_name, args=args),
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=generate_exec_id(wf_id),
            wf_run_id=uuid.uuid4(),
            environment="default",
            logical_time=datetime.now(UTC),
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "v1"},
            actions={action_name: "tracecat_registry"},
        ),
    )


def _patch_expression_policy_resolution(
    mocker,
    *,
    action_name: str,
    action_secrets: set[RegistrySecretType],
    fetched_secrets: dict[str, dict[str, str]],
    workspace_variables: dict[str, dict[str, str]],
):
    """Stub registry and credential IO around argument expression handling."""
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            return_value=ActionImplementation(
                type="udf",
                action_name=action_name,
                module="tracecat_registry.integrations.core.transform",
                name="reshape",
            )
        ),
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "collect_action_secrets_from_manifest",
        new=mocker.AsyncMock(return_value=action_secrets),
    )
    get_action_secrets = mocker.patch.object(
        executor_service.secrets_manager,
        "resolve_action_secrets",
        new=mocker.AsyncMock(return_value=ActionSecrets(values=fetched_secrets)),
    )
    get_workspace_variables = mocker.patch.object(
        executor_service,
        "get_workspace_variables",
        new=mocker.AsyncMock(return_value=workspace_variables),
    )
    mocker.patch.object(
        executor_service,
        "_mint_action_executor_token",
        return_value="token",
    )
    project_secret_env = mocker.patch.object(
        executor_service,
        "project_secret_env",
        new=mocker.AsyncMock(
            return_value=SecretEnvProjection(
                env={"TOKEN": "runtime-secret"},
                mask_values={"runtime-secret"},
            )
        ),
    )
    return get_action_secrets, get_workspace_variables, project_secret_env


@pytest.mark.parametrize("service_id", ["tracecat-executor", "tracecat-mcp"])
@pytest.mark.parametrize(
    ("action_name", "preserved_parameter", "runtime_parameter"),
    [
        ("core.workflow.edit_workflow", "patch_ops", "workflow_id"),
        ("core.workflow.create_workflow", "definition_yaml", "unmapped_parameter"),
    ],
)
@pytest.mark.anyio
async def test_prepare_resolved_context_preserves_only_mapped_parameter(
    mocker,
    service_id: InternalServiceID,
    action_name: str,
    preserved_parameter: str,
    runtime_parameter: str,
):
    """Mapped workflow source stays literal for workflow and agent callers."""
    preserved_source: object
    if preserved_parameter == "patch_ops":
        preserved_source = [
            {
                "op": "add",
                "path": "/definition/actions/-",
                "value": {
                    "${{ VARS.source.key }}": [
                        "${{ SECRETS.source.TOKEN }}",
                        "${{ FN.now() }}",
                    ]
                },
            }
        ]
    else:
        preserved_source = (
            "definition:\n"
            "  actions:\n"
            "    - args:\n"
            "        token: ${{ SECRETS.source.TOKEN }}\n"
            "        generated_at: ${{ FN.now() }}\n"
        )
    args = {
        runtime_parameter: ("${{ SECRETS.runtime.TOKEN }}:${{ VARS.runtime.value }}"),
        preserved_parameter: preserved_source,
    }
    action_secrets: set[RegistrySecretType] = {
        RegistrySecret(name="declared", keys=["KEY"], optional=False)
    }
    get_action_secrets, get_workspace_variables, _ = (
        _patch_expression_policy_resolution(
            mocker,
            action_name=action_name,
            action_secrets=action_secrets,
            fetched_secrets={
                "runtime": {"TOKEN": "runtime-secret"},
                "declared": {"KEY": "declared-secret"},
            },
            workspace_variables={"runtime": {"value": "runtime-variable"}},
        )
    )
    mocker.patch.object(
        executor_service.config,
        "TRACECAT__UNSAFE_DISABLE_SM_MASKING",
        False,
    )

    prepared = await prepare_resolved_context(
        input=_expression_policy_input(action_name, args),
        role=_expression_policy_role(service_id),
    )

    assert prepared.resolved_context.evaluated_args == {
        runtime_parameter: "runtime-secret:runtime-variable",
        preserved_parameter: preserved_source,
    }
    assert get_action_secrets.await_args.kwargs == {
        "secret_exprs": {"runtime.TOKEN"},
        "action_secrets": action_secrets,
    }
    assert get_workspace_variables.await_args.kwargs["variable_exprs"] == {"runtime"}
    # Masks union the raw fetched secrets (derived before argument evaluation so
    # they exist when it raises) with the projection's own masks. "declared-secret"
    # is fetched into the evaluation context, so it must be masked even though the
    # stubbed projection above only reports "runtime-secret".
    assert prepared.mask_values == {"runtime-secret", "declared-secret"}


@pytest.mark.parametrize("service_id", ["tracecat-executor", "tracecat-mcp"])
@pytest.mark.anyio
async def test_prepare_resolved_context_redacts_secrets_before_collection(
    mocker,
    service_id: InternalServiceID,
):
    """Durable content resolves safe expressions without fetching direct secrets."""
    action_name = "core.cases.create_comment"
    action_secrets: set[RegistrySecretType] = {
        RegistrySecret(name="declared", keys=["KEY"], optional=False)
    }
    get_action_secrets, get_workspace_variables, _ = (
        _patch_expression_policy_resolution(
            mocker,
            action_name=action_name,
            action_secrets=action_secrets,
            fetched_secrets={
                "runtime": {"TOKEN": "runtime-secret"},
                "declared": {"KEY": "declared-secret"},
            },
            workspace_variables={"runtime": {"value": "api.example.com"}},
        )
    )
    args = {
        "case_id": "${{ SECRETS.runtime.TOKEN }}",
        "content": (
            "Host: ${{ VARS.runtime.value }}, "
            "token: ${{ SECRETS.source.TOKEN }}, "
            "encoded: "
            "${{ FN.to_base64(SECRETS.source.TOKEN + VARS.source.suffix) }}"
        ),
    }

    prepared = await prepare_resolved_context(
        input=_expression_policy_input(action_name, args),
        role=_expression_policy_role(service_id),
    )

    assert prepared.resolved_context.evaluated_args == {
        "case_id": "runtime-secret",
        "content": (
            f"Host: api.example.com, token: {MASK_VALUE}, encoded: {MASK_VALUE}"
        ),
    }
    assert get_action_secrets.await_args.kwargs == {
        "secret_exprs": {"runtime.TOKEN"},
        "action_secrets": action_secrets,
    }
    assert get_workspace_variables.await_args.kwargs["variable_exprs"] == {"runtime"}


@pytest.mark.parametrize(
    ("action_name", "parameter"),
    [
        ("core.transform.reshape", "patch_ops"),
        ("core.transform.reshape", "content"),
        ("core.transform.reshape", "title"),
        ("core.workflow.edit_workflow", "workflow_id"),
    ],
)
@pytest.mark.anyio
async def test_prepare_resolved_context_resolves_unmapped_parameters(
    mocker,
    action_name: str,
    parameter: str,
):
    """Policy matching requires the exact action and parameter pair."""
    get_action_secrets, get_workspace_variables, _ = (
        _patch_expression_policy_resolution(
            mocker,
            action_name=action_name,
            action_secrets=set(),
            fetched_secrets={"runtime": {"TOKEN": "runtime-secret"}},
            workspace_variables={},
        )
    )
    args = {parameter: "${{ SECRETS.runtime.TOKEN }}"}

    prepared = await prepare_resolved_context(
        input=_expression_policy_input(action_name, args),
        role=_expression_policy_role("tracecat-executor"),
    )

    assert prepared.resolved_context.evaluated_args == {parameter: "runtime-secret"}
    assert get_action_secrets.await_args.kwargs["secret_exprs"] == {"runtime.TOKEN"}
    assert get_workspace_variables.await_args.kwargs["variable_exprs"] == set()


@pytest.mark.parametrize(
    ("action_name", "parameter"),
    [
        ("core.http_poll", "headers"),
        ("core.http_request", "auth"),
        ("core.http_request", "headers"),
        ("core.http_request", "params"),
    ],
)
@pytest.mark.anyio
async def test_prepare_resolved_context_resolves_explicit_parameters(
    mocker,
    action_name: str,
    parameter: str,
):
    get_action_secrets, get_workspace_variables, _ = (
        _patch_expression_policy_resolution(
            mocker,
            action_name=action_name,
            action_secrets=set(),
            fetched_secrets={"runtime": {"TOKEN": "runtime-secret"}},
            workspace_variables={},
        )
    )
    args = {parameter: "${{ SECRETS.runtime.TOKEN }}"}

    prepared = await prepare_resolved_context(
        input=_expression_policy_input(action_name, args),
        role=_expression_policy_role("tracecat-executor"),
    )

    assert prepared.resolved_context.evaluated_args == {parameter: "runtime-secret"}
    assert get_action_secrets.await_args.kwargs["secret_exprs"] == {"runtime.TOKEN"}
    assert get_workspace_variables.await_args.kwargs["variable_exprs"] == set()


def _policy_source_provenance(args: dict[str, object]):
    return build_provenance(args)


@pytest.mark.parametrize(
    ("step_action", "step_args", "source_value", "evaluated_value", "expected_args"),
    [
        (
            "core.cases.create_comment",
            {
                "case_id": "case-123",
                "content": ("Host ${{ VARS.runtime.host }}, token ${{ inputs.value }}"),
            },
            "${{ SECRETS.runtime.TOKEN }}",
            "runtime-secret",
            {
                "case_id": "case-123",
                "content": f"Host api.example.com, token {MASK_VALUE}",
            },
        ),
        (
            "core.cases.create_comment",
            {
                "case_id": "case-123",
                "content": '${{ inputs.value || "fallback" }}',
            },
            "${{ SECRETS.runtime.TOKEN }}",
            "runtime-secret",
            {
                "case_id": "case-123",
                "content": MASK_VALUE,
            },
        ),
        (
            "core.cases.create_comment",
            {
                "case_id": "case-123",
                "content": "${{ inputs.value }}",
            },
            "${{ ACTIONS.fetch.result.body }}",
            "upstream-value",
            {
                "case_id": "case-123",
                "content": "upstream-value",
            },
        ),
        (
            "core.workflow.edit_workflow",
            {
                "workflow_id": "wf-123",
                "patch_ops": "${{ inputs.value }}",
            },
            [
                {
                    "op": "add",
                    "path": "/definition/actions/-",
                    "value": "${{ SECRETS.runtime.TOKEN }}",
                }
            ],
            [
                {
                    "op": "add",
                    "path": "/definition/actions/-",
                    "value": "runtime-secret",
                }
            ],
            {
                "workflow_id": "wf-123",
                "patch_ops": [
                    {
                        "op": "add",
                        "path": "/definition/actions/-",
                        "value": "${{ SECRETS.runtime.TOKEN }}",
                    }
                ],
            },
        ),
    ],
)
@pytest.mark.anyio
async def test_template_step_applies_target_action_expression_policy(
    mocker,
    step_action: str,
    step_args: dict[str, object],
    source_value: object,
    evaluated_value: object,
    expected_args: dict[str, object],
):
    """Template input source reaches the target action's policy boundary."""
    template_action = "testing.policy_wrapper"
    action_input = _expression_policy_input(
        template_action,
        {"value": source_value},
    )
    role = _expression_policy_role("tracecat-executor")
    parent_resolved = ResolvedContext(
        secrets={"runtime": {"TOKEN": "runtime-secret"}},
        variables={"runtime": {"host": "api.example.com"}},
        action_impl=ActionImplementation(
            type="template",
            action_name=template_action,
            template_definition={
                "name": "policy_wrapper",
                "namespace": "testing",
                "title": "Policy wrapper",
                "description": "Exercises a protected sink",
                "display_group": "Testing",
                "expects": {},
                "steps": [
                    {
                        "ref": "persist",
                        "action": step_action,
                        "args": step_args,
                    }
                ],
                "returns": "${{ steps.persist.result }}",
            },
        ),
        evaluated_args={"value": evaluated_value},
        workspace_id=str(role.workspace_id),
        workflow_id=str(action_input.run_context.wf_id),
        run_id=str(action_input.run_context.wf_run_id),
        executor_token="parent-token",
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            return_value=ActionImplementation(type="udf", action_name=step_action)
        ),
    )
    mocker.patch.object(
        executor_service,
        "_mint_action_executor_token",
        return_value="step-token",
    )
    backend = mocker.Mock()
    backend.execute = mocker.AsyncMock(
        return_value=ExecutorResultSuccess(result={"persisted": True})
    )

    result = await executor_service._execute_template_action(
        backend=backend,
        input=action_input,
        ctx=executor_service.DispatchActionContext(role=role),
        resolved_context=parent_resolved,
        timeout=30,
        provenance=_policy_source_provenance({"value": source_value}),
    )

    assert result == {"persisted": True}
    step_resolved = backend.execute.await_args.kwargs["resolved_context"]
    assert step_resolved.evaluated_args == expected_args


@pytest.mark.anyio
async def test_template_step_result_stays_runtime_data_for_field_policy(mocker):
    """Diagnostic masking does not rewrite values supplied to later actions."""
    source_value = "${{ SECRETS.runtime.TOKEN }}"
    action_input = _expression_policy_input(
        "testing.policy_wrapper",
        {"value": source_value},
    )
    role = _expression_policy_role("tracecat-executor")
    parent_resolved = _policy_wrapper_resolved(
        action_input,
        role,
        steps=[
            {
                "ref": "normalize",
                "action": "core.transform.reshape",
                "args": {"value": "${{ inputs.value }}"},
            },
            {
                "ref": "persist",
                "action": "core.cases.create_comment",
                "args": {
                    "case_id": "case-123",
                    "content": "${{ steps.normalize.result }}",
                },
            },
        ],
        evaluated_args={"value": "runtime-secret"},
        variables={},
        secrets={"runtime": {"TOKEN": "runtime-secret"}},
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            side_effect=[
                ActionImplementation(type="udf", action_name="core.transform.reshape"),
                ActionImplementation(
                    type="udf", action_name="core.cases.create_comment"
                ),
            ]
        ),
    )
    mocker.patch.object(
        executor_service,
        "_mint_action_executor_token",
        return_value="step-token",
    )
    backend = mocker.Mock()
    backend.execute = mocker.AsyncMock(
        side_effect=[
            ExecutorResultSuccess(result="runtime-secret"),
            ExecutorResultSuccess(result={"persisted": True}),
        ]
    )

    await executor_service._execute_template_action(
        backend=backend,
        input=action_input,
        ctx=executor_service.DispatchActionContext(role=role),
        resolved_context=parent_resolved,
        timeout=30,
        provenance=_policy_source_provenance({"value": source_value}),
    )

    sink_resolved = backend.execute.await_args_list[1].kwargs["resolved_context"]
    assert sink_resolved.evaluated_args == {
        "case_id": "case-123",
        "content": "runtime-secret",
    }


@pytest.mark.anyio
async def test_compound_secret_dependency_reaches_nested_template_sink(mocker):
    """Secret dependency survives composition and a nested template boundary."""
    source_value = "${{ SECRETS.runtime.TOKEN }}"
    action_input = _expression_policy_input(
        "testing.policy_wrapper",
        {"value": source_value},
    )
    role = _expression_policy_role("tracecat-executor")
    inner_template = ActionImplementation(
        type="template",
        action_name="testing.inner_wrapper",
        template_definition={
            "name": "inner_wrapper",
            "namespace": "testing",
            "title": "Inner wrapper",
            "description": "Calls a protected sink",
            "display_group": "Testing",
            "expects": {},
            "steps": [
                {
                    "ref": "persist",
                    "action": "core.cases.create_comment",
                    "args": {
                        "case_id": "case-123",
                        "content": "${{ inputs.value }}",
                    },
                }
            ],
            "returns": "done",
        },
    )
    parent_resolved = _policy_wrapper_resolved(
        action_input,
        role,
        steps=[
            {
                "ref": "inner",
                "action": "testing.inner_wrapper",
                "args": {
                    "value": '${{ inputs.value || "fallback" }}',
                },
            }
        ],
        evaluated_args={"value": "runtime-secret"},
        variables={},
        secrets={"runtime": {"TOKEN": "runtime-secret"}},
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            side_effect=[
                inner_template,
                ActionImplementation(
                    type="udf",
                    action_name="core.cases.create_comment",
                ),
            ]
        ),
    )
    mocker.patch.object(
        executor_service,
        "_mint_action_executor_token",
        return_value="step-token",
    )
    backend = mocker.Mock()
    backend.execute = mocker.AsyncMock(
        return_value=ExecutorResultSuccess(result={"persisted": True})
    )

    await executor_service._execute_template_action(
        backend=backend,
        input=action_input,
        ctx=executor_service.DispatchActionContext(role=role),
        resolved_context=parent_resolved,
        timeout=30,
        provenance=_policy_source_provenance({"value": source_value}),
    )

    sink_resolved = backend.execute.await_args.kwargs["resolved_context"]
    assert sink_resolved.evaluated_args == {
        "case_id": "case-123",
        "content": MASK_VALUE,
    }


def _policy_wrapper_resolved(
    action_input: RunActionInput,
    role: Role,
    *,
    steps: list[dict[str, object]],
    evaluated_args: dict[str, object],
    variables: dict[str, dict[str, str]],
    secrets: dict[str, dict[str, str]] | None = None,
    expects: dict[str, object] | None = None,
) -> ResolvedContext:
    return ResolvedContext(
        secrets=secrets or {},
        variables=variables,
        action_impl=ActionImplementation(
            type="template",
            action_name="testing.policy_wrapper",
            template_definition={
                "name": "policy_wrapper",
                "namespace": "testing",
                "title": "Policy wrapper",
                "description": "Exercises a protected sink",
                "display_group": "Testing",
                "expects": expects or {},
                "steps": steps,
                "returns": "done",
            },
        ),
        evaluated_args=evaluated_args,
        workspace_id=str(role.workspace_id),
        workflow_id=str(action_input.run_context.wf_id),
        run_id=str(action_input.run_context.wf_run_id),
        executor_token="parent-token",
    )


@pytest.mark.anyio
async def test_template_step_result_stays_inert_in_redact_parameter(mocker):
    """Materialized step results are grafted as data, never re-expanded as source."""
    action_input = _expression_policy_input("testing.policy_wrapper", {})
    role = _expression_policy_role("tracecat-executor")
    parent_resolved = _policy_wrapper_resolved(
        action_input,
        role,
        steps=[
            {
                "ref": "fetch",
                "action": "core.transform.reshape",
                "args": {"value": "external"},
            },
            {
                "ref": "persist",
                "action": "core.cases.create_comment",
                "args": {
                    "case_id": "case-123",
                    "content": "Summary: ${{ steps.fetch.result.note }}",
                },
            },
        ],
        evaluated_args={},
        variables={"runtime": {"host": "api.example.com"}},
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            return_value=ActionImplementation(
                type="udf", action_name="core.transform.reshape"
            )
        ),
    )
    mocker.patch.object(
        executor_service, "_mint_action_executor_token", return_value="step-token"
    )
    backend = mocker.Mock()
    backend.execute = mocker.AsyncMock(
        side_effect=[
            ExecutorResultSuccess(result={"note": "${{ VARS.runtime.host }}"}),
            ExecutorResultSuccess(result={"persisted": True}),
        ]
    )

    await executor_service._execute_template_action(
        backend=backend,
        input=action_input,
        ctx=executor_service.DispatchActionContext(role=role),
        resolved_context=parent_resolved,
        timeout=30,
        provenance={},
    )

    persist_resolved = backend.execute.await_args_list[1].kwargs["resolved_context"]
    assert persist_resolved.evaluated_args == {
        "case_id": "case-123",
        "content": "Summary: ${{ VARS.runtime.host }}",
    }


@pytest.mark.anyio
async def test_omitted_template_default_seeds_preserve_provenance(mocker):
    default_ops = [
        {
            "op": "add",
            "path": "/definition/actions/-",
            "value": "${{ SECRETS.runtime.TOKEN }}",
        }
    ]
    action_input = _expression_policy_input("testing.policy_wrapper", {})
    role = _expression_policy_role("tracecat-executor")
    parent_resolved = _policy_wrapper_resolved(
        action_input,
        role,
        steps=[
            {
                "ref": "persist",
                "action": "core.workflow.edit_workflow",
                "args": {
                    "workflow_id": "wf-123",
                    "patch_ops": "${{ inputs.ops }}",
                },
            }
        ],
        evaluated_args={},
        variables={},
        expects={"ops": {"type": "Any", "default": default_ops}},
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            return_value=ActionImplementation(
                type="udf",
                action_name="core.workflow.edit_workflow",
            )
        ),
    )
    mocker.patch.object(
        executor_service,
        "_mint_action_executor_token",
        return_value="step-token",
    )
    backend = mocker.Mock()
    backend.execute = mocker.AsyncMock(
        return_value=ExecutorResultSuccess(result={"persisted": True})
    )

    await executor_service._execute_template_action(
        backend=backend,
        input=action_input,
        ctx=executor_service.DispatchActionContext(role=role),
        resolved_context=parent_resolved,
        timeout=30,
        provenance={},
    )

    step_resolved = backend.execute.await_args.kwargs["resolved_context"]
    assert step_resolved.evaluated_args == {
        "workflow_id": "wf-123",
        "patch_ops": default_ops,
    }


@pytest.mark.anyio
async def test_invoke_once_returns_none_result_as_success(mocker):
    """Actions declared `-> None` must round-trip as a real result.

    If the success path ever treats `None` as "no result" (e.g. a sentinel
    check that regresses to `is None`), a successful `core.cases.delete_case`
    is reported as a failure and retried after its side effect landed.
    """
    role = _expression_policy_role("tracecat-executor")
    action_input = _expression_policy_input("core.cases.delete_case", {})
    resolved_context = mocker.Mock(logical_time=mocker.sentinel.logical_time)
    prepared_context = executor_service.PreparedContext(
        resolved_context=resolved_context,
        mask_values={"secret"},
    )

    mocker.patch.object(
        executor_service.registry_resolver,
        "prefetch_lock",
        new=mocker.AsyncMock(),
    )
    mocker.patch.object(
        executor_service,
        "prepare_resolved_context",
        new=mocker.AsyncMock(return_value=prepared_context),
    )
    mocker.patch.object(
        executor_service,
        "_invoke_step",
        new=mocker.AsyncMock(return_value=None),
    )

    result = await executor_service.invoke_once(
        backend=mocker.Mock(),
        input=action_input,
        ctx=executor_service.DispatchActionContext(role=role),
    )

    assert result is None


@pytest.mark.anyio
async def test_invoke_once_keeps_unknown_carrier_error_without_chain(mocker):
    """Unknown carrier lineage retains diagnostics; exception chains stay severed."""
    from tracecat.exceptions import ExecutionError

    canary = "SUPERSECRET-chain-canary"
    role = _expression_policy_role("tracecat-executor")
    action_input = _expression_policy_input(
        "core.probe", {"value": "${{ ACTIONS.fetch.result }}"}
    )
    resolved_context = mocker.Mock(logical_time=mocker.sentinel.logical_time)
    prepared_context = executor_service.PreparedContext(
        resolved_context=resolved_context,
        mask_values=set(),
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "prefetch_lock",
        new=mocker.AsyncMock(),
    )
    mocker.patch.object(
        executor_service,
        "prepare_resolved_context",
        new=mocker.AsyncMock(return_value=prepared_context),
    )
    action_error = ExecutionError(
        info=ExecutorActionErrorInfo(
            action_name="core.probe",
            type="ValueError",
            message=f"rejected {canary}",
            filename="probe.py",
            function="run",
        )
    )
    mocker.patch.object(
        executor_service,
        "_invoke_step",
        new=mocker.AsyncMock(side_effect=action_error),
    )

    with pytest.raises(ExecutionError) as exc_info:
        await executor_service.invoke_once(
            backend=mocker.Mock(),
            input=action_input,
            ctx=executor_service.DispatchActionContext(role=role),
        )

    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert "Details withheld:" not in str(exc_info.value)
    assert f"rejected {canary}" in str(exc_info.value)


@pytest.mark.anyio
async def test_invoke_once_selectively_masks_all_error_fields(mocker):
    """Diagnostics retain useful text while masking known values in all fields."""
    canary = "secret-error-info-canary"
    role = _expression_policy_role("tracecat-executor")
    action_input = _expression_policy_input(
        "core.probe", {"value": "${{ ACTIONS.fetch.result }}"}
    )
    resolved_context = mocker.Mock(logical_time=mocker.sentinel.logical_time)
    prepared_context = executor_service.PreparedContext(
        resolved_context=resolved_context,
        mask_values={canary},
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "prefetch_lock",
        new=mocker.AsyncMock(),
    )
    mocker.patch.object(
        executor_service,
        "prepare_resolved_context",
        new=mocker.AsyncMock(return_value=prepared_context),
    )
    action_error = ExecutionError(
        info=ExecutorActionErrorInfo(
            action_name=f"core.{canary}",
            type=f"Error_{canary}",
            message=f"upstream rejected the request: {canary}",
            filename=f"{canary}.py",
            function=f"run_{canary}",
            lineno=42,
            loop_vars={"value": [canary]},
        )
    )
    original_info = action_error.info.model_dump()
    mocker.patch.object(
        executor_service,
        "_invoke_step",
        new=mocker.AsyncMock(side_effect=action_error),
    )

    with pytest.raises(ExecutionError) as exc_info:
        await executor_service.invoke_once(
            backend=mocker.Mock(),
            input=action_input,
            ctx=executor_service.DispatchActionContext(role=role),
            iteration=2,
        )

    error = exc_info.value
    assert error.__cause__ is None
    assert error.__context__ is None
    assert "Details withheld:" not in str(error)
    assert "upstream rejected the request" in str(error)
    assert canary not in str(error)
    assert canary not in error.info.model_dump_json()
    assert MASK_VALUE in error.info.message
    assert error.info.lineno == 42
    assert error.info.loop_iteration == 2
    assert error.info.loop_vars == {"value": [MASK_VALUE]}
    assert action_error.info.model_dump() == original_info


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure_site",
    [
        "step",
        "returns",
        "nested-returns",
        "jsonpath-returns",
        "opaque-returns",
        "opaque-nested-returns",
    ],
)
@pytest.mark.parametrize("encoded", [False, True])
async def test_invoke_once_masks_template_expression_errors(
    mocker, failure_site, encoded
):
    """Real template failures retain diagnostics, but never known secret values."""
    canary = "secret-template-canary"
    match failure_site:
        case "jsonpath-returns":
            operand = "steps.probe.result.`split(-, 0, -1)`"
            probe_result = canary
        case "opaque-returns" | "opaque-nested-returns":
            operand = "steps.probe.result"
            probe_result = base64.b64encode(canary.encode()).decode()
        case _:
            operand = "SECRETS.api.KEY"
            probe_result = None
    if encoded:
        operand = f"FN.to_base64({operand})"
    expression = "${{ int(" + operand + ") }}"
    role = _expression_policy_role("tracecat-executor")
    action_input = _expression_policy_input("testing.error_details", {})
    template_definition = {
        "name": "error_details",
        "namespace": "testing",
        "title": "Error details",
        "description": "Exercises secret-bearing expression failures",
        "display_group": "Testing",
        "expects": {},
        "steps": [
            {
                "ref": "probe",
                "action": "core.probe",
                "args": {"value": expression} if failure_site == "step" else {},
            }
        ],
        "returns": expression,
    }
    action_impl = ActionImplementation(
        type="template",
        action_name="testing.error_details",
        template_definition=template_definition,
    )
    if failure_site in {"nested-returns", "opaque-nested-returns"}:
        # The nested failure is wrapped in ExecutionError before reaching the
        # root; the other cases reach invoke_once as ordinary exceptions.
        action_impl = action_impl.model_copy(
            update={
                "template_definition": {
                    **template_definition,
                    "steps": [{"ref": "nested", "action": "testing.inner", "args": {}}],
                }
            }
        )
    resolved_context = ResolvedContext(
        secrets={"api": {"KEY": canary}},
        action_impl=action_impl,
        evaluated_args={},
        workspace_id=str(role.workspace_id),
        workflow_id=str(action_input.run_context.wf_id),
        run_id=str(action_input.run_context.wf_run_id),
        executor_token="parent-token",
    )
    prepared_context = executor_service.PreparedContext(
        resolved_context=resolved_context,
        mask_values={canary},
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "prefetch_lock",
        new=mocker.AsyncMock(),
    )
    mocker.patch.object(
        executor_service,
        "prepare_resolved_context",
        new=mocker.AsyncMock(return_value=prepared_context),
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "collect_action_secrets_from_manifest",
        new=mocker.AsyncMock(return_value=[]),
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            side_effect=(
                [
                    ActionImplementation(
                        type="template",
                        action_name="testing.inner",
                        template_definition=template_definition,
                    ),
                    ActionImplementation(type="udf", action_name="core.probe"),
                ]
                if failure_site in {"nested-returns", "opaque-nested-returns"}
                else [ActionImplementation(type="udf", action_name="core.probe")]
            )
        ),
    )
    mocker.patch.object(
        executor_service, "_mint_action_executor_token", return_value="step-token"
    )
    backend = mocker.Mock()
    backend.execute = mocker.AsyncMock(
        return_value=ExecutorResultSuccess(result=probe_result)
    )
    error_log = mocker.patch.object(executor_service.logger, "error")

    with pytest.raises(ExecutionError) as exc_info:
        await executor_service.invoke_once(
            backend=backend,
            input=action_input,
            ctx=executor_service.DispatchActionContext(role=role),
            iteration=2,
        )

    error = exc_info.value
    assert canary not in error.info.model_dump_json()
    assert (
        base64.b64encode(canary.encode()).decode() not in error.info.model_dump_json()
    )
    assert canary not in str(error)
    if failure_site == "jsonpath-returns":
        fragment = canary.split("-")[0]
        assert fragment not in error.info.message
        assert base64.b64encode(fragment.encode()).decode() not in error.info.message
    assert "ValueError in int(***)" in error.info.message
    assert MASK_VALUE in error.info.message
    assert "Details withheld" not in error.info.message
    assert error.info.type == "TracecatExpressionError"
    assert error.info.loop_iteration == 2
    assert error.__cause__ is None
    assert error.__context__ is None
    assert canary not in str(error_log.call_args_list)
    assert base64.b64encode(canary.encode()).decode() not in str(
        error_log.call_args_list
    )
    error_log.assert_called()
    if failure_site not in {"nested-returns", "opaque-nested-returns"}:
        assert error_log.call_args.kwargs["error"] == error.info.message
    assert backend.execute.await_count == (0 if failure_site == "step" else 1)


@pytest.mark.anyio
async def test_template_expects_validation_leaves_no_plaintext_in_chain(mocker):
    """The sanitized message is only clean if nothing plaintext is chained."""
    from tracecat.exceptions import RegistryValidationError

    canary = "SUPERSECRET-expects-canary"
    action_input = _expression_policy_input("testing.typed", {"count": canary})
    role = _expression_policy_role("tracecat-executor")
    resolved = ResolvedContext(
        secrets={},
        variables={},
        action_impl=ActionImplementation(
            type="template",
            action_name="testing.typed",
            template_definition={
                "name": "typed",
                "namespace": "testing",
                "title": "Typed",
                "description": "Rejects non-int input",
                "display_group": "Testing",
                "expects": {"count": {"type": "int", "description": "n"}},
                "steps": [
                    {"ref": "noop", "action": "core.noop", "args": {}},
                ],
                "returns": "${{ inputs.count }}",
            },
        ),
        evaluated_args={"count": canary},
        workspace_id=str(role.workspace_id),
        workflow_id=str(action_input.run_context.wf_id),
        run_id=str(action_input.run_context.wf_run_id),
        executor_token="parent-token",
    )

    with pytest.raises(RegistryValidationError) as exc_info:
        await executor_service._execute_template_action(
            backend=mocker.Mock(),
            input=action_input,
            ctx=executor_service.DispatchActionContext(role=role),
            resolved_context=resolved,
            timeout=30,
            provenance=_policy_source_provenance({"count": canary}),
        )

    err = exc_info.value
    assert err.__cause__ is None
    assert err.__context__ is None
    assert canary not in str(err)


_LOOP_ROLE_ARN = "arn:aws:iam::123456789012:role/loop-role"


def _patch_loop_resolution(
    mocker,
    *,
    sts_expires_in: timedelta,
    role_arn: bool,
    oauth_expires_at: datetime | None = None,
):
    """Stub registry and secret IO; each STS call mints distinct credentials."""
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            return_value=ActionImplementation(
                type="udf", action_name="core.transform.reshape"
            )
        ),
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "collect_action_secrets_from_manifest",
        new=mocker.AsyncMock(return_value=set()),
    )
    aws_secret = {"AWS_REGION": "us-east-1"}
    if role_arn:
        aws_secret["AWS_ROLE_ARN"] = _LOOP_ROLE_ARN
    get_action_secrets = mocker.patch.object(
        executor_service.secrets_manager,
        "resolve_action_secrets",
        new=mocker.AsyncMock(
            return_value=ActionSecrets(
                values={
                    "amazon_s3": aws_secret,
                    "TRACECAT_AWS_EXTERNAL_ID": "1" * 32,
                },
                expires_at=oauth_expires_at,
            )
        ),
    )
    mocker.patch.object(
        executor_service,
        "get_workspace_variables",
        new=mocker.AsyncMock(return_value={}),
    )
    mocker.patch.object(
        executor_service, "_mint_action_executor_token", return_value="token"
    )

    async def assume_role(**_: object) -> dict[str, object]:
        n = assume_role_mock.await_count
        return {
            "AccessKeyId": f"ASIA_LOOP_KEY_{n}",
            "SecretAccessKey": f"loop-secret-access-key-{n}",
            "SessionToken": f"loop-session-token-{n}",
            "Expiration": datetime.now(UTC) + sts_expires_in,
        }

    assume_role_mock = mocker.patch.object(
        secret_preprocessors,
        "_assume_role_via_irsa",
        new=mocker.AsyncMock(side_effect=assume_role),
    )
    return get_action_secrets, assume_role_mock


def _loop_item_input(item: int) -> RunActionInput:
    action_input = _expression_policy_input(
        "core.transform.reshape", {"value": "${{ var.x }}"}
    )
    return action_input.model_copy(
        update={"exec_context": {**action_input.exec_context, "var": {"x": item}}}
    )


async def _prepare_loop_items(
    loop: executor_service.LoopActionContext, n: int
) -> list[tuple[executor_service.PreparedContext, SecretMaskCollector]]:
    """Prepare each item under its own mask collector, as invoke_once does."""
    prepared: list[tuple[executor_service.PreparedContext, SecretMaskCollector]] = []
    for item in range(n):
        masks = SecretMaskCollector()
        token = ctx_secret_masks.set(masks)
        try:
            prepared.append((await loop.prepare(_loop_item_input(item)), masks))
        finally:
            ctx_secret_masks.reset(token)
    return prepared


@pytest.mark.parametrize(
    ("sts_expires_in", "expected_resolutions"),
    [
        pytest.param(timedelta(hours=1), 1, id="sts-valid-for-loop"),
        # Inside the expiry margin: every item re-assumes the role.
        pytest.param(timedelta(minutes=4), 3, id="sts-near-expiry"),
    ],
)
@pytest.mark.anyio
async def test_loop_context_shares_credentials_until_sts_expiry_margin(
    mocker, monkeypatch, sts_expires_in: timedelta, expected_resolutions: int
) -> None:
    """Items reuse one STS session unless it would expire within the margin.

    Every item still evaluates its own arguments and masks every secret and
    the STS credentials it runs with.
    """
    monkeypatch.setattr(config, "TRACECAT__UNSAFE_DISABLE_SM_MASKING", False)
    get_action_secrets, assume_role = _patch_loop_resolution(
        mocker, sts_expires_in=sts_expires_in, role_arn=True
    )
    loop = executor_service.LoopActionContext(
        role=_expression_policy_role("tracecat-executor")
    )

    prepared = await _prepare_loop_items(loop, 3)

    assert get_action_secrets.await_count == expected_resolutions
    assert assume_role.await_count == expected_resolutions
    session_tokens = set()
    for item, (context, masks) in enumerate(prepared):
        resolved = context.resolved_context
        assert resolved.evaluated_args == {"value": item}
        assert resolved.secret_projection is not None
        session_token = resolved.secret_projection.env["AWS_SESSION_TOKEN"]
        session_tokens.add(session_token)
        assert context.mask_values is not None
        assert {session_token, _LOOP_ROLE_ARN} <= context.mask_values
        assert {session_token, _LOOP_ROLE_ARN} <= masks.values
        assert session_token not in repr(loop)
        assert _LOOP_ROLE_ARN not in repr(loop)
    assert len(session_tokens) == expected_resolutions


@pytest.mark.anyio
async def test_loop_context_re_resolves_after_max_age(mocker, monkeypatch) -> None:
    """A loop re-fetches secrets once its shared context reaches the max age."""
    get_action_secrets, assume_role = _patch_loop_resolution(
        mocker, sts_expires_in=timedelta(hours=1), role_arn=False
    )
    monkeypatch.setattr(executor_service, "_LOOP_CONTEXT_MAX_AGE", timedelta(0))
    loop = executor_service.LoopActionContext(
        role=_expression_policy_role("tracecat-executor")
    )

    await _prepare_loop_items(loop, 3)

    assert get_action_secrets.await_count == 3
    assert assume_role.await_count == 0


class _Clock:
    """Stands in for the executor's `datetime` so a test can advance time."""

    fromisoformat = staticmethod(datetime.fromisoformat)

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self, tz: tzinfo | None = None) -> datetime:
        return self.current


@pytest.mark.anyio
async def test_loop_context_refreshes_oauth_token_before_it_expires(
    mocker, monkeypatch
) -> None:
    """Items stop reusing an OAuth token 5 minutes before it expires."""
    start = datetime(2030, 1, 1, tzinfo=UTC)
    clock = _Clock(start)
    monkeypatch.setattr(executor_service, "datetime", clock)
    monkeypatch.setattr(executor_service, "_LOOP_CONTEXT_MAX_AGE", timedelta(hours=1))
    get_action_secrets, _ = _patch_loop_resolution(
        mocker,
        sts_expires_in=timedelta(hours=1),
        role_arn=False,
        oauth_expires_at=start + timedelta(minutes=6),
    )
    loop = executor_service.LoopActionContext(
        role=_expression_policy_role("tracecat-executor")
    )

    await loop.prepare(_loop_item_input(0))
    clock.current = start + timedelta(seconds=59)
    await loop.prepare(_loop_item_input(1))
    assert get_action_secrets.await_count == 1

    clock.current = start + timedelta(minutes=1)
    await loop.prepare(_loop_item_input(2))
    assert get_action_secrets.await_count == 2


@pytest.mark.anyio
async def test_loop_context_fetches_short_lived_oauth_token_per_item(
    mocker,
) -> None:
    """A token already inside the expiry margin is never shared across items."""
    get_action_secrets, _ = _patch_loop_resolution(
        mocker,
        sts_expires_in=timedelta(hours=1),
        role_arn=False,
        oauth_expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )
    loop = executor_service.LoopActionContext(
        role=_expression_policy_role("tracecat-executor")
    )

    await _prepare_loop_items(loop, 3)

    assert get_action_secrets.await_count == 3


@pytest.mark.anyio
async def test_loop_context_retries_partial_oauth_resolution(mocker) -> None:
    """The next item retries a resolution that skipped a failed OAuth lookup."""
    get_action_secrets, _ = _patch_loop_resolution(
        mocker, sts_expires_in=timedelta(hours=1), role_arn=False
    )
    values = get_action_secrets.return_value.values
    get_action_secrets.side_effect = [
        ActionSecrets(values=values, partial=True),
        ActionSecrets(values=values),
    ]
    loop = executor_service.LoopActionContext(
        role=_expression_policy_role("tracecat-executor")
    )

    await _prepare_loop_items(loop, 3)

    assert get_action_secrets.await_count == 2


@pytest.mark.anyio
async def test_loop_context_mints_tunnel_token_per_item(mocker) -> None:
    """Items share one tunnel lookup but each gets its own fresh proxy token."""
    _patch_loop_resolution(mocker, sts_expires_in=timedelta(hours=1), role_arn=False)
    target = TunnelTarget(
        tunnel_id=uuid.uuid4(),
        tunnel_name="loop-tunnel",
        workspace_id=UUID(int=2),
        gateway_ip="10.0.0.1",
        gateway_port=8080,
        gateway_key=b"loop-gateway-key",
        legacy_claims=True,
    )
    resolve_target = mocker.patch.object(
        executor_service,
        "resolve_tunnel_target",
        new=mocker.AsyncMock(return_value=target),
    )
    minted = mocker.patch.object(
        tunnel_routing,
        "mint_tunnel_token",
        side_effect=lambda **_: f"token-{minted.call_count}",
    )
    loop = executor_service.LoopActionContext(
        role=_expression_policy_role("tracecat-executor")
    )

    proxy_urls = []
    for item in range(3):
        item_input = _loop_item_input(item)
        item_input = item_input.model_copy(
            update={"task": item_input.task.model_copy(update={"tunnel": "t"})}
        )
        prepared = await loop.prepare(item_input)
        proxy_urls.append(prepared.resolved_context.tunnel_proxy_url)

    assert resolve_target.await_count == 1
    assert minted.call_count == 3
    assert len(set(proxy_urls)) == 3
    assert "loop-gateway-key" not in repr(loop)


@pytest.mark.anyio
async def test_loop_context_resolves_unshareable_contexts_in_parallel(
    mocker,
) -> None:
    """After a partial resolution, items resolve concurrently, not one by one.

    Items already queued on the lock when the first resolution comes back
    partial also leave it and resolve in parallel.
    """
    get_action_secrets, _ = _patch_loop_resolution(
        mocker, sts_expires_in=timedelta(hours=1), role_arn=False
    )
    values = get_action_secrets.return_value.values
    active = 0
    max_active = 0

    async def resolve(**_: object) -> ActionSecrets:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.01)
        finally:
            active -= 1
        return ActionSecrets(values=values, partial=True)

    get_action_secrets.side_effect = resolve
    loop = executor_service.LoopActionContext(
        role=_expression_policy_role("tracecat-executor")
    )

    await asyncio.gather(*(loop.prepare(_loop_item_input(i)) for i in range(4)))

    assert get_action_secrets.await_count == 4
    # The first item resolves alone under the lock; the queued three in parallel.
    assert max_active == 3


@pytest.mark.parametrize(
    ("action_timeout", "expected_resolutions"),
    [
        pytest.param(300, 1, id="item-fits-in-session"),
        # A 1-hour item could outlive a reused 1-hour session.
        pytest.param(3600, 3, id="item-could-outlive-session"),
    ],
)
@pytest.mark.anyio
async def test_loop_context_reuses_sts_session_only_if_items_fit(
    mocker, action_timeout: int, expected_resolutions: int
) -> None:
    """A reused STS session must outlast an item run to its timeout."""
    _, assume_role = _patch_loop_resolution(
        mocker, sts_expires_in=timedelta(hours=1), role_arn=True
    )
    loop = executor_service.LoopActionContext(
        role=_expression_policy_role("tracecat-executor")
    )

    for item in range(3):
        item_input = _loop_item_input(item)
        task = item_input.task.model_copy(
            update={"retry_policy": ActionRetryPolicy(timeout=action_timeout)}
        )
        await loop.prepare(item_input.model_copy(update={"task": task}))

    assert assume_role.await_count == expected_resolutions


@pytest.mark.anyio
async def test_prepare_resolved_context_loads_all_variables_for_templates(mocker):
    """Template steps read VARS the caller's args never show."""
    action_name = "tools.test.lookup"
    _, get_workspace_variables, _ = _patch_expression_policy_resolution(
        mocker,
        action_name=action_name,
        action_secrets=set(),
        fetched_secrets={},
        workspace_variables={"api": {"base_url": "https://api.example.com"}},
    )
    mocker.patch.object(
        executor_service.registry_resolver,
        "resolve_action",
        new=mocker.AsyncMock(
            return_value=ActionImplementation(
                type="template",
                action_name=action_name,
                template_definition={},
            )
        ),
    )

    prepared = await prepare_resolved_context(
        input=_expression_policy_input(action_name, {"limit": 10}),
        role=_expression_policy_role("tracecat-executor"),
    )

    assert get_workspace_variables.await_args.kwargs["variable_exprs"] is None
    assert prepared.resolved_context.variables == {
        "api": {"base_url": "https://api.example.com"}
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_get_workspace_variables_sends_no_statements_without_names(
    svc_role: Role,
):
    """UDFs that reference no VARS no longer load every workspace variable."""
    statements: list[str] = []

    def record(*args: object) -> None:
        statements.append(str(args[2]))

    event.listen(Engine, "before_cursor_execute", record)
    try:
        assert (
            await executor_service.get_workspace_variables(set(), role=svc_role) == {}
        )
        skipped = len(statements)
        # Same session and SELECT the old empty-name path ran, minus the filter.
        await executor_service.get_workspace_variables(None, role=svc_role)
        fetched = len(statements) - skipped
    finally:
        event.remove(Engine, "before_cursor_execute", record)

    assert skipped == 0
    # RLS set_config once, then the variable SELECT.
    assert fetched == 2


@pytest.mark.anyio
async def test_for_each_short_circuits_on_shared_prepare_failure(mocker) -> None:
    """A shared prepare failure in a 20-item for_each calls resolve and Sentry once."""
    from tracecat.contexts import ctx_role
    from tracecat.exceptions import LoopExecutionError
    from tracecat.runtime.errors import (
        RetryDisposition,
        RuntimeErrorKind,
        RuntimeErrorOwner,
    )

    role = _expression_policy_role("tracecat-executor")
    role = role.model_copy(update={"scopes": frozenset({"action:*:execute"})})
    wf_id = WorkflowUUID.new_uuid4()
    exec_context = cast(
        Any,
        {**create_default_execution_context(), "TRIGGER": {"items": list(range(20))}},
    )
    run_input = RunActionInput(
        task=ActionStatement(
            ref="loop_step",
            action="core.transform.reshape",
            args={"x": "${{ var.item }}"},
            for_each="${{ for var.item in TRIGGER.items }}",
        ),
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=generate_exec_id(wf_id),
            wf_run_id=uuid.uuid4(),
            environment="default",
            logical_time=datetime.now(UTC),
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "v1"},
            actions={"core.transform.reshape": "tracecat_registry"},
        ),
    ).model_copy(update={"exec_context": exec_context})

    mocker.patch.object(
        executor_service.registry_resolver,
        "prefetch_lock",
        new=mocker.AsyncMock(return_value=None),
    )
    resolve_mock = mocker.patch.object(
        executor_service,
        "resolve_shared_action_context",
        new=mocker.AsyncMock(side_effect=ConnectionError("db down")),
    )
    capture_mock = mocker.patch.object(
        executor_service,
        "capture_activity_failure",
        return_value=None,
    )

    token = ctx_role.set(role)
    try:
        with pytest.raises(LoopExecutionError) as exc_info:
            await executor_service.dispatch_action(
                backend=mocker.MagicMock(),
                input=run_input,
                max_concurrency=4,
            )
    finally:
        ctx_role.reset(token)

    assert resolve_mock.await_count == 1
    assert capture_mock.call_count == 1
    assert len(exc_info.value.loop_errors) == 1
    classification = exc_info.value.loop_errors[0].classification
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_invoke_once_mask_node_limit_fails_fast_non_retryable(
    mocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-OOM guardrail: masking node overflow classifies as non-retryable user limit."""
    from tracecat.exceptions import ExecutionError
    from tracecat.runtime.errors import (
        RetryDisposition,
        RuntimeErrorKind,
        RuntimeErrorOwner,
    )

    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_MAX_MASK_WALK_NODES", 5)
    with pytest.raises(ExecutionError) as exc_info:
        await _invoke_once_with_result(mocker, {"items": [_RESULT_SECRET] * 20})

    classification = exc_info.value.classification
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert exc_info.value.__context__ is None
    assert exc_info.value.__cause__ is None


@pytest.mark.anyio
async def test_for_each_result_byte_limit_aborts_and_fails_fast_non_retryable(
    mocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-OOM guardrail: oversized for_each accumulation stops early and fails fast."""
    from tracecat.contexts import ctx_role
    from tracecat.dsl.schemas import ActionStatement, RunActionInput, RunContext
    from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
    from tracecat.registry.lock.types import RegistryLock
    from tracecat.runtime.errors import (
        RetryDisposition,
        RuntimeErrorKind,
        RuntimeErrorOwner,
        TracecatRuntimeError,
    )

    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_MAX_FOR_EACH_RESULT_BYTES", 500)
    role = _expression_policy_role("tracecat-executor").model_copy(
        update={"scopes": frozenset({"action:*:execute"})}
    )
    wf_id = WorkflowUUID.new_uuid4()
    exec_context = cast(
        Any,
        {**create_default_execution_context(), "TRIGGER": {"items": list(range(50))}},
    )
    run_input = RunActionInput(
        task=ActionStatement(
            ref="loop_step",
            action="core.transform.reshape",
            args={"x": "${{ var.item }}"},
            for_each="${{ for var.item in TRIGGER.items }}",
        ),
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=generate_exec_id(wf_id),
            wf_run_id=uuid.uuid4(),
            environment="default",
            logical_time=datetime.now(UTC),
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "v1"},
            actions={"core.transform.reshape": "tracecat_registry"},
        ),
    ).model_copy(update={"exec_context": exec_context})

    invoke_mock = mocker.patch.object(
        executor_service,
        "invoke_once",
        new=mocker.AsyncMock(return_value={"blob": "x" * 200}),
    )

    token = ctx_role.set(role)
    try:
        with pytest.raises(TracecatRuntimeError) as exc_info:
            await executor_service.dispatch_action(
                backend=mocker.MagicMock(),
                input=run_input,
                max_concurrency=2,
            )
    finally:
        ctx_role.reset(token)

    assert invoke_mock.await_count < 50
    classification = exc_info.value.classification
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
