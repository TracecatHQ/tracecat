import posixpath
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import batched
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from temporalio.client import WorkflowFailureError

from tracecat import config
from tracecat.api.common import TEMPORAL_UNAVAILABLE_RETRY_AFTER_SECONDS
from tracecat.concurrency import cooperative
from tracecat.contexts import ctx_role
from tracecat.dsl.common import DSLInput
from tracecat.dsl.schemas import TriggerInputs
from tracecat.identifiers.workflow import (
    AnyWorkflowIDPath,
    WorkflowExecutionID,
    WorkflowID,
    generate_exec_id,
)
from tracecat.logger import logger
from tracecat.observability.otel import (
    current_trace_id,
    set_current_span_attributes,
)
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import RuntimeErrorOwner, select_error_classification
from tracecat.storage import blob
from tracecat.storage.collection import get_collection_page
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    InlineObject,
    StoredObject,
    StoredObjectValidator,
)
from tracecat.storage.utils import (
    cached_blob_download,
    compute_sha256,
    deserialize_object,
    serialize_object,
)
from tracecat.temporal.errors import extract_error_classifications
from tracecat.triggers.handlers.webhook import WebhookEvent
from tracecat.triggers.handlers.webhook import include_raw_body as _include_raw_body
from tracecat.webhooks.dependencies import (
    DraftWorkflowDep,
    PayloadDep,
    ValidWorkflowDefinitionDep,
    parse_content_type,
    validate_incoming_webhook,
)
from tracecat.webhooks.schemas import (
    NDJSON_CONTENT_TYPES,
    WebhookTargetsResponse,
    WebhookWaitErrorResponse,
    WebhookWaitFailureDetail,
)
from tracecat.webhooks.targets import (
    WebhookEventsTooLargeError,
    start_webhook_targets,
)
from tracecat.workflow.executions.enums import TriggerType
from tracecat.workflow.executions.schemas import (
    WorkflowExecutionCreateResponse,
)
from tracecat.workflow.executions.service import (
    WorkflowExecutionsService,
    WorkflowStartTimeoutError,
)

router = APIRouter(
    prefix="/webhooks/{workflow_id}/{secret}",
    tags=["public"],
    dependencies=[Depends(validate_incoming_webhook)],
)


class OktaVerificationResponse(TypedDict):
    verification: str


class WebhookStoredObjectInlineResponse(TypedDict):
    kind: Literal["value"]
    value: Any


class WebhookStoredObjectDownloadResponse(TypedDict):
    kind: Literal["download_file", "download_export"]
    download_url: str
    expires_in_seconds: int
    content_type: str
    size_bytes: int


type WaitResultOutput = (
    WebhookStoredObjectInlineResponse | WebhookStoredObjectDownloadResponse
)


type WaitResultUnwrappedOutput = (
    dict[str, Any] | list[Any] | str | int | float | bool | None
)


class WaitResultUnwrapOverflowResponse(TypedDict):
    detail: WebhookStoredObjectDownloadResponse


type WebhookResponse = (
    WorkflowExecutionCreateResponse
    | WebhookTargetsResponse
    | OktaVerificationResponse
    | Response
)


def _annotate_webhook_trace(
    *,
    wf_id: WorkflowID,
    wf_exec_id: WorkflowExecutionID,
    response: WorkflowExecutionCreateResponse | None = None,
) -> None:
    """Best-effort correlation that never blocks dispatch on tracing errors."""
    try:
        role = ctx_role.get()
        set_current_span_attributes(
            {
                "tracecat.organization.id": (
                    role.organization_id if role is not None else None
                ),
                "tracecat.workspace.id": role.workspace_id
                if role is not None
                else None,
                "tracecat.workflow.id": wf_id,
                "tracecat.workflow.execution.id": wf_exec_id,
                "tracecat.trigger.type": TriggerType.WEBHOOK,
            }
        )
        if response is not None and (trace_id := current_trace_id()):
            response["trace_id"] = trace_id
    except Exception:
        # Tracing is optional; omit exception details that may contain request data.
        logger.warning("Could not annotate webhook trace")


