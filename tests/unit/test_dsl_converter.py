"""Tests for tracecat.dsl._converter payload sanitization."""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import orjson
import pytest
import temporalio.api.common.v1
from pydantic import BaseModel
from temporalio.api.common.v1 import Payload

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.types import AgentConfig as TracecatAgentConfig
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.dsl._converter import PydanticORJSONPayloadConverter
from tracecat.dsl.common import AgentActionMemo, ChildWorkflowMemo
from tracecat.dsl.enums import WaitStrategy
from tracecat.dsl.schemas import ExecutionContext, TaskResult
from tracecat.storage.object import InlineObject


class _LeakyValue:
    def __repr__(self) -> str:
        return "Bearer secret-token"

    def __str__(self) -> str:
        return "Bearer secret-token"


def test_to_payload_sanitizes_serializer_failures(monkeypatch) -> None:
    """Encoding failures should not expose the serialized value."""

    def fail_serializer(_obj: object) -> object:
        raise ValueError("Bearer secret-token")

    monkeypatch.setattr("tracecat.dsl._converter._serializer", fail_serializer)

    converter = PydanticORJSONPayloadConverter()

    try:
        converter.to_payload(_LeakyValue())
    except RuntimeError as exc:
        message = str(exc)
    else:
        raise AssertionError("Expected to_payload to raise RuntimeError")

    assert message == "Failed to encode payload value of type _LeakyValue"
    assert "secret-token" not in message


class _InterruptError(BaseException):
    pass


def test_to_payload_propagates_base_exception_interrupts(monkeypatch) -> None:
    """Thread interrupts raised while encoding must not become RuntimeErrors."""

    def interrupt_serializer(_obj: object) -> object:
        raise _InterruptError()

    monkeypatch.setattr("tracecat.dsl._converter._serializer", interrupt_serializer)

    converter = PydanticORJSONPayloadConverter()

    with pytest.raises(_InterruptError):
        converter.to_payload(_LeakyValue())


def test_from_payload_sanitizes_type_conversion_failures() -> None:
    """Decode/type conversion failures should not expose payload data."""
    converter = PydanticORJSONPayloadConverter()
    payload = Payload(
        metadata={"encoding": b"json/plain"},
        data=b'{"token":"Bearer secret-token"}',
    )

    try:
        converter.from_payload(payload, int)
    except RuntimeError as exc:
        message = str(exc)
    else:
        raise AssertionError("Expected from_payload to raise RuntimeError")

    assert message == "Failed to decode payload for type int"
    assert "secret-token" not in message


@pytest.mark.anyio
async def test_agent_action_memo_logging_omits_raw_payload(
    monkeypatch,
) -> None:
    """Memo parse warnings should not log the full protobuf payload."""
    warnings: list[dict[str, object]] = []

    def capture_warning(message: str, **kwargs: object) -> None:
        warnings.append({"message": message, **kwargs})

    def fail_from_payload(_payload: Payload) -> object:
        raise RuntimeError("decode failure")

    monkeypatch.setattr("tracecat.dsl.common.logger.warning", capture_warning)
    monkeypatch.setattr(
        "tracecat.dsl.common._memo_payload_converter.from_payload", fail_from_payload
    )

    memo = temporalio.api.common.v1.Memo(
        fields={
            "action_ref": Payload(
                metadata={"encoding": b"json/plain"},
                data=b'{"token":"Bearer secret-token"}',
            )
        }
    )

    await AgentActionMemo.from_temporal(memo)

    assert len(warnings) == 1
    warning = warnings[0]
    assert warning["message"] == "Error parsing agent action memo field"
    assert warning["key"] == "action_ref"
    assert warning["encoding"] == "json/plain"
    assert warning["payload_size_bytes"] == len(b'{"token":"Bearer secret-token"}')
    assert "value" not in warning


