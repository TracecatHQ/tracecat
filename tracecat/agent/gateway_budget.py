"""Managed gateway calls' budget holds, settled by callbacks or the request's end."""

from __future__ import annotations

import asyncio
import uuid
from functools import partial
from typing import Any

import orjson
from litellm.constants import LOGGING_WORKER_MAX_TIME_PER_COROUTINE
from litellm.litellm_core_utils.litellm_logging import Logging
from litellm.proxy._types import ProxyException
from litellm.types.utils import CallTypesLiteral

from tracecat.agent.common.exceptions import AgentBudgetError
from tracecat.agent.usage.budget import (
    RESERVATION_TTL_SECONDS,
    BudgetHold,
    hold_llm_call,
)
from tracecat.agent.usage.types import BudgetCall, LLMUsage

# Prompt content a request sends; the rest of the body adds little.
_PROMPT_KEYS = ("system", "messages", "input", "instructions", "prompt", "tools")
# The endpoint whose output limit each LiteLLM call type carries.
_CALL_TYPE_ENDPOINTS: dict[str, str] = {
    **dict.fromkeys(("completion", "acompletion"), "/v1/chat/completions"),
    **dict.fromkeys(("text_completion", "atext_completion"), "/v1/completions"),
    **dict.fromkeys(("responses", "aresponses"), "/v1/responses"),
    **dict.fromkeys(("anthropic_messages", "aanthropic_messages"), "/v1/messages"),
}
# Managed calls' holds by call_id, until a callback or the request's end settles them.
_gateway_holds: dict[uuid.UUID, BudgetHold] = {}
_settling: set[asyncio.Task[None]] = set()


async def hold_gateway_call(
    call: BudgetCall,
    data: dict[str, Any],
    call_type: CallTypesLiteral,
    *,
    catalog_id: uuid.UUID | None,
    model_provider: str,
    model_name: str,
) -> None:
    """Reserve a managed call; its hold is extended while this request runs."""
    prompt = {key: data[key] for key in _PROMPT_KEYS if key in data}
    try:
        hold = await hold_llm_call(
            call,
            catalog_id=catalog_id,
            model_provider=model_provider,
            model_name=model_name,
            input_bytes=len(orjson.dumps(prompt, default=str)),
            request=data,
            endpoint=_CALL_TYPE_ENDPOINTS.get(call_type, ""),
        )
    except AgentBudgetError as exc:
        raise ProxyException(
            message=str(exc),
            type=exc.error_type,
            param=None,
            code=exc.status_code,
            headers=dict(exc.headers),
        ) from exc
    if hold is not None:
        _gateway_holds[call.call_id] = hold
        # The request's task streams the response, so it ends with the call.
        hold.task.add_done_callback(
            partial(
                _settle_after_request, call.call_id, data.get("litellm_logging_obj")
            )
        )


async def settle_gateway_hold(call_id: uuid.UUID, usage: LLMUsage | None) -> None:
    """Release a managed call's hold unless ``usage`` will settle it; once per call."""
    if (hold := _gateway_holds.pop(call_id, None)) is not None:
        hold.keep_for_usage(usage)
        await hold.end()


def _settle_after_request(
    call_id: uuid.UUID, logging_obj: object, _request_task: asyncio.Task[Any]
) -> None:
    """Schedule the release of a hold no success log has settled yet."""
    if call_id not in _gateway_holds:
        return
    details = logging_obj.model_call_details if isinstance(logging_obj, Logging) else {}
    metadata = details.get("metadata")
    loop = asyncio.get_running_loop()
    if (
        isinstance(metadata, dict)
        and metadata.get("client_disconnected") is True
        and not details.get("has_dispatched_final_stream_success")
    ):
        # A disconnect's partial usage may still be queued on LiteLLM's logging
        # worker, which gives each log this long once it runs.
        loop.call_later(LOGGING_WORKER_MAX_TIME_PER_COROUTINE, _release_hold, call_id)
    else:
        # A completed call's success log runs later; by then an unsettled hold has lapsed.
        loop.call_later(RESERVATION_TTL_SECONDS, _gateway_holds.pop, call_id, None)


def _release_hold(call_id: uuid.UUID) -> None:
    task = asyncio.create_task(settle_gateway_hold(call_id, None))
    _settling.add(task)
    task.add_done_callback(_settling.discard)