async def _to_external_download_response(
    external: ExternalObject,
) -> WebhookStoredObjectDownloadResponse:
    ref = external.ref
    expiry = config.TRACECAT__BLOB_STORAGE_PRESIGNED_URL_EXPIRY
    download_url = await blob.generate_presigned_download_url(
        key=ref.key,
        bucket=ref.bucket,
        expiry=expiry,
        force_download=True,
        override_content_type="application/octet-stream",
    )
    return WebhookStoredObjectDownloadResponse(
        kind="download_file",
        download_url=download_url,
        expires_in_seconds=expiry,
        content_type=ref.content_type,
        size_bytes=ref.size_bytes,
    )


async def _to_collection_download_response(
    collection: CollectionObject,
) -> WebhookStoredObjectDownloadResponse:
    materialized = await _materialize_collection_values_for_wait(collection)
    serialized = serialize_object(materialized)
    prefix = posixpath.dirname(collection.manifest_ref.key)
    export_key = f"{prefix}/downloads/{uuid.uuid4().hex}.json"

    await blob.upload_file(
        content=serialized,
        key=export_key,
        bucket=collection.manifest_ref.bucket,
        content_type="application/json",
    )

    expiry = config.TRACECAT__BLOB_STORAGE_PRESIGNED_URL_EXPIRY
    download_url = await blob.generate_presigned_download_url(
        key=export_key,
        bucket=collection.manifest_ref.bucket,
        expiry=expiry,
        force_download=True,
        override_content_type="application/json",
    )

    return WebhookStoredObjectDownloadResponse(
        kind="download_export",
        download_url=download_url,
        expires_in_seconds=expiry,
        content_type="application/json",
        size_bytes=len(serialized),
    )


async def _retrieve_external_value(external: ExternalObject) -> Any:
    ref = external.ref
    content = await cached_blob_download(
        sha256=ref.sha256,
        bucket=ref.bucket,
        key=ref.key,
    )

    actual_sha256 = compute_sha256(content)
    if actual_sha256 != ref.sha256:
        raise ValueError(
            f"Integrity check failed for {ref.key}: "
            f"expected {ref.sha256}, got {actual_sha256}"
        )
    return deserialize_object(content)


async def _resolve_stored_object_value(stored: StoredObject) -> Any:
    match stored:
        case InlineObject(data=data):
            return data
        case ExternalObject() as external:
            return await _retrieve_external_value(external)
        case CollectionObject() as collection:
            return await _materialize_collection_values_for_wait(collection)
        case _:
            raise TypeError(f"Expected StoredObject, got {type(stored).__name__}")


async def _materialize_collection_values_for_wait(
    collection: CollectionObject,
) -> Any:
    if collection.index is not None:
        index = collection.index
        if index < 0:
            index += collection.count
        if index < 0 or index >= collection.count:
            raise IndexError(
                f"Collection index {index} out of range [0, {collection.count})"
            )

        items = await get_collection_page(collection, offset=index, limit=1)
        if not items:
            raise IndexError(
                f"Collection index {index} out of range [0, {collection.count})"
            )
        item = items[0]
        if collection.element_kind == "value":
            return item
        stored = StoredObjectValidator.validate_python(item)
        return await _resolve_stored_object_value(stored)

    items = await get_collection_page(collection)
    if collection.element_kind == "value":
        return items

    values: list[Any] = []
    for item in items:
        stored = StoredObjectValidator.validate_python(item)
        values.append(await _resolve_stored_object_value(stored))
    return values


async def _normalize_wait_result(value: StoredObject) -> WaitResultOutput:
    """Normalize /wait response values for StoredObject variants.

    - InlineObject: returns value envelope
    - ExternalObject: returns download envelope
    - CollectionObject: materializes and returns download envelope
    """
    match value:
        case InlineObject(data=data):
            return WebhookStoredObjectInlineResponse(
                kind="value",
                value=data,
            )
        case ExternalObject() as external:
            return await _to_external_download_response(external)
        case CollectionObject() as collection:
            return await _to_collection_download_response(collection)
        case _:
            raise ValueError(f"Expected StoredObject, got {type(value).__name__}")