@pytest.mark.anyio
async def test_agent_action_memo_decodes_mask_output() -> None:
    """Agent child workflow memos preserve output redaction metadata."""
    memo = temporalio.api.common.v1.Memo(
        fields={
            "action_ref": Payload(
                metadata={"encoding": b"json/plain"},
                data=b'"masked_agent"',
            ),
            "mask_output": Payload(
                metadata={"encoding": b"json/plain"},
                data=b"true",
            ),
        }
    )

    agent_memo = await AgentActionMemo.from_temporal(memo)

    assert agent_memo.action_ref == "masked_agent"
    assert agent_memo.mask_output is True


@pytest.mark.anyio
async def test_child_workflow_memo_decode_failure_keeps_best_effort_defaults(
    monkeypatch,
) -> None:
    """One unreadable child memo field should not fail the whole memo parse."""
    warnings: list[dict[str, object]] = []

    def capture_warning(message: str, **kwargs: object) -> None:
        warnings.append({"message": message, **kwargs})

    async def decode_one(payloads: list[Payload]) -> list[Payload]:
        payload = payloads[0]
        if payload.data == b"unreadable":
            raise RuntimeError("decode failure")
        return payloads

    monkeypatch.setattr("tracecat.dsl.common.logger.warning", capture_warning)
    monkeypatch.setattr("tracecat.dsl.common.decode_payloads", decode_one)

    memo = temporalio.api.common.v1.Memo(
        fields={
            "action_ref": Payload(
                metadata={"encoding": b"binary/tracecat-aes256gcm"},
                data=b"unreadable",
            ),
            "loop_index": Payload(metadata={"encoding": b"json/plain"}, data=b"3"),
            "wait_strategy": Payload(
                metadata={"encoding": b"json/plain"},
                data=b'"detach"',
            ),
            "stream_id": Payload(
                metadata={"encoding": b"json/plain"},
                data=b'"child-stream"',
            ),
            "mask_output": Payload(
                metadata={"encoding": b"json/plain"},
                data=b"true",
            ),
        }
    )

    child_memo = await ChildWorkflowMemo.from_temporal(memo)

    assert child_memo.action_ref == "Unknown Child Workflow"
    assert child_memo.loop_index == 3
    assert child_memo.wait_strategy == WaitStrategy.DETACH
    assert child_memo.stream_id == "child-stream"
    assert child_memo.mask_output is True
    assert any(
        warning["message"] == "Error decoding child workflow memo field"
        and warning["key"] == "action_ref"
        for warning in warnings
    )


def _build_tracecat_agent_config_payload() -> Payload:
    converter = PydanticORJSONPayloadConverter()
    payload = converter.to_payload(
        TracecatAgentConfig(
            model_name="gpt-5.2",
            model_provider="openai",
            instructions="You are a security analyst.",
            actions=["tools.datadog.change_signal_state"],
            namespaces=["tools.datadog"],
            tool_approvals={"tools.datadog.change_signal_state": True},
            mcp_servers=[
                {
                    "name": "internal-tools",
                    "url": "http://host.docker.internal:8080",
                    "transport": "http",
                    "headers": {"Authorization": "Bearer secret123"},
                }
            ],
            model_settings={"parallel_tool_calls": False},
            retries=3,
            reasoning_effort=ReasoningLevel.OFF,
            enable_internet_access=True,
        )
    )
    if payload is None:
        raise AssertionError("Expected JSON payload for AgentConfig")
    return payload


def test_converter_decodes_legacy_tracecat_agent_config_as_agent_config_payload() -> (
    None
):
    """Legacy AgentConfig payloads should decode for workflow replay compatibility."""
    converter = PydanticORJSONPayloadConverter()
    payload = _build_tracecat_agent_config_payload()

    decoded = converter.from_payload(payload, AgentConfigPayload)

    assert decoded.model_name == "gpt-5.2"
    assert decoded.model_provider == "openai"
    assert decoded.instructions == "You are a security analyst."
    assert decoded.actions == ["tools.datadog.change_signal_state"]
    assert decoded.namespaces == ["tools.datadog"]
    assert decoded.tool_approvals == {"tools.datadog.change_signal_state": True}
    assert decoded.model_settings == {"parallel_tool_calls": False}
    assert decoded.retries == 3
    assert decoded.reasoning_effort == ReasoningLevel.OFF
    assert decoded.enable_internet_access is True
    assert decoded.mcp_servers is not None
    assert len(decoded.mcp_servers) == 1
    server = decoded.mcp_servers[0]
    assert server.type == "http"
    assert server.name == "internal-tools"
    assert server.url == "http://host.docker.internal:8080"
    assert server.transport == "http"
    assert server.headers == {"Authorization": "Bearer secret123"}


