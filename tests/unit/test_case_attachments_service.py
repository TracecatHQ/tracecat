import asyncio
import base64
import hashlib
import os
import uuid
from datetime import UTC, datetime
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.exceptions import ClientError
from dotenv import dotenv_values
from sqlalchemy import delete, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_fixed

from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.attachment_storage import (
    attachment_storage_key,
    blob_import_lock_key,
    blob_lock_key,
)
from tracecat.cases.attachments.schemas import CaseAttachmentCreate
from tracecat.cases.attachments.service import CaseAttachmentService
from tracecat.cases.enums import CaseEventType, CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate
from tracecat.cases.service import CaseEventsService, CasesService
from tracecat.db.engine import get_async_session_context_manager
from tracecat.db.locks import pg_advisory_xact_lock_shared
from tracecat.db.models import Case, CaseAttachment, CaseEvent, File, Workspace
from tracecat.db.rls import set_rls_context_from_role
from tracecat.db.tenant_rls import enable_workspace_table_rls
from tracecat.exceptions import TracecatAuthorizationError, TracecatException
from tracecat.storage import blob
from tracecat.storage.blob import ensure_bucket_exists, file_exists
from tracecat.storage.exceptions import (
    FileExtensionError,
    FileNameError,
    MaxAttachmentsExceededError,
    StorageLimitExceededError,
)

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(scope="session", autouse=True)
def sync_minio_credentials(monkeysession: pytest.MonkeyPatch):
    """Ensure MinIO server and S3 client use same creds from .env.

    Reads credentials via python-dotenv using the same fallback chain as
    ``tests.conftest._minio_credentials`` so the test client authenticates
    with the same identity the MinIO container was started with.
    """
    try:
        env = dotenv_values()
    except Exception:
        env = {}

    access_key = (
        env.get("AWS_ACCESS_KEY_ID")
        or env.get("MINIO_ROOT_USER")
        or os.environ.get("AWS_ACCESS_KEY_ID")
        or os.environ.get("MINIO_ROOT_USER")
        or "minio"
    )
    secret_key = (
        env.get("AWS_SECRET_ACCESS_KEY")
        or env.get("MINIO_ROOT_PASSWORD")
        or os.environ.get("AWS_SECRET_ACCESS_KEY")
        or os.environ.get("MINIO_ROOT_PASSWORD")
        or "password"
    )

    monkeysession.setenv("AWS_ACCESS_KEY_ID", access_key)
    monkeysession.setenv("AWS_SECRET_ACCESS_KEY", secret_key)


@pytest.fixture
async def cases_service(session: AsyncSession, svc_role: Role) -> CasesService:
    return CasesService(session=session, role=svc_role)


@pytest.fixture
async def attachments_service(
    session: AsyncSession, svc_role: Role
) -> CaseAttachmentService:
    return CaseAttachmentService(session=session, role=svc_role)


@pytest.fixture
def attachment_params() -> CaseAttachmentCreate:
    content = b"hello tracecat"
    return CaseAttachmentCreate(
        file_name="hello.txt",
        content_type="text/plain",
        size=len(content),
        content=content,
    )


@pytest.fixture
def second_attachment_params() -> CaseAttachmentCreate:
    content = b"second file content"
    return CaseAttachmentCreate(
        file_name="second.txt",
        content_type="text/plain",
        size=len(content),
        content=content,
    )


@pytest.fixture
def image_attachment_params() -> CaseAttachmentCreate:
    # 1x1 transparent PNG (passes magic-number validation).
    content = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR42mNk"
        "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    return CaseAttachmentCreate(
        file_name="pasted.png",
        content_type="image/png",
        size=len(content),
        content=content,
    )


@pytest.fixture
async def test_case(cases_service: CasesService) -> tuple:
    params = CaseCreate(
        summary="Attachments Integration Case",
        description="Case for testing attachments service",
        status=CaseStatus.NEW,
        priority=CasePriority.MEDIUM,
        severity=CaseSeverity.LOW,
    )
    case = await cases_service.create_case(params)
    return case, cases_service