# NOTE: Need to set response_model to None to avoid FastAPI trying to parse the response as JSON
# We need empty status 200 responses for slash command APIs (e.g. Slack)
# POST is the primary method for webhook triggering
@router.post("", response_model=None)
async def incoming_webhook_post(
    *,
    workflow_id: AnyWorkflowIDPath,
    defn: ValidWorkflowDefinitionDep,
    payload: PayloadDep,
    echo: bool = Query(default=False, description="Echo back to the caller"),
    empty_echo: bool = Query(
        default=False,
        description="Return an empty response. Assumes `echo` to be `True`.",
    ),
    vendor: str | None = Query(
        default=None,
        description="Vendor specific webhook verification. Supported vendors: `okta`.",
    ),
    request: Request,
    content_type: Annotated[str | None, Header(alias="content-type")] = None,
) -> WebhookResponse:
    """Webhook endpoint to trigger a workflow.

    This is an external facing endpoint is used to trigger a workflow by sending a webhook request.
    The workflow is identified by the `path` parameter, which is equivalent to the workflow id.
    """
    return await _incoming_webhook(
        workflow_id=workflow_id,
        defn=defn,
        payload=payload,
        echo=echo,
        empty_echo=empty_echo,
        vendor=vendor,
        request=request,
        content_type=content_type,
        include_headers=getattr(request.state, "webhook_include_headers", False),
    )


# GET is secondary, mainly for webhook verification challenges (e.g., Okta)
@router.get("", response_model=None)
async def incoming_webhook_get(
    *,
    workflow_id: AnyWorkflowIDPath,
    defn: ValidWorkflowDefinitionDep,
    payload: PayloadDep,
    echo: bool = Query(default=False, description="Echo back to the caller"),
    empty_echo: bool = Query(
        default=False,
        description="Return an empty response. Assumes `echo` to be `True`.",
    ),
    vendor: str | None = Query(
        default=None,
        description="Vendor specific webhook verification. Supported vendors: `okta`.",
    ),
    request: Request,
    content_type: Annotated[str | None, Header(alias="content-type")] = None,
) -> WebhookResponse:
    """Webhook endpoint to trigger a workflow.

    This is an external facing endpoint is used to trigger a workflow by sending a webhook request.
    The workflow is identified by the `path` parameter, which is equivalent to the workflow id.
    """
    return await _incoming_webhook(
        workflow_id=workflow_id,
        defn=defn,
        payload=payload,
        echo=echo,
        empty_echo=empty_echo,
        vendor=vendor,
        request=request,
        content_type=content_type,
        include_headers=getattr(request.state, "webhook_include_headers", False),
    )


# Auth headers that must never be exposed to workflows via the trigger envelope.
_REDACTED_HEADERS = frozenset({"x-tracecat-api-key"})


class WebhookTriggerEnvelope(TypedDict):
    """`core.http.request`-style envelope passed to TRIGGER when a webhook opts
    into ``include_headers``."""

    status_code: int
    headers: dict[str, str]
    data: TriggerInputs | None
    raw_body: NotRequired[str]


def _webhook_trigger_id(request: Request) -> uuid.UUID | None:
    """The webhook's trigger row ID, which ``validate_incoming_webhook`` stashed."""
    # request.state is an untyped namespace. The draft route has it too but
    # doesn't forward it: draft runs are not linked to the trigger.
    return getattr(request.state, "webhook_trigger_id", None)


def _wait_mode_off(request: Request) -> bool:
    """Whether the webhook has wait mode off, as ``validate_incoming_webhook`` read it."""
    # request.state is an untyped namespace; a webhook without the setting
    # behaves as wait mode on.
    return getattr(request.state, "webhook_awaitable", True) is False


def _require_wait_mode(request: Request, route: str) -> None:
    """Answer 409 on ``/wait`` or ``/draft`` for a webhook with wait mode off.

    With wait mode off a request can start several workflows and agents, so
    there is no one run to wait for or to run as a draft.
    """
    if _wait_mode_off(request):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This webhook has wait mode off, so {route} is not available:"
                " a request can start several workflows and agents. Send the"
                " request to the webhook URL itself, or turn wait mode on."
            ),
        )


async def _wrap_with_headers(
    payload: TriggerInputs | None, request: Request, *, include_raw_body: bool = True
) -> WebhookTriggerEnvelope:
    """Wrap the parsed body in a `core.http.request`-style envelope.

    Strips sensitive auth headers so workflow authors can't read the webhook's
    own credentials.
    """
    headers = {
        k: v for k, v in request.headers.items() if k.lower() not in _REDACTED_HEADERS
    }
    envelope = WebhookTriggerEnvelope(
        status_code=200,
        headers=headers,
        data=payload,
    )
    if include_raw_body:
        body = await request.body()
        envelope["raw_body"] = body.decode("utf-8")
    return envelope