type _NestedPayloadAlias = dict[str, list[int]]


class _SamplePydanticModel(BaseModel):
    item_id: uuid.UUID
    created_at: datetime
    nested: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _SampleWorkflowDataclass:
    item_id: uuid.UUID
    created_at: datetime
    buckets: _NestedPayloadAlias


def test_from_payload_uses_orjson_and_roundtrips_typed_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """from_payload decodes with orjson.loads and preserves typed conversion."""
    converter = PydanticORJSONPayloadConverter()
    calls = 0
    real_loads = orjson.loads

    def spy_loads(data: bytes | bytearray | memoryview | str) -> Any:
        nonlocal calls
        calls += 1
        return real_loads(data)

    monkeypatch.setattr("tracecat.dsl._converter.orjson.loads", spy_loads)

    now = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)
    sample_uuid = uuid.uuid4()

    model = _SamplePydanticModel(
        item_id=sample_uuid,
        created_at=now,
        nested={"tags": ["a", "b"], "count": 3},
    )
    model_payload = converter.to_payload(model)
    assert model_payload is not None
    decoded_model = converter.from_payload(model_payload, _SamplePydanticModel)
    assert decoded_model == model

    dc = _SampleWorkflowDataclass(
        item_id=sample_uuid,
        created_at=now,
        buckets={"alpha": [1, 2, 3]},
    )
    dc_payload = converter.to_payload(dc)
    assert dc_payload is not None
    decoded_dc = converter.from_payload(dc_payload, _SampleWorkflowDataclass)
    assert decoded_dc == dc

    ctx: ExecutionContext = {
        "ACTIONS": {
            "step_1": TaskResult(
                result=InlineObject(data={"ok": True, "nested": [1, "café"]}),
                result_typename="dict",
            )
        },
        "TRIGGER": InlineObject(data={"event": "alert"}),
    }
    ctx_payload = converter.to_payload(ctx)
    assert ctx_payload is not None
    decoded_ctx = converter.from_payload(ctx_payload, ExecutionContext)
    assert decoded_ctx["ACTIONS"]["step_1"].result == InlineObject(
        data={"ok": True, "nested": [1, "café"]}
    )
    assert decoded_ctx["TRIGGER"] == InlineObject(data={"event": "alert"})
    assert calls == 3


def test_from_payload_falls_back_to_stdlib_json_for_legacy_non_strict_payloads() -> (
    None
):
    """Non-strict JSON tokens (NaN, Infinity, UTF-8 BOM) still decode via fallback."""
    converter = PydanticORJSONPayloadConverter()

    nan_payload = Payload(metadata={"encoding": b"json/plain"}, data=b'{"v": NaN}')
    decoded_nan = converter.from_payload(nan_payload)
    assert math.isnan(decoded_nan["v"])

    inf_payload = Payload(metadata={"encoding": b"json/plain"}, data=b'{"v": Infinity}')
    assert math.isinf(converter.from_payload(inf_payload)["v"])

    bom_payload = Payload(
        metadata={"encoding": b"json/plain"}, data=b'\xef\xbb\xbf{"ok": true}'
    )
    assert converter.from_payload(bom_payload) == {"ok": True}


def test_from_payload_sanitizes_malformed_json_errors() -> None:
    """Malformed JSON payloads should fail without exposing raw bytes."""
    converter = PydanticORJSONPayloadConverter()
    payload = Payload(
        metadata={"encoding": b"json/plain"},
        data=b'{"token": "Bearer secret-token"',
    )

    with pytest.raises(RuntimeError) as exc_info:
        converter.from_payload(payload)

    assert str(exc_info.value) == "Failed to decode payload for untyped payload"
    assert "secret-token" not in str(exc_info.value)