@pytest.fixture
async def configure_minio_for_attachments(
    minio_bucket: str, monkeypatch: pytest.MonkeyPatch
):
    # Point storage at the test MinIO instance and bucket
    monkeypatch.setattr(
        config,
        "TRACECAT__BLOB_STORAGE_ENDPOINT",
        "http://localhost:9000",
        raising=False,
    )
    monkeypatch.setattr(
        config, "TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS", minio_bucket, raising=False
    )

    # Set MinIO credentials for the client
    monkeypatch.setenv(
        "AWS_ACCESS_KEY_ID", os.environ.get("AWS_ACCESS_KEY_ID", "minioadmin")
    )
    monkeypatch.setenv(
        "AWS_SECRET_ACCESS_KEY", os.environ.get("AWS_SECRET_ACCESS_KEY", "minioadmin")
    )

    # Ensure bucket exists from our client perspective
    await ensure_bucket_exists(minio_bucket)


# ----------------------------
# Tests
# ----------------------------


@pytest.mark.anyio
async def test_create_list_download_delete_attachment(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    session: AsyncSession,
):
    case, cases_service = test_case

    # Create attachment
    created = await attachments_service.create_attachment(case, attachment_params)
    assert created.id is not None
    assert created.file.name == "hello.txt"
    assert created.file.content_type == "text/plain"
    assert created.file.size == attachment_params.size

    # List attachments
    items = await attachments_service.list_attachments(case)
    assert len(items) == 1
    assert items[0].id == created.id

    # Download and verify content + metadata
    content, filename, content_type = await attachments_service.download_attachment(
        case, created.id
    )
    assert content == attachment_params.content
    assert filename == attachment_params.file_name
    assert content_type == attachment_params.content_type

    # Presigned download URL
    url, fname, ctype = await attachments_service.get_attachment_download_url(
        case, created.id
    )
    assert isinstance(url, str) and url.startswith("http")
    assert fname == attachment_params.file_name
    assert ctype == attachment_params.content_type

    # Storage usage reflects the file size
    used = await attachments_service.get_total_storage_used(case)
    assert used == attachment_params.size

    # Delete and validate state
    await attachments_service.delete_attachment(case, created.id)

    # Deleted attachments are excluded from getters and listings
    assert await attachments_service.get_attachment(case, created.id) is None
    items_after = await attachments_service.list_attachments(case)
    assert len(items_after) == 0

    # Storage usage resets
    used_after = await attachments_service.get_total_storage_used(case)
    assert used_after == 0

    # Events: 1 created + 1 deleted
    events = await CaseEventsService(session, cases_service.role).list_events(case)
    types = [e.type for e in events]
    assert CaseEventType.ATTACHMENT_CREATED in types
    assert CaseEventType.ATTACHMENT_DELETED in types


@pytest.mark.anyio
async def test_preview_download_url_inline_only_for_images(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    image_attachment_params: CaseAttachmentCreate,
):
    """Preview mode serves images inline; everything else is forced to download."""
    case, _ = test_case
    created = await attachments_service.create_attachment(case, image_attachment_params)

    # Preview requested for an image: served inline with the real content type.
    url, _, ctype = await attachments_service.get_attachment_download_url(
        case, created.id, preview=True
    )
    query = parse_qs(urlparse(url).query)
    assert ctype == "image/png"
    assert query.get("response-content-type") == ["image/png"]
    assert "response-content-disposition" not in query

    # No preview: forced download as octet-stream.
    url_dl, _, _ = await attachments_service.get_attachment_download_url(
        case, created.id, preview=False
    )
    query_dl = parse_qs(urlparse(url_dl).query)
    assert query_dl.get("response-content-type") == ["application/octet-stream"]
    assert "attachment" in query_dl.get("response-content-disposition", [""])[0]


@pytest.mark.anyio
async def test_download_url_keeps_original_filename(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
):
    """Forced downloads are saved under the original name, not the storage key."""
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)

    url, _, _ = await attachments_service.get_attachment_download_url(case, created.id)
    disposition = parse_qs(urlparse(url).query)["response-content-disposition"][0]
    assert disposition == (
        f'attachment; filename="{attachment_params.file_name}"; '
        f"filename*=UTF-8''{attachment_params.file_name}"
    )
    assert created.file.sha256 not in disposition