async def _wrapped_payload(
    request: Request,
    payload: TriggerInputs | None,
    *,
    include_raw_body: bool = True,
) -> TriggerInputs | None:
    """Wrap the parsed body in the request envelope when the webhook opts in.

    Used by trigger endpoints that pass the payload straight through (no NDJSON
    batching), so the whole payload can be wrapped here. The root POST/GET path
    wraps per-batch-item inside ``_incoming_webhook`` instead.
    """
    if getattr(request.state, "webhook_include_headers", False):
        return await _wrap_with_headers(
            payload, request, include_raw_body=include_raw_body
        )
    return payload


@contextmanager
def _start_timeout_as_503() -> Iterator[None]:
    """Answer a Temporal start that timed out with 503 and ``Retry-After``.

    Only the start's own timeout maps here; other timeouts keep their usual
    handling.

    Transient Temporal RPC errors get the same answer from the app-wide
    handler.
    """
    try:
        yield
    except WorkflowStartTimeoutError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "temporal_unavailable",
                "message": (
                    "The workflow service is temporarily unavailable. Please retry."
                ),
            },
            headers={"Retry-After": str(TEMPORAL_UNAVAILABLE_RETRY_AFTER_SECONDS)},
        ) from e


async def _incoming_webhook(
    *,
    workflow_id: AnyWorkflowIDPath,
    defn: ValidWorkflowDefinitionDep,
    payload: PayloadDep,
    echo: bool,
    empty_echo: bool,
    vendor: str | None,
    request: Request,
    content_type: str | None,
    include_headers: bool = False,
) -> WebhookResponse:
    logger.info("Webhook hit", path=workflow_id, role=ctx_role.get())
    logger.trace("Webhook payload", payload=payload)

    if _wait_mode_off(request) and (trigger_id := _webhook_trigger_id(request)):
        targets_response = await _start_targets(
            trigger_id=trigger_id,
            payload=payload,
            request=request,
            content_type=content_type,
            include_headers=include_headers,
        )
        return await _respond(
            targets_response,
            echo=echo,
            empty_echo=empty_echo,
            vendor=vendor,
            request=request,
        )

    dsl_input = DSLInput(**defn.content)
    include_raw_body = _include_raw_body(dsl_input.entrypoint.expects)

    service = await WorkflowExecutionsService.connect()
    # If this was a ndjson, automatically batch the requests
    # This is a workaround for the fact that Temporal doesn't support batching
    # of webhook requests
    mime_type = parse_content_type(content_type)[0] if content_type else ""
    if mime_type in NDJSON_CONTENT_TYPES and isinstance(payload, list):
        one_response = None
        # Slow release to avoid overwhelming the system
        async for p in cooperative(batched(payload, 8), delay=2):
            with _start_timeout_as_503():
                one_response = await service.create_workflow_execution_wait_for_start(
                    dsl=dsl_input,
                    wf_id=workflow_id,
                    payload=await _wrap_with_headers(
                        p, request, include_raw_body=include_raw_body
                    )
                    if include_headers
                    else p,
                    trigger_type=TriggerType.WEBHOOK,
                    registry_lock=RegistryLock.model_validate(defn.registry_lock)
                    if defn.registry_lock
                    else None,
                    trigger_id=_webhook_trigger_id(request),
                    # A 503 here makes the sender repeat the earlier batches too.
                    retry_unanswered_start=True,
                )
        # Currently just return the last response's wf_exec_id
        response = WorkflowExecutionCreateResponse(
            message="Workflow execution created",
            wf_id=workflow_id,
            wf_exec_id=one_response["wf_exec_id"]
            if one_response
            else generate_exec_id(workflow_id),  # This should never happen
        )

    else:
        with _start_timeout_as_503():
            response = await service.create_workflow_execution_wait_for_start(
                dsl=dsl_input,
                wf_id=workflow_id,
                payload=await _wrap_with_headers(
                    payload, request, include_raw_body=include_raw_body
                )
                if include_headers
                else payload,
                trigger_type=TriggerType.WEBHOOK,
                registry_lock=RegistryLock.model_validate(defn.registry_lock)
                if defn.registry_lock
                else None,
                trigger_id=_webhook_trigger_id(request),
            )

    _annotate_webhook_trace(
        wf_id=response["wf_id"],
        wf_exec_id=response["wf_exec_id"],
        response=response,
    )
    return await _respond(
        response, echo=echo, empty_echo=empty_echo, vendor=vendor, request=request
    )


async def _start_targets(
    *,
    trigger_id: uuid.UUID,
    payload: TriggerInputs | None,
    request: Request,
    content_type: str | None,
    include_headers: bool,
) -> WebhookTargetsResponse:
    """Wait mode off: record the request and start every target of the webhook.

    The events carry what today's run input is built from: the body, and with
    ``include_headers`` the headers (the webhook's own API key left out) and
    the raw body. An NDJSON body is one event per batch of 8 lines, as today
    it is one run per batch.
    """
    role = ctx_role.get()
    if role is None or role.workspace_id is None or role.organization_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized webhook request",
        )
    mime_type = parse_content_type(content_type)[0] if content_type else ""
    # NDJSON runs in batches of 8 lines, each run getting its batch as a
    # list, as on today's path.
    bodies: list[TriggerInputs | None] = (
        [list(batch) for batch in batched(payload, 8)]
        if mime_type in NDJSON_CONTENT_TYPES and isinstance(payload, list)
        else [payload]
    )
    headers: dict[str, str] | None = None
    raw_body: str | None = None
    if include_headers:
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _REDACTED_HEADERS
        }
        raw_body = (await request.body()).decode("utf-8")
    events: list[WebhookEvent] = []
    for body in bodies:
        event = WebhookEvent(body=body)
        if headers is not None and raw_body is not None:
            event["headers"] = headers
            event["raw_body"] = raw_body
        events.append(event)
    try:
        response = await start_webhook_targets(
            workspace_id=role.workspace_id,
            organization_id=role.organization_id,
            trigger_id=trigger_id,
            events=events,
        )
    except WebhookEventsTooLargeError as e:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"The request is too large for a webhook with wait mode off: {e}."
                " Send a smaller body or fewer NDJSON lines per request."
            ),
        ) from e
    try:
        set_current_span_attributes(
            {
                "tracecat.organization.id": role.organization_id,
                "tracecat.workspace.id": role.workspace_id,
                "tracecat.trigger.type": TriggerType.WEBHOOK,
                "tracecat.trigger.id": trigger_id,
            }
        )
        if trace_id := current_trace_id():
            response["trace_id"] = trace_id
    except Exception:
        logger.warning("Could not annotate webhook trace")
    return response


async def _respond[R: (WorkflowExecutionCreateResponse, WebhookTargetsResponse)](
    response: R,
    *,
    echo: bool,
    empty_echo: bool,
    vendor: str | None,
    request: Request,
) -> R | OktaVerificationResponse | Response:
    """Echo the body and answer a vendor's verification, as for every webhook."""
    if echo:
        if empty_echo:
            return Response(status_code=200)
        try:
            response["payload"] = await request.json()
        except Exception as e:
            logger.warning(
                "Failed to decode request payload body during echo", error=str(e)
            )
            response["payload"] = None

    if vendor is not None:
        if vendor == "okta":
            # https://developer.okta.com/docs/concepts/event-hooks/#one-time-verification-request
            challenge = request.headers.get("x-okta-verification-challenge")
            if challenge:
                return OktaVerificationResponse(verification=challenge)
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported vendor: {vendor}. Expected: `okta`.",
            )

    return response