@pytest.mark.anyio
async def test_preview_forces_download_for_non_image(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
):
    """Preview mode must not serve non-image attachments inline."""
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)

    url, _, _ = await attachments_service.get_attachment_download_url(
        case, created.id, preview=True
    )
    query = parse_qs(urlparse(url).query)
    assert query.get("response-content-type") == ["application/octet-stream"]
    assert "attachment" in query.get("response-content-disposition", [""])[0]


@pytest.mark.anyio
async def test_dedup_same_file_returns_existing_attachment(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    session: AsyncSession,
):
    case, cases_service = test_case

    # First create
    a1 = await attachments_service.create_attachment(case, attachment_params)

    # Second create with identical content should return the same attachment, no new event
    a2 = await attachments_service.create_attachment(case, attachment_params)
    assert a2.id == a1.id

    # Only one created event
    events = await CaseEventsService(session, cases_service.role).list_events(case)
    created_events = [e for e in events if e.type == CaseEventType.ATTACHMENT_CREATED]
    assert len(created_events) == 1


@pytest.mark.anyio
async def test_restore_after_delete_reuses_attachment_id(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    session: AsyncSession,
):
    case, cases_service = test_case

    a1 = await attachments_service.create_attachment(case, attachment_params)
    await attachments_service.delete_attachment(case, a1.id)

    # Recreate with same content should restore and reuse the attachment id
    a2 = await attachments_service.create_attachment(case, attachment_params)
    assert a2.id == a1.id

    # Two created events (initial + restore) and one deleted
    events = await CaseEventsService(session, cases_service.role).list_events(case)
    created_events = [e for e in events if e.type == CaseEventType.ATTACHMENT_CREATED]
    deleted_events = [e for e in events if e.type == CaseEventType.ATTACHMENT_DELETED]
    assert len(created_events) == 2
    assert len(deleted_events) == 1


@pytest.mark.anyio
async def test_max_attachments_limit_enforced(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    second_attachment_params: CaseAttachmentCreate,
    monkeypatch: pytest.MonkeyPatch,
):
    case, _ = test_case

    # Restrict to 1 attachment per case to trigger limit on second create
    monkeypatch.setattr(config, "TRACECAT__MAX_ATTACHMENTS_PER_CASE", 1, raising=False)

    # First attachment succeeds
    await attachments_service.create_attachment(case, attachment_params)

    # Second unique attachment should exceed the limit
    with pytest.raises(MaxAttachmentsExceededError):
        await attachments_service.create_attachment(case, second_attachment_params)


@pytest.mark.anyio
async def test_storage_limit_enforced(
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    monkeypatch: pytest.MonkeyPatch,
):
    """Exceed per-case total storage and expect StorageLimitExceededError."""
    case, _ = test_case
    # Set max storage below file size to trigger limit
    monkeypatch.setattr(
        config,
        "TRACECAT__MAX_CASE_STORAGE_BYTES",
        max(1, attachment_params.size - 1),
        raising=False,
    )
    with pytest.raises(StorageLimitExceededError):
        await attachments_service.create_attachment(case, attachment_params)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_name,exc",
    [
        ("malware.exe", FileExtensionError),
        ("bad/../name.txt", FileNameError),
    ],
)
async def test_validation_errors_filename_and_extension(
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    bad_name: str,
    exc: type[Exception],
):
    """Invalid filename and extension are rejected by the validator."""
    case, _ = test_case
    bad = CaseAttachmentCreate(
        file_name=bad_name,
        content_type="text/plain",
        size=len(attachment_params.content),
        content=attachment_params.content,
    )
    with pytest.raises(exc):
        await attachments_service.create_attachment(case, bad)


@pytest.mark.anyio
async def test_integrity_check_failure_after_object_corruption(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    minio_bucket: str,
    minio_client,
):
    """If blob content is tampered, download fails integrity check."""
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)

    # Corrupt the object in MinIO by overwriting the same key
    key = created.storage_path
    tampered = b"tampered-content"
    minio_client.put_object(
        minio_bucket,
        key,
        BytesIO(tampered),
        length=len(tampered),
        content_type="text/plain",
    )

    with pytest.raises(TracecatException, match="File integrity check failed"):
        await attachments_service.download_attachment(case, created.id)