@router.post(
    "/wait",
    response_model=WaitResultOutput,
    responses={
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE: {
            "model": WaitResultUnwrapOverflowResponse,
            "description": (
                "Unwrapped workflow result exceeded inline response limits. "
                "Use `detail.download_url` to fetch the externalized result."
            ),
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "model": WebhookWaitErrorResponse,
            "description": "Invalid request parameters or a user-owned workflow failure.",
        },
    },
)
async def incoming_webhook_wait(
    workflow_id: AnyWorkflowIDPath,
    defn: ValidWorkflowDefinitionDep,
    payload: PayloadDep,
    request: Request,
    unwrap: Annotated[
        bool,
        Query(
            description=(
                "Return the workflow result directly as the response body, without the "
                "`{kind, value}` envelope. Requires the result to fit inline. If the "
                "result was externalized, returns 413 with the download envelope in "
                "`detail`."
            ),
        ),
    ] = False,
) -> WaitResultOutput | Response:
    """Webhook endpoint to trigger a workflow.

    This is an external facing endpoint is used to trigger a workflow by sending a webhook request.
    The workflow is identified by the `path` parameter, which is equivalent to the workflow id.
    """
    logger.info("Webhook hit", path=workflow_id, role=ctx_role.get())
    _require_wait_mode(request, "/wait")
    # Do not log the payload here: it may be wrapped with request headers
    # (include_headers), which can contain auth/signature values.
    logger.trace("Webhook payload received")

    dsl_input = DSLInput(**defn.content)
    payload = await _wrapped_payload(
        request=request,
        payload=payload,
        include_raw_body=_include_raw_body(dsl_input.entrypoint.expects),
    )

    service = await WorkflowExecutionsService.connect()
    wf_exec_id = generate_exec_id(workflow_id)
    try:
        response = await service.create_workflow_execution(
            dsl=dsl_input,
            wf_id=workflow_id,
            wf_exec_id=wf_exec_id,
            payload=payload,
            trigger_type=TriggerType.WEBHOOK,
            registry_lock=RegistryLock.model_validate(defn.registry_lock)
            if defn.registry_lock
            else None,
            trigger_id=_webhook_trigger_id(request),
        )
    except WorkflowFailureError as error:
        classifications = extract_error_classifications(
            error, include_implicit_context=False
        )
        if not classifications:
            raise
        classification = select_error_classification(classifications)
        if classification.owner is not RuntimeErrorOwner.USER:
            raise
        logger.warning(
            "User workflow execution failed",
            kind=classification.kind,
            wf_exec_id=wf_exec_id,
        )
        # Workflow messages and diagnostics can contain payload or secret values.
        # Return only stable metadata; keep detailed errors in the workflow run.
        failure = WebhookWaitErrorResponse(
            detail=WebhookWaitFailureDetail(
                code=classification.kind,
                wf_exec_id=wf_exec_id,
            )
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=failure.model_dump(mode="json"),
        )

    _annotate_webhook_trace(wf_id=workflow_id, wf_exec_id=wf_exec_id)
    result = response["result"]
    if unwrap:
        if isinstance(result, InlineObject):
            return JSONResponse(content=jsonable_encoder(result.data))
        envelope = await _normalize_wait_result(result)
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=envelope,
        )
    return await _normalize_wait_result(result)


@router.post("/draft", response_model=None)
async def incoming_webhook_draft(
    workflow_id: AnyWorkflowIDPath,
    draft_ctx: DraftWorkflowDep,
    payload: PayloadDep,
    request: Request,
) -> WorkflowExecutionCreateResponse:
    """Draft webhook endpoint to trigger a workflow execution using the draft workflow graph.

    This endpoint runs the current (uncommitted) workflow graph rather than the committed definition.
    Child workflows using aliases will resolve to the latest draft aliases, not committed aliases.
    """
    logger.info("Draft webhook hit", path=workflow_id, role=ctx_role.get())
    _require_wait_mode(request, "/draft")
    # Do not log the payload here: it may be wrapped with request headers
    # (include_headers), which can contain auth/signature values.
    logger.trace("Draft webhook payload received")

    payload = await _wrapped_payload(
        request=request,
        payload=payload,
        include_raw_body=_include_raw_body(draft_ctx.dsl.entrypoint.expects),
    )

    service = await WorkflowExecutionsService.connect()
    with _start_timeout_as_503():
        response = await service.create_draft_workflow_execution_wait_for_start(
            dsl=draft_ctx.dsl,
            wf_id=workflow_id,
            payload=payload,
            trigger_type=TriggerType.WEBHOOK,
            registry_lock=RegistryLock.model_validate(draft_ctx.registry_lock)
            if draft_ctx.registry_lock
            else None,
        )
    _annotate_webhook_trace(
        wf_id=response["wf_id"],
        wf_exec_id=response["wf_exec_id"],
        response=response,
    )
    return response