@pytest.mark.anyio
async def test_delete_authorization_basic_vs_admin(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    session: AsyncSession,
    svc_admin_role,
):
    """Basic user who is not creator cannot delete; admin can."""
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)

    # Attempt delete with a different BASIC user in the same workspace
    other_role = Role(
        type="user",
        workspace_id=attachments_service.role.workspace_id,
        organization_id=attachments_service.role.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )
    other_svc = CaseAttachmentService(session=session, role=other_role)
    with pytest.raises(TracecatAuthorizationError):
        await other_svc.delete_attachment(case, created.id)

    # Admin role can delete
    admin_svc = CaseAttachmentService(session=session, role=svc_admin_role)
    await admin_svc.delete_attachment(case, created.id)


@pytest.mark.anyio
async def test_cross_case_dedup_shares_file(
    configure_minio_for_attachments,
    cases_service: CasesService,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
):
    """Same content attached across cases shares the File entity (dedup)."""
    # Create two cases in same workspace
    c1 = await cases_service.create_case(
        CaseCreate(
            summary="c1",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    c2 = await cases_service.create_case(
        CaseCreate(
            summary="c2",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )

    a1 = await attachments_service.create_attachment(c1, attachment_params)
    a2 = await attachments_service.create_attachment(c2, attachment_params)

    assert a1.id != a2.id
    assert a1.file_id == a2.file_id


@pytest.mark.anyio
async def test_concurrent_uploads_cannot_exceed_attachment_limit(
    configure_minio_for_attachments,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
):
    """Concurrent uploads to the same case must not exceed the case limits.

    Regression test for the attachment quota race: the count/storage checks
    read aggregate state, so two uploads racing on separate database
    connections could both pass the check before either commits. Uses real
    sessions (not the savepoint-bound test session) so each upload holds its
    own connection and transaction, like concurrent API requests do.
    """
    monkeypatch.setattr(config, "TRACECAT__MAX_ATTACHMENTS_PER_CASE", 1)

    now = datetime.now(UTC)
    case = Case(
        workspace_id=svc_role.workspace_id,
        summary="Concurrent attachment uploads",
        description="Case for testing concurrent upload quota checks",
        priority=CasePriority.MEDIUM,
        severity=CaseSeverity.LOW,
        status=CaseStatus.NEW,
        created_at=now,
        updated_at=now,
    )

    async def upload(tag: str) -> CaseAttachment:
        content = f"racing attachment content {tag}".encode()
        params = CaseAttachmentCreate(
            file_name=f"race-{tag}.txt",
            content_type="text/plain",
            size=len(content),
            content=content,
        )
        async with get_async_session_context_manager() as upload_session:
            svc = CaseAttachmentService(session=upload_session, role=svc_role)
            return await svc.create_attachment(case, params)

    try:
        async with get_async_session_context_manager() as setup_session:
            setup_session.add(case)
            await setup_session.commit()
            await setup_session.refresh(case)

        results = await asyncio.gather(upload("a"), upload("b"), return_exceptions=True)

        successes = [r for r in results if isinstance(r, CaseAttachment)]
        rejected = [r for r in results if isinstance(r, MaxAttachmentsExceededError)]
        assert len(successes) == 1, f"Expected exactly one upload to win: {results}"
        assert len(rejected) == 1, f"Expected exactly one upload rejected: {results}"

        async with get_async_session_context_manager() as verify_session:
            svc = CaseAttachmentService(session=verify_session, role=svc_role)
            attachments = await svc.list_attachments(case)
            assert len(attachments) == 1
    finally:
        # This test writes through real connections, so its rows survive the
        # savepoint rollback and must be removed before workspace teardown.
        # Other workers drop custom-field schemas with FKs to the shared case
        # table. A concurrent DELETE can deadlock with that DDL. Retry only the
        # aborted cleanup transaction, using a fresh session each time.
        async for attempt in AsyncRetrying(
            retry=retry_if_exception(
                lambda exc: (
                    isinstance(exc, DBAPIError)
                    and getattr(exc.orig, "sqlstate", None) == "40P01"
                )
            ),
            stop=stop_after_attempt(3),
            wait=wait_fixed(0.1),
            reraise=True,
        ):
            with attempt:
                async with get_async_session_context_manager() as cleanup_session:
                    await cleanup_session.execute(
                        delete(CaseAttachment).where(CaseAttachment.case_id == case.id)
                    )
                    await cleanup_session.execute(
                        delete(CaseEvent).where(CaseEvent.case_id == case.id)
                    )
                    await cleanup_session.execute(
                        delete(Case).where(Case.id == case.id)
                    )
                    await cleanup_session.execute(
                        delete(File).where(File.workspace_id == svc_role.workspace_id)
                    )
                    await cleanup_session.commit()


async def _other_workspace(
    session: AsyncSession, svc_role: Role
) -> tuple[Case, CaseAttachmentService]:
    workspace = Workspace(name="other", organization_id=svc_role.organization_id)
    session.add(workspace)
    await session.flush()
    role = svc_role.model_copy(update={"workspace_id": workspace.id})
    case = await CasesService(session=session, role=role).create_case(
        CaseCreate(
            summary="Other workspace case",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    return case, CaseAttachmentService(session=session, role=role)


async def _enforce_file_rls(session: AsyncSession) -> str:
    """Enforce workspace RLS on files and return a role it applies to."""
    await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    for statement in filter(str.strip, enable_workspace_table_rls("file").split(";")):
        await session.execute(text(statement))
    db_role = f"rls_attachments_{uuid.uuid4().hex[:12]}"
    await session.execute(text(f'CREATE ROLE "{db_role}" NOSUPERUSER NOBYPASSRLS'))
    await session.execute(text(f'GRANT USAGE ON SCHEMA public TO "{db_role}"'))
    await session.execute(
        text(f'GRANT ALL ON ALL TABLES IN SCHEMA public TO "{db_role}"')
    )
    await session.execute(
        text(f'GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO "{db_role}"')
    )
    await session.flush()
    return db_role


@pytest.mark.anyio
async def test_delete_keeps_object_another_workspace_uses(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    session: AsyncSession,
    svc_role: Role,
    minio_bucket: str,
):
    case, _ = test_case
    other_case, other_service = await _other_workspace(session, svc_role)
    theirs = await other_service.create_attachment(other_case, attachment_params)
    mine = await attachments_service.create_attachment(case, attachment_params)
    assert mine.storage_path == theirs.storage_path

    # Under RLS the delete cannot see the other workspace's file by default.
    db_role = await _enforce_file_rls(session)
    await session.execute(text(f'SET ROLE "{db_role}"'))
    try:
        await set_rls_context_from_role(session, svc_role)
        await attachments_service.delete_attachment(case, mine.id)
    finally:
        await session.execute(text("RESET ROLE"))

    content, _, _ = await other_service.download_attachment(other_case, theirs.id)
    assert content == attachment_params.content

    # The last user's delete removes the object.
    await other_service.delete_attachment(other_case, theirs.id)
    assert not await file_exists(theirs.storage_path, minio_bucket)


@pytest.mark.anyio
async def test_delete_keeps_object_while_import_of_same_bytes_in_flight(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    minio_bucket: str,
):
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)

    # Another transaction holds the lock an import of the same bytes takes.
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as import_session:
            await pg_advisory_xact_lock_shared(
                import_session, blob_import_lock_key(created.file.sha256)
            )
            await attachments_service.delete_attachment(case, created.id)
            await import_session.rollback()
    finally:
        await engine.dispose()

    assert await file_exists(created.storage_path, minio_bucket)


@pytest.mark.anyio
async def test_delete_waits_for_upload_of_same_bytes(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    minio_bucket: str,
):
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)

    # Another transaction holds the lock an upload of the same bytes takes.
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    try:
        async with AsyncSession(engine) as upload_session:
            await pg_advisory_xact_lock_shared(
                upload_session, blob_lock_key(created.file.sha256)
            )
            delete = asyncio.create_task(
                attachments_service.delete_attachment(case, created.id)
            )
            await asyncio.sleep(0.5)
            assert not delete.done()
            await upload_session.rollback()
            await delete
    finally:
        await engine.dispose()

    assert not await file_exists(created.storage_path, minio_bucket)


@pytest.mark.anyio
async def test_upload_restores_missing_object_of_existing_file(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    minio_bucket: str,
    minio_client,
):
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)
    minio_client.remove_object(minio_bucket, created.storage_path)

    again = await attachments_service.create_attachment(case, attachment_params)

    assert again.id == created.id
    content, _, _ = await attachments_service.download_attachment(case, again.id)
    assert content == attachment_params.content


@pytest.mark.anyio
async def test_upload_stores_bytes_when_existence_check_fails(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    minio_bucket: str,
    minio_client,
    monkeypatch: pytest.MonkeyPatch,
):
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)
    minio_client.remove_object(minio_bucket, created.storage_path)

    async def fail(*_args, **_kwargs) -> bool:
        raise ClientError({"Error": {"Code": "403"}}, "HeadObject")

    with monkeypatch.context() as patch:
        patch.setattr(blob, "file_exists", fail)
        await attachments_service.create_attachment(case, attachment_params)

    assert await file_exists(created.storage_path, minio_bucket)


@pytest.mark.anyio
async def test_delete_from_one_case_keeps_the_file_on_another_case(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    minio_bucket: str,
):
    case_a, cases_service = test_case
    case_b = await cases_service.create_case(
        CaseCreate(
            summary="Second case",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    on_a = await attachments_service.create_attachment(case_a, attachment_params)
    on_b = await attachments_service.create_attachment(case_b, attachment_params)

    await attachments_service.delete_attachment(case_a, on_a.id)

    assert await attachments_service.list_attachments(case_a) == []
    assert [a.id for a in await attachments_service.list_attachments(case_b)] == [
        on_b.id
    ]
    content, _, _ = await attachments_service.download_attachment(case_b, on_b.id)
    assert content == attachment_params.content
    assert await attachments_service.get_total_storage_used(case_a) == 0

    # The last case's delete removes the stored file.
    await attachments_service.delete_attachment(case_b, on_b.id)
    assert await attachments_service.list_attachments(case_b) == []
    assert not await file_exists(on_b.storage_path, minio_bucket)


async def _own_path_attachment(
    session: AsyncSession, case: Case, content: bytes, bucket: str, creator: Role
) -> CaseAttachment:
    """Store a file the way a later release does: under its workspace's own path."""
    file = File(
        workspace_id=case.workspace_id,
        sha256=hashlib.sha256(content).hexdigest(),
        name="hello.txt",
        content_type="text/plain",
        size=len(content),
        creator_id=creator.user_id,
        uses_workspace_path=True,
    )
    session.add(file)
    await session.flush()
    attachment = CaseAttachment(case_id=case.id, file_id=file.id)
    attachment.file = file
    session.add(attachment)
    await session.flush()
    await blob.upload_file(
        content=content,
        key=attachment_storage_key(file),
        bucket=bucket,
        content_type="text/plain",
    )
    return attachment


@pytest.mark.anyio
async def test_own_path_file_downloads_deletes_and_restores(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    session: AsyncSession,
    minio_bucket: str,
):
    case, _ = test_case
    own = await _own_path_attachment(
        session, case, attachment_params.content, minio_bucket, attachments_service.role
    )
    key = own.storage_path
    assert key == f"attachments/{case.workspace_id}/{own.file_id}"

    content, _, _ = await attachments_service.download_attachment(case, own.id)
    assert content == attachment_params.content

    await attachments_service.delete_attachment(case, own.id)
    assert not await file_exists(key, minio_bucket)

    restored = await attachments_service.create_attachment(case, attachment_params)
    assert restored.id == own.id
    assert await file_exists(key, minio_bucket)
    content, _, _ = await attachments_service.download_attachment(case, restored.id)
    assert content == attachment_params.content


@pytest.mark.anyio
async def test_file_inserted_without_the_path_column_uses_the_hash_path(
    test_case: tuple,
    session: AsyncSession,
):
    case, _ = test_case
    sha256 = "b" * 64
    # Older servers insert rows without the column during a deploy.
    file_id = await session.scalar(
        text(
            "INSERT INTO file (id, workspace_id, sha256, name, content_type, size)"
            " VALUES (gen_random_uuid(), :workspace_id, :sha256, 'a.txt',"
            " 'text/plain', 1) RETURNING id"
        ),
        {"workspace_id": case.workspace_id, "sha256": sha256},
    )
    file = (await session.scalars(select(File).where(File.id == file_id))).one()

    assert file.uses_workspace_path is False
    assert attachment_storage_key(file) == f"attachments/{sha256}"


@pytest.mark.anyio
async def test_hash_path_delete_ignores_own_path_files_with_the_same_bytes(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    session: AsyncSession,
    svc_role: Role,
    minio_bucket: str,
):
    case, _ = test_case
    other_case, other_service = await _other_workspace(session, svc_role)
    own = await _own_path_attachment(
        session, other_case, attachment_params.content, minio_bucket, svc_role
    )
    shared = await attachments_service.create_attachment(case, attachment_params)
    assert shared.storage_path == f"attachments/{shared.file.sha256}"

    await attachments_service.delete_attachment(case, shared.id)

    assert not await file_exists(shared.storage_path, minio_bucket)
    content, _, _ = await other_service.download_attachment(other_case, own.id)
    assert content == attachment_params.content


@pytest.mark.anyio
async def test_own_path_delete_keeps_hash_path_object_with_the_same_bytes(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    session: AsyncSession,
    svc_role: Role,
    minio_bucket: str,
):
    case, _ = test_case
    other_case, other_service = await _other_workspace(session, svc_role)
    own = await _own_path_attachment(
        session, other_case, attachment_params.content, minio_bucket, svc_role
    )
    shared = await attachments_service.create_attachment(case, attachment_params)
    own_key = own.storage_path

    await other_service.delete_attachment(other_case, own.id)

    assert not await file_exists(own_key, minio_bucket)
    content, _, _ = await attachments_service.download_attachment(case, shared.id)
    assert content == attachment_params.content


@pytest.mark.anyio
async def test_failed_delete_commit_keeps_the_stored_file(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    minio_bucket: str,
    monkeypatch: pytest.MonkeyPatch,
):
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)

    async def fail() -> None:
        raise DBAPIError("COMMIT", None, Exception("commit failed"))

    with monkeypatch.context() as patch:
        patch.setattr(attachments_service.session, "commit", fail)
        with pytest.raises(DBAPIError):
            await attachments_service.delete_attachment(case, created.id)

    assert await file_exists(created.storage_path, minio_bucket)


@pytest.mark.anyio
async def test_delete_locks_the_case_before_removing_its_link(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
):
    case_a, cases_service = test_case
    case_b = await cases_service.create_case(
        CaseCreate(
            summary="Second case",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    on_a = await attachments_service.create_attachment(case_a, attachment_params)
    await attachments_service.create_attachment(case_b, attachment_params)
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        await attachments_service.delete_attachment(case_a, on_a.id)
    finally:
        event.remove(Engine, "before_cursor_execute", record)

    # A case deletion locks the case row, then the link; take them in that order.
    case_lock = next(
        (
            i
            for i, sql in enumerate(statements)
            if 'FROM "case"' in sql and sql.endswith("FOR KEY SHARE")
        ),
        len(statements),
    )
    link_delete = next(
        i
        for i, sql in enumerate(statements)
        if sql.startswith("DELETE FROM case_attachment")
    )
    assert case_lock < link_delete


@pytest.mark.anyio
async def test_delete_succeeds_when_removing_the_stored_file_fails(
    configure_minio_for_attachments,
    test_case: tuple,
    attachments_service: CaseAttachmentService,
    attachment_params: CaseAttachmentCreate,
    monkeypatch: pytest.MonkeyPatch,
):
    case, _ = test_case
    created = await attachments_service.create_attachment(case, attachment_params)

    async def fail(**_: object) -> None:
        raise ClientError({"Error": {"Code": "500"}}, "DeleteObject")

    with monkeypatch.context() as patch:
        patch.setattr(blob, "delete_file", fail)
        await attachments_service.delete_attachment(case, created.id)

    assert await attachments_service.list_attachments(case) == []
