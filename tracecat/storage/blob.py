"""File upload and download functions for S3/MinIO."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import os
import random
import threading
import weakref
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import aioboto3
from aiobotocore.config import AioConfig
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    HTTPClientError,
    IncompleteReadError,
    SSLError,
)
from botocore.exceptions import (
    ConnectionError as BotoConnectionError,
)

from tracecat import config
from tracecat.concurrency import run_blocking_rejoin_on_cancel
from tracecat.logger import logger

if TYPE_CHECKING:
    from aiobotocore.response import StreamingBody
    from types_aiobotocore_s3.client import S3Client
    from types_aiobotocore_s3.type_defs import (
        BucketLifecycleConfigurationTypeDef,
        CopyObjectRequestTypeDef,
        GetBucketLifecycleConfigurationOutputTypeDef,
        LifecycleRuleOutputTypeDef,
        PutObjectRequestTypeDef,
    )


DEFAULT_DOWNLOAD_CHUNK_SIZE_BYTES = 8 * 1024 * 1024  # 8MB
DEFAULT_UPLOAD_CHUNK_SIZE_BYTES = 8 * 1024 * 1024  # 8MB
DEFAULT_UPLOAD_MAX_CONCURRENCY = 4
DEFAULT_UPLOAD_MAX_IO_QUEUE_SIZE = 2
_REDACTED_STORAGE_IDENTIFIER = "<redacted>"
_LIFECYCLE_PUT_MAX_ATTEMPTS = 5
_LIFECYCLE_PUT_BASE_DELAY_SECONDS = 0.25


_RETRYABLE_STORAGE_ERROR_CODES = frozenset(
    {
        "InternalError",
        "ServiceUnavailable",
        "SlowDown",
        "RequestTimeout",
        "500",
        "502",
        "503",
        "504",
    }
)


def _is_retryable_download_client_error(
    error: ClientError, *, error_code: str | None
) -> bool:
    """Return True when an S3 ClientError reflects a transient service fault."""
    status_code = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status_code == 501:
        return False
    if isinstance(status_code, int) and status_code >= 500:
        return True
    return error_code in _RETRYABLE_STORAGE_ERROR_CODES


def _is_retryable_download_botocore_error(error: BotoCoreError) -> bool:
    """Return True when a botocore error reflects a transient transport fault."""
    if isinstance(error, SSLError):
        return False
    return isinstance(
        error, (BotoConnectionError, HTTPClientError, IncompleteReadError)
    )


class StorageDownloadError(RuntimeError):
    """A storage download failed without exposing object identifiers."""

    def __init__(
        self,
        *,
        error_code: str | None,
        retryable: bool = False,
    ) -> None:
        super().__init__("Storage download failed")
        self.error_code = error_code
        self.retryable = retryable


class StorageUploadError(RuntimeError):
    """A storage upload failed without exposing object identifiers."""

    def __init__(self, *, error_code: str | None) -> None:
        super().__init__("Storage upload failed")
        self.error_code = error_code


class StorageMetadataError(RuntimeError):
    """A storage metadata request failed without exposing object identifiers."""

    def __init__(self, *, error_code: str | None) -> None:
        super().__init__("Storage metadata request failed")
        self.error_code = error_code


class StorageDeleteError(RuntimeError):
    """A storage deletion failed without exposing object identifiers."""

    def __init__(self, *, error_code: str | None) -> None:
        super().__init__("Storage deletion failed")
        self.error_code = error_code


class StorageCopyError(RuntimeError):
    """A storage copy failed without exposing object identifiers."""

    def __init__(self, *, error_code: str | None) -> None:
        super().__init__("Storage copy failed")
        self.error_code = error_code


class StoragePresignError(RuntimeError):
    """Storage URL generation failed without exposing object identifiers."""

    def __init__(self, *, error_code: str | None) -> None:
        super().__init__("Storage URL generation failed")
        self.error_code = error_code


def _storage_log_identifiers(
    key: str,
    bucket: str,
    *,
    redact: bool,
) -> tuple[str, str]:
    """Return storage identifiers that are safe for logs and errors."""
    if redact:
        return _REDACTED_STORAGE_IDENTIFIER, _REDACTED_STORAGE_IDENTIFIER
    return key, bucket


def _safe_storage_error_code(value: object) -> str | None:
    """Return a bounded machine code, never provider-controlled prose."""
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    if not value.isascii() or any(
        not (character.isalnum() or character in "._-") for character in value
    ):
        return None
    return value


# Shared S3/MinIO client config: pin SigV4 so presigned URLs never fall back to
# deprecated SigV2 on custom endpoints, and use explicit standard-mode retries
# so transient failures (throttling, 5xx, connection resets) are retried with
# backoff instead of surfacing on the first error.
# Size the connection pool against the default worker concurrency
# (TEMPORAL__THREADPOOL_MAX_WORKERS / TEMPORAL__MAX_CONCURRENT_ACTIVITIES = 100)
# because sync DSL activities share one background I/O loop and S3 client
# instead of creating one client (10 connections each) per worker thread.
_STORAGE_CLIENT_MAX_POOL_CONNECTIONS = 100
_STORAGE_CLIENT_CONFIG = AioConfig(
    signature_version="s3v4",
    max_pool_connections=_STORAGE_CLIENT_MAX_POOL_CONNECTIONS,
    retries={
        # botocore's "max_attempts" means retries-after-initial; use
        # "total_max_attempts" so the knob is the total request count.
        "total_max_attempts": config.TRACECAT__BLOB_STORAGE_MAX_ATTEMPTS,
        "mode": "standard",
    },
)


# AWS S3 (no custom endpoint) additionally pins virtual-host addressing. Left to
# its defaults, botocore presigns against the legacy global
# `<bucket>.s3.amazonaws.com` host, while the deployment CSP only allows the
# regional `<bucket>.s3.<region>.amazonaws.com` origin, so the browser would
# block every presigned request.
_AWS_STORAGE_CLIENT_CONFIG = _STORAGE_CLIENT_CONFIG.merge(
    AioConfig(
        s3={"addressing_style": "virtual"},
    )
)


@dataclass
class _StorageClientEntry:
    context: AbstractAsyncContextManager[S3Client] | None = field(
        default=None, repr=False
    )
    client: S3Client | None = field(default=None, repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


# aiobotocore clients own the aiohttp ClientSession/TCPConnector that opens file
# descriptors. Keep one entered client per event loop so concurrent
# materialization reuses the HTTP connector instead of opening and closing one
# connector per blob fetch.
_STORAGE_CLIENTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, _StorageClientEntry
] = weakref.WeakKeyDictionary()
_STORAGE_CLIENT_CLOSE_HOOK_LOOPS: weakref.WeakSet[asyncio.AbstractEventLoop] = (
    weakref.WeakSet()
)
_STORAGE_CLIENTS_LOCK = threading.RLock()
# Retain inherited storage clients when resetting the child cache so the fork
# hook does not finalize them: finalizing emits aiohttp "Unclosed client
# session" / "Unclosed connector" warnings and can touch sockets shared with
# the parent. Forked children must still exit via os._exit() or exec, because
# normal interpreter shutdown clears module globals and runs finalizers.
_INHERITED_STORAGE_CLIENTS: list[_StorageClientEntry] = []


def _reset_storage_client_cache_after_fork() -> None:
    global _STORAGE_CLIENTS_LOCK
    _STORAGE_CLIENTS_LOCK = threading.RLock()
    _INHERITED_STORAGE_CLIENTS.extend(
        entry
        for entry in _STORAGE_CLIENTS.values()
        if entry.context is not None or entry.client is not None
    )
    _STORAGE_CLIENTS.clear()
    _STORAGE_CLIENT_CLOSE_HOOK_LOOPS.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_storage_client_cache_after_fork)


def _create_storage_client_context() -> AbstractAsyncContextManager[S3Client]:
    session = aioboto3.Session()
    # Only override TLS verification when it is explicitly disabled. Passing
    # verify=True would bypass botocore's default CA-bundle resolution
    # (AWS_CA_BUNDLE / the ca_bundle config), so leave it as None in the default
    # case to preserve that behavior.
    verify = None if config.TRACECAT__BLOB_STORAGE_SSL_VERIFY else False
    # Configure client based on protocol
    if config.TRACECAT__BLOB_STORAGE_ENDPOINT:
        # MinIO configuration - use AWS_* or MINIO_ROOT_* credentials
        return session.client(
            "s3",
            endpoint_url=config.TRACECAT__BLOB_STORAGE_ENDPOINT,
            config=_STORAGE_CLIENT_CONFIG,
            verify=verify,
            # Defaults to minio default credentials. MUST REPLACE WITH PRODUCTION CREDENTIALS.
            aws_access_key_id=os.environ.get(
                "AWS_ACCESS_KEY_ID",
                os.environ.get("MINIO_ROOT_USER"),
            ),
            aws_secret_access_key=os.environ.get(
                "AWS_SECRET_ACCESS_KEY",
                os.environ.get("MINIO_ROOT_PASSWORD"),
            ),
        )
    # AWS S3 configuration - use AWS credentials from environment or default credential chain
    return session.client("s3", config=_AWS_STORAGE_CLIENT_CONFIG, verify=verify)


async def _get_storage_client() -> S3Client:
    loop = asyncio.get_running_loop()
    with _STORAGE_CLIENTS_LOCK:
        entry = _STORAGE_CLIENTS.get(loop)
        if entry is None:
            entry = _StorageClientEntry()
            _STORAGE_CLIENTS[loop] = entry
            _ensure_storage_client_loop_close_hook(loop)

    async with entry.lock:
        client = entry.client
        if client is None:
            context = _create_storage_client_context()
            try:
                client = await context.__aenter__()
            except Exception:
                entry.context = None
                entry.client = None
                raise
            entry.context = context
            entry.client = client
        return client


def clear_storage_session_cache() -> None:
    """Clear cached storage clients without awaiting context shutdown.

    Prefer `close_storage_client_cache()` when a cached client may have been
    opened. This synchronous helper exists for tests that patch client creation
    before any real HTTP connector is entered.
    """
    with _STORAGE_CLIENTS_LOCK:
        _STORAGE_CLIENTS.clear()


def _pop_storage_client_entries_for_loop_shutdown(
    loop: asyncio.AbstractEventLoop,
) -> list[_StorageClientEntry]:
    with _STORAGE_CLIENTS_LOCK:
        entry = _STORAGE_CLIENTS.pop(loop, None)
    return [entry] if entry is not None else []


def _pop_storage_client_entries_for_cache_shutdown(
    loop: asyncio.AbstractEventLoop,
) -> list[_StorageClientEntry]:
    entries: list[_StorageClientEntry] = []
    with _STORAGE_CLIENTS_LOCK:
        if current_entry := _STORAGE_CLIENTS.pop(loop, None):
            entries.append(current_entry)
        for cached_loop, entry in list(_STORAGE_CLIENTS.items()):
            if cached_loop.is_closed():
                _STORAGE_CLIENTS.pop(cached_loop, None)
                entries.append(entry)
    return entries


async def _close_storage_client_entry(entry: _StorageClientEntry) -> None:
    async with entry.lock:
        context = entry.context
        entry.context = None
        entry.client = None
        if context is not None:
            await context.__aexit__(None, None, None)


async def _close_storage_client_entries(
    entries: list[_StorageClientEntry],
) -> None:
    for entry in entries:
        await _close_storage_client_entry(entry)


def _ensure_storage_client_loop_close_hook(loop: asyncio.AbstractEventLoop) -> None:
    if loop in _STORAGE_CLIENT_CLOSE_HOOK_LOOPS:
        return

    original_close = loop.close

    def close_with_storage_client_cache() -> None:
        try:
            if not loop.is_running() and not loop.is_closed():
                entries = _pop_storage_client_entries_for_loop_shutdown(loop)
                if entries:
                    loop.run_until_complete(_close_storage_client_entries(entries))
        except Exception as e:
            logger.warning(
                "Failed to close storage client cache before loop shutdown",
                error=e,
            )
        finally:
            original_close()

    loop.close = close_with_storage_client_cache
    _STORAGE_CLIENT_CLOSE_HOOK_LOOPS.add(loop)


async def close_storage_client_cache() -> None:
    """Close and clear cached aiobotocore clients for this loop and stale loops.

    Temporary event loops can be kept alive by cached aiobotocore/aiohttp state,
    so weak-key eviction alone is not enough. Do not close clients owned by other
    running loops, but drain entries for the current loop and loops that have
    already been closed.
    """
    loop = asyncio.get_running_loop()
    entries = _pop_storage_client_entries_for_cache_shutdown(loop)
    await _close_storage_client_entries(entries)


@asynccontextmanager
async def get_storage_client() -> AsyncGenerator[S3Client]:
    """Get a configured S3 client for either AWS S3.

    Yields:
        Configured aioboto3 S3 client
    """
    yield await _get_storage_client()


async def ensure_bucket_exists(bucket: str) -> None:
    """Ensure the storage bucket exists, creating it if necessary.

    Args:
        bucket: Bucket name (required)
    """

    async with get_storage_client() as s3_client:
        try:
            await s3_client.head_bucket(Bucket=bucket)
            logger.debug("Bucket exists", bucket=bucket)
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code == "404":
                # Bucket doesn't exist, create it
                try:
                    await s3_client.create_bucket(Bucket=bucket)
                    logger.info("Created bucket", bucket=bucket)
                except ClientError as create_error:
                    create_code = create_error.response.get("Error", {}).get("Code")
                    if create_code == "BucketAlreadyOwnedByYou":
                        logger.debug("Bucket already exists", bucket=bucket)
                    else:
                        logger.error(
                            "Failed to create bucket",
                            bucket=bucket,
                            error=str(create_error),
                        )
                        raise
            else:
                logger.error(
                    "Failed to check bucket existence",
                    bucket=bucket,
                    error=str(e),
                )
                raise


_verified_buckets: set[str] = set()


async def ensure_bucket_exists_once(bucket: str) -> None:
    """Ensure the bucket exists, skipping the S3 check once it has passed.

    For hot paths that would otherwise send a HEAD request before every upload.
    Concurrent first calls may each check. A bucket deleted after a passing
    check is not recreated until restart.

    Args:
        bucket: Bucket name (required)
    """
    if bucket in _verified_buckets:
        return
    await ensure_bucket_exists(bucket)
    _verified_buckets.add(bucket)


async def get_bucket_lifecycle(
    bucket: str,
) -> GetBucketLifecycleConfigurationOutputTypeDef | None:
    """Get the current lifecycle configuration for a bucket.

    Args:
        bucket: Bucket name

    Returns:
        Lifecycle configuration response, or None if not configured.
    """
    async with get_storage_client() as s3_client:
        try:
            response = await s3_client.get_bucket_lifecycle_configuration(Bucket=bucket)
            logger.debug("Retrieved bucket lifecycle configuration", bucket=bucket)
            return response
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code == "NoSuchLifecycleConfiguration":
                logger.debug("No lifecycle configuration exists", bucket=bucket)
                return None
            logger.error(
                "Failed to get bucket lifecycle configuration",
                bucket=bucket,
                error=str(e),
            )
            raise


def _is_whole_bucket_filter(rule: LifecycleRuleOutputTypeDef) -> bool:
    """Return True when a lifecycle rule applies to all objects in the bucket."""
    if "Filter" in rule:
        return rule["Filter"] in ({}, {"Prefix": ""}) and not rule.get("Prefix")
    return rule.get("Prefix") == ""


def _lifecycle_rule_matches(
    lifecycle: GetBucketLifecycleConfigurationOutputTypeDef | None,
    *,
    rule_id: str,
    expiration_days: int,
) -> bool:
    """Return True when a lifecycle config already has the desired whole-bucket rule."""
    if lifecycle is None:
        return False
    for rule in lifecycle.get("Rules", []):
        if (
            rule.get("ID") == rule_id
            and rule.get("Status") == "Enabled"
            and rule.get("Expiration") == {"Days": expiration_days}
            and _is_whole_bucket_filter(rule)
        ):
            return True
    return False


async def configure_bucket_lifecycle(
    bucket: str,
    expiration_days: int,
    rule_id: str = "workflow-artifact-expiration",
) -> None:
    """Configure lifecycle rules for a bucket to expire objects after N days.

    Args:
        bucket: Bucket name
        expiration_days: Number of days after which objects expire.
            If <= 0, any existing lifecycle rule is removed.
        rule_id: Identifier for the lifecycle rule.
    """
    if expiration_days <= 0:
        # Remove existing lifecycle rule if present
        async with get_storage_client() as s3_client:
            try:
                await s3_client.delete_bucket_lifecycle(Bucket=bucket)
                logger.info(
                    "Removed bucket lifecycle configuration",
                    bucket=bucket,
                )
            except ClientError as e:
                error_code = e.response.get("Error", {}).get("Code")
                if error_code == "NoSuchLifecycleConfiguration":
                    logger.debug(
                        "No lifecycle configuration to remove",
                        bucket=bucket,
                    )
                else:
                    logger.error(
                        "Failed to remove bucket lifecycle configuration",
                        bucket=bucket,
                        error=str(e),
                    )
                    raise
        return

    lifecycle_config: BucketLifecycleConfigurationTypeDef = {
        "Rules": [
            {
                "ID": rule_id,
                "Status": "Enabled",
                "Filter": {"Prefix": ""},
                "Expiration": {"Days": expiration_days},
            }
        ]
    }

    for attempt in range(1, _LIFECYCLE_PUT_MAX_ATTEMPTS + 1):
        if _lifecycle_rule_matches(
            await get_bucket_lifecycle(bucket),
            rule_id=rule_id,
            expiration_days=expiration_days,
        ):
            if attempt == 1:
                logger.debug(
                    "Bucket lifecycle rule already configured",
                    bucket=bucket,
                    rule_id=rule_id,
                    expiration_days=expiration_days,
                )
            else:
                logger.info(
                    "Bucket lifecycle already configured by concurrent replica",
                    bucket=bucket,
                    rule_id=rule_id,
                    expiration_days=expiration_days,
                    attempt=attempt,
                )
            return

        conflict: ClientError | None = None
        try:
            async with get_storage_client() as s3_client:
                await s3_client.put_bucket_lifecycle_configuration(
                    Bucket=bucket,
                    LifecycleConfiguration=lifecycle_config,
                )
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code != "OperationAborted":
                logger.error(
                    "Failed to configure bucket lifecycle",
                    bucket=bucket,
                    error=str(e),
                )
                raise
            conflict = e
        else:
            logger.info(
                "Configured bucket lifecycle",
                bucket=bucket,
                rule_id=rule_id,
                expiration_days=expiration_days,
            )
            return

        if attempt >= _LIFECYCLE_PUT_MAX_ATTEMPTS:
            if _lifecycle_rule_matches(
                await get_bucket_lifecycle(bucket),
                rule_id=rule_id,
                expiration_days=expiration_days,
            ):
                logger.info(
                    "Bucket lifecycle already configured by concurrent replica",
                    bucket=bucket,
                    rule_id=rule_id,
                    expiration_days=expiration_days,
                    attempt=attempt,
                )
                return
            logger.error(
                "Failed to configure bucket lifecycle after retries",
                bucket=bucket,
                attempts=attempt,
                error=str(conflict),
            )
            raise conflict

        base_delay = _LIFECYCLE_PUT_BASE_DELAY_SECONDS * (2 ** (attempt - 1))
        delay = random.uniform(base_delay * 0.5, base_delay * 1.5)
        logger.warning(
            "Retrying bucket lifecycle configuration after conflict",
            bucket=bucket,
            rule_id=rule_id,
            attempt=attempt,
            max_attempts=_LIFECYCLE_PUT_MAX_ATTEMPTS,
            delay_seconds=round(delay, 3),
        )
        await asyncio.sleep(delay)


def _rewrite_presigned_endpoint(url: str) -> str:
    """Swap the internal storage endpoint prefix for the browser-reachable one."""
    internal = config.TRACECAT__BLOB_STORAGE_ENDPOINT
    public = config.TRACECAT__BLOB_STORAGE_PRESIGNED_URL_ENDPOINT
    if not internal or not public or not url.startswith(internal):
        return url
    return f"{public}{url[len(internal) :]}"


def _attachment_disposition(filename: str) -> str:
    """Build a ``Content-Disposition: attachment`` value for a user-supplied name.

    The quoted fallback keeps only ASCII letters, digits, spaces, dots,
    underscores and hyphens, so the name cannot close the quotes or add a
    parameter. The exact name travels percent-encoded in ``filename*``.
    """
    fallback = "".join(
        char if char.isascii() and (char.isalnum() or char in " ._-") else "_"
        for char in filename
    )
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


async def generate_presigned_download_url(
    key: str,
    bucket: str,
    expiry: int | None = None,
    force_download: bool = True,
    override_content_type: str | None = None,
    redact_log_identifiers: bool = False,
    download_filename: str | None = None,
) -> str:
    """Generate a presigned URL for downloading a file with enhanced security.

    Args:
        key: The S3 object key
        bucket: Bucket name (required)
        expiry: URL expiry time in seconds (defaults to config)
        force_download: If True, forces Content-Disposition: attachment
        override_content_type: Override the Content-Type header (e.g., 'application/octet-stream')
        download_filename: Name the browser saves a forced download under.
            Sanitized into the header; never part of the key. Defaults to the
            last segment of the key.
        redact_log_identifiers: Hide the key, bucket, and provider prose in logs
            and raised errors.

    Returns:
        Presigned URL for downloading the file

    Raises:
        ClientError: If an unredacted URL generation fails.
        StoragePresignError: If a redacted URL generation fails.
    """
    expiry = expiry or config.TRACECAT__BLOB_STORAGE_PRESIGNED_URL_EXPIRY
    log_key, log_bucket = _storage_log_identifiers(
        key,
        bucket,
        redact=redact_log_identifiers,
    )

    # Build request parameters with security headers
    params = {"Bucket": bucket, "Key": key}

    # Force download instead of inline display
    if force_download:
        if download_filename is not None:
            params["ResponseContentDisposition"] = _attachment_disposition(
                download_filename
            )
        else:
            # Extract filename from key for proper download naming
            filename = key.split("/")[-1] if "/" in key else key
            params["ResponseContentDisposition"] = f'attachment; filename="{filename}"'

    # Override content type to prevent browser execution
    if override_content_type:
        params["ResponseContentType"] = override_content_type

    try:
        async with get_storage_client() as s3_client:
            url = await s3_client.generate_presigned_url(
                "get_object",
                Params=params,
                ExpiresIn=expiry,
            )
            url = _rewrite_presigned_endpoint(url)
            return url
    except ClientError as e:
        if redact_log_identifiers:
            error_code = _safe_storage_error_code(
                e.response.get("Error", {}).get("Code")
            )
            logger.error(
                "Failed to generate presigned download URL",
                key=log_key,
                bucket=log_bucket,
                error_code=error_code,
                error_type=type(e).__name__,
            )
            raise StoragePresignError(error_code=error_code) from None
        logger.error(
            "Failed to generate presigned download URL",
            key=key,
            bucket=bucket,
            error=str(e),
        )
        raise
    except BotoCoreError as e:
        if not redact_log_identifiers:
            raise
        logger.error(
            "Failed to generate presigned download URL",
            key=log_key,
            bucket=log_bucket,
            error_code=None,
            error_type=type(e).__name__,
        )
        raise StoragePresignError(error_code=None) from None


async def generate_presigned_upload_url(
    key: str,
    bucket: str,
    expiry: int | None = None,
    content_type: str | None = None,
    checksum_sha256: str | None = None,
    redact_log_identifiers: bool = False,
    content_length: int | None = None,
) -> str:
    """Generate a presigned URL for uploading a file.

    Args:
        key: The S3 object key
        bucket: Bucket name (required)
        expiry: URL expiry time in seconds (defaults to config)
        content_type: Optional content type constraint
        checksum_sha256: Optional base64-encoded SHA-256 checksum constraint
        content_length: Optional exact size in bytes; storage refuses any other.
        redact_log_identifiers: Hide the key, bucket, and provider prose in logs
            and raised errors.

    Returns:
        Presigned URL for uploading the file

    Raises:
        ClientError: If an unredacted URL generation fails.
        StoragePresignError: If a redacted URL generation fails.
    """
    expiry = expiry or config.TRACECAT__BLOB_STORAGE_PRESIGNED_URL_EXPIRY
    log_key, log_bucket = _storage_log_identifiers(
        key,
        bucket,
        redact=redact_log_identifiers,
    )

    params: dict[str, str | int] = {"Bucket": bucket, "Key": key}
    if content_type:
        params["ContentType"] = content_type
    if content_length is not None:
        params["ContentLength"] = content_length
    if checksum_sha256 is not None:
        params["ChecksumSHA256"] = checksum_sha256

    try:
        async with get_storage_client() as s3_client:
            url = await s3_client.generate_presigned_url(
                "put_object",
                Params=params,
                ExpiresIn=expiry,
            )
            url = _rewrite_presigned_endpoint(url)
            logger.debug(
                "Generated presigned upload URL",
                key=log_key,
                bucket=log_bucket,
                expiry=expiry,
                content_type=content_type,
                checksum_sha256=checksum_sha256,
            )
            return url
    except ClientError as e:
        if redact_log_identifiers:
            error_code = _safe_storage_error_code(
                e.response.get("Error", {}).get("Code")
            )
            logger.error(
                "Failed to generate presigned upload URL",
                key=log_key,
                bucket=log_bucket,
                error_code=error_code,
                error_type=type(e).__name__,
            )
            raise StoragePresignError(error_code=error_code) from None
        logger.error(
            "Failed to generate presigned upload URL",
            key=key,
            bucket=bucket,
            error=str(e),
        )
        raise
    except BotoCoreError as e:
        if not redact_log_identifiers:
            raise
        logger.error(
            "Failed to generate presigned upload URL",
            key=log_key,
            bucket=log_bucket,
            error_code=None,
            error_type=type(e).__name__,
        )
        raise StoragePresignError(error_code=None) from None


async def upload_file(
    content: bytes,
    key: str,
    bucket: str,
    content_type: str | None = None,
    *,
    redact_log_identifiers: bool = False,
) -> None:
    """Upload a file to S3.

    Args:
        content: The file content as bytes
        key: The S3 object key
        bucket: Bucket name (required)
        content_type: Optional MIME type of the file
        redact_log_identifiers: Hide the key, bucket, and provider prose in logs
            and raised errors.

    Raises:
        ClientError: If an unredacted upload fails.
        StorageUploadError: If a redacted upload fails.
    """

    log_key, log_bucket = _storage_log_identifiers(
        key,
        bucket,
        redact=redact_log_identifiers,
    )

    try:
        async with get_storage_client() as s3_client:
            kwargs: PutObjectRequestTypeDef = {
                "Bucket": bucket,
                "Key": key,
                "Body": content,
            }
            if content_type:
                kwargs["ContentType"] = content_type

            await s3_client.put_object(**kwargs)
            logger.info(
                "File uploaded successfully",
                key=log_key,
                bucket=log_bucket,
                size=len(content),
            )
    except ClientError as e:
        if redact_log_identifiers:
            error_code = _safe_storage_error_code(
                e.response.get("Error", {}).get("Code")
            )
            logger.error(
                "Failed to upload file",
                key=log_key,
                bucket=log_bucket,
                error_code=error_code,
                error_type=type(e).__name__,
            )
            raise StorageUploadError(error_code=error_code) from None
        logger.error(
            "Failed to upload file",
            key=key,
            bucket=bucket,
            error=str(e),
        )
        raise
    except BotoCoreError as e:
        if not redact_log_identifiers:
            raise
        logger.error(
            "Failed to upload file",
            key=log_key,
            bucket=log_bucket,
            error_code=None,
            error_type=type(e).__name__,
        )
        raise StorageUploadError(error_code=None) from None


async def upload_file_from_path(
    path: Path,
    key: str,
    bucket: str,
    content_type: str | None = None,
) -> None:
    """Stream a file from disk to S3 using multipart upload.

    Avoids loading the entire file into memory, which matters for large
    artifacts like registry venv tarballs.

    Args:
        path: Local file to upload
        key: S3 object key
        bucket: Bucket name (required)
        content_type: Optional MIME type

    Raises:
        FileNotFoundError: If `path` does not exist
        ClientError: If the upload fails
    """
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")

    extra_args = {"ContentType": content_type} if content_type else None
    transfer_config = TransferConfig(
        multipart_threshold=DEFAULT_UPLOAD_CHUNK_SIZE_BYTES,
        multipart_chunksize=DEFAULT_UPLOAD_CHUNK_SIZE_BYTES,
        max_concurrency=DEFAULT_UPLOAD_MAX_CONCURRENCY,
        max_io_queue=DEFAULT_UPLOAD_MAX_IO_QUEUE_SIZE,
    )

    try:
        async with get_storage_client() as s3_client:
            await s3_client.upload_file(
                Filename=str(path),
                Bucket=bucket,
                Key=key,
                ExtraArgs=extra_args,
                Config=transfer_config,
            )
            logger.info(
                "File uploaded successfully",
                key=key,
                bucket=bucket,
                size=path.stat().st_size,
            )
    except ClientError as e:
        logger.error(
            "Failed to upload file",
            key=key,
            bucket=bucket,
            error=str(e),
        )
        raise


async def copy_file(
    *,
    source_key: str,
    destination_key: str,
    bucket: str,
    content_type: str | None = None,
    redact_log_identifiers: bool = False,
) -> None:
    """Copy an object within a bucket without routing bytes through the app.

    Args:
        source_key: Existing object key.
        destination_key: Key for the copied object.
        bucket: Bucket containing both objects.
        content_type: Optional content type to replace on the copied object.
        redact_log_identifiers: Hide both keys, the bucket, and provider prose
            in logs and raised errors.

    Raises:
        ClientError: If an unredacted copy fails.
        StorageCopyError: If a redacted copy fails.
    """

    log_source_key, log_bucket = _storage_log_identifiers(
        source_key,
        bucket,
        redact=redact_log_identifiers,
    )
    log_destination_key, _ = _storage_log_identifiers(
        destination_key,
        bucket,
        redact=redact_log_identifiers,
    )

    try:
        async with get_storage_client() as s3_client:
            kwargs: CopyObjectRequestTypeDef = {
                "Bucket": bucket,
                "Key": destination_key,
                "CopySource": {"Bucket": bucket, "Key": source_key},
            }
            if content_type:
                kwargs["ContentType"] = content_type
                kwargs["MetadataDirective"] = "REPLACE"

            await s3_client.copy_object(**kwargs)
            logger.info(
                "File copied successfully",
                source_key=log_source_key,
                destination_key=log_destination_key,
                bucket=log_bucket,
            )
    except ClientError as e:
        if redact_log_identifiers:
            error_code = _safe_storage_error_code(
                e.response.get("Error", {}).get("Code")
            )
            logger.error(
                "Failed to copy file",
                source_key=log_source_key,
                destination_key=log_destination_key,
                bucket=log_bucket,
                error_code=error_code,
                error_type=type(e).__name__,
            )
            raise StorageCopyError(error_code=error_code) from None
        logger.error(
            "Failed to copy file",
            source_key=source_key,
            destination_key=destination_key,
            bucket=bucket,
            error=str(e),
        )
        raise
    except BotoCoreError as e:
        if not redact_log_identifiers:
            raise
        logger.error(
            "Failed to copy file",
            source_key=log_source_key,
            destination_key=log_destination_key,
            bucket=log_bucket,
            error_code=None,
            error_type=type(e).__name__,
        )
        raise StorageCopyError(error_code=None) from None


async def download_file(
    key: str,
    bucket: str,
    *,
    redact_log_identifiers: bool = False,
) -> bytes:
    """Download a file from S3.

    Args:
        key: The S3 object key
        bucket: Bucket name (required)
        redact_log_identifiers: Hide the key, bucket, and provider prose in logs
            and raised errors.

    Returns:
        File content as bytes

    Raises:
        ClientError: If an unredacted download fails.
        StorageDownloadError: If a redacted download fails.
        FileNotFoundError: If the file doesn't exist.
    """

    log_key, log_bucket = _storage_log_identifiers(
        key,
        bucket,
        redact=redact_log_identifiers,
    )
    async with open_download_stream(
        key=key,
        bucket=bucket,
        redact_log_identifiers=redact_log_identifiers,
    ) as (stream, _):
        content = await stream.read()

    logger.debug(
        "File downloaded successfully",
        key=log_key,
        bucket=log_bucket,
        size=len(content),
    )
    return content


async def download_file_range(
    *,
    key: str,
    bucket: str,
    start: int,
    end: int | None = None,
) -> bytes:
    """Download a byte range from an S3 object.

    Args:
        key: The S3 object key
        bucket: Bucket name (required)
        start: Inclusive start byte offset
        end: Inclusive end byte offset. If omitted, reads until EOF.

    Returns:
        The requested byte range as bytes

    Raises:
        FileNotFoundError: If the object doesn't exist
        ValueError: If the provided range is invalid
        ClientError: If the download fails
    """
    if start < 0:
        raise ValueError("Range start must be >= 0")
    if end is not None and end < start:
        raise ValueError("Range end must be >= start")

    range_header = f"bytes={start}-" if end is None else f"bytes={start}-{end}"

    try:
        async with get_storage_client() as s3_client:
            response = await s3_client.get_object(
                Bucket=bucket,
                Key=key,
                Range=range_header,
            )
            body: StreamingBody = response["Body"]
            async with body as stream:
                content = await stream.read()
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code")
        if error_code == "NoSuchKey":
            logger.warning(
                "File not found in storage",
                key=key,
                bucket=bucket,
            )
            raise FileNotFoundError from e
        if error_code == "InvalidRange":
            raise ValueError(
                f"Invalid range requested for {bucket}/{key}: {range_header}"
            ) from e
        logger.error(
            "Failed to download file range",
            key=key,
            bucket=bucket,
            range=range_header,
            error=str(e),
        )
        raise

    logger.debug(
        "File range downloaded successfully",
        key=key,
        bucket=bucket,
        range=range_header,
        size=len(content),
    )
    return content


@asynccontextmanager
async def open_download_stream(
    key: str,
    bucket: str,
    *,
    redact_log_identifiers: bool = False,
) -> AsyncGenerator[tuple[StreamingBody, int | None]]:
    """Open a streaming download for an S3/MinIO object.

    This is safer for very large objects because it allows callers to
    consume the response body incrementally (e.g., write to disk or stream
    to an HTTP response) instead of reading the entire object into memory.

    Usage:
        async with open_download_stream(key, bucket) as (stream, content_length):
            async for chunk in stream.iter_chunks(chunk_size=...):
                ...

    Args:
        key: The S3 object key.
        bucket: Bucket name (required).
        redact_log_identifiers: Hide the key and bucket in logs and errors.

    Yields:
        Tuple of (streaming body, content_length).

    Raises:
        ClientError: If the download fails.
        StorageDownloadError: If a redacted download fails.
        FileNotFoundError: If the file doesn't exist.
    """
    log_key, log_bucket = _storage_log_identifiers(
        key,
        bucket,
        redact=redact_log_identifiers,
    )
    try:
        async with get_storage_client() as s3_client:
            response = await s3_client.get_object(Bucket=bucket, Key=key)
            body: StreamingBody = response["Body"]
            content_length: int | None = response.get("ContentLength")
            async with body:
                yield body, content_length
    except ClientError as e:
        error_code = _safe_storage_error_code(e.response.get("Error", {}).get("Code"))
        if error_code == "NoSuchKey":
            logger.warning(
                "File not found in storage",
                key=log_key,
                bucket=log_bucket,
            )
            if redact_log_identifiers:
                raise FileNotFoundError from None
            raise FileNotFoundError from e
        if redact_log_identifiers:
            logger.error(
                "Failed to open download stream",
                key=log_key,
                bucket=log_bucket,
                error_code=error_code,
                error_type=type(e).__name__,
            )
            raise StorageDownloadError(
                error_code=error_code,
                retryable=_is_retryable_download_client_error(e, error_code=error_code),
            ) from None
        logger.error(
            "Failed to open download stream",
            key=key,
            bucket=bucket,
            error=str(e),
        )
        raise
    except BotoCoreError as e:
        if not redact_log_identifiers:
            raise
        logger.error(
            "Failed to open download stream",
            key=log_key,
            bucket=log_bucket,
            error_code=None,
            error_type=type(e).__name__,
        )
        raise StorageDownloadError(
            error_code=None,
            retryable=_is_retryable_download_botocore_error(e),
        ) from None


async def download_file_to_path(
    *,
    key: str,
    bucket: str,
    output_path: Path,
    chunk_size: int = DEFAULT_DOWNLOAD_CHUNK_SIZE_BYTES,
    max_bytes: int | None = None,
    expected_sha256: str | None = None,
    ensure_capacity: Callable[[int], Awaitable[None]] | None = None,
    defer_cleanup: Callable[[Path], None] | None = None,
    redact_log_identifiers: bool = False,
) -> int:
    """Stream an S3/MinIO object to a local file.

    This avoids loading the full object into memory and is recommended for large
    blobs (e.g., tarballs).

    Args:
        key: The S3 object key.
        bucket: Bucket name (required).
        output_path: Local path to write to.
        chunk_size: Chunk size for streaming reads (default: 8MB).
        max_bytes: Optional guardrail; raise if the object exceeds this size.
        expected_sha256: Optional integrity check; raise if computed SHA-256 differs.
        ensure_capacity: Optional callback invoked before disk writes. When the
            server omits ContentLength, max_bytes is required and capacity is
            checked incrementally before each chunk is written.
        defer_cleanup: Optional callback retaining failed partial-file cleanup.
        redact_log_identifiers: Hide the key and bucket in logs and errors.

    Returns:
        Total bytes written.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_name(f"{output_path.name}.part")

    hasher = hashlib.sha256() if expected_sha256 is not None else None
    bytes_written = 0
    log_key, log_bucket = _storage_log_identifiers(
        key,
        bucket,
        redact=redact_log_identifiers,
    )

    try:
        async with open_download_stream(
            key=key,
            bucket=bucket,
            redact_log_identifiers=redact_log_identifiers,
        ) as (stream, content_length):
            if (
                max_bytes is not None
                and content_length is not None
                and content_length > max_bytes
            ):
                raise ValueError(
                    f"Refusing to download {log_bucket}/{log_key} to disk: "
                    f"ContentLength={content_length} exceeds max_bytes={max_bytes}"
                )

            download_limit = max_bytes
            grow_reservation_by_chunk = False
            if ensure_capacity is not None:
                reserved_bytes = content_length
                if reserved_bytes is None:
                    if max_bytes is None:
                        raise ValueError(
                            "Cannot reserve disk capacity for a download without "
                            f"ContentLength or max_bytes: {log_bucket}/{log_key}"
                        )
                    grow_reservation_by_chunk = True
                else:
                    await ensure_capacity(reserved_bytes)
                    download_limit = (
                        reserved_bytes
                        if download_limit is None
                        else min(download_limit, reserved_bytes)
                    )

            # Unbuffered writes keep prior chunks visible to capacity scans. Each
            # executor-backed write is rejoined before the file is closed or unlinked.
            with temp_path.open("wb", buffering=0) as output_file:
                async for chunk in stream.iter_chunks(chunk_size=chunk_size):
                    if not chunk:
                        continue
                    bytes_written += len(chunk)
                    if download_limit is not None and bytes_written > download_limit:
                        raise ValueError(
                            f"Refusing to download {log_bucket}/{log_key} to disk: "
                            f"bytes_written={bytes_written} exceeds "
                            f"max_bytes={download_limit}"
                        )
                    if grow_reservation_by_chunk and ensure_capacity is not None:
                        await ensure_capacity(len(chunk))
                    if hasher is not None:
                        hasher.update(chunk)
                    await run_blocking_rejoin_on_cancel(
                        functools.partial(output_file.write, chunk)
                    )

        if hasher is not None:
            actual_sha256 = hasher.hexdigest()
            if actual_sha256 != expected_sha256:
                raise ValueError(
                    f"Integrity check failed for {log_bucket}/{log_key}: "
                    f"expected {expected_sha256}, got {actual_sha256}"
                )

        os.replace(temp_path, output_path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except Exception as cleanup_error:
            if defer_cleanup is not None:
                defer_cleanup(temp_path)
            logger.warning(
                "Failed to cleanup partial download",
                temp_path=str(temp_path),
                error_type=type(cleanup_error).__name__,
            )
        raise

    logger.debug(
        "File streamed to disk successfully",
        key=log_key,
        bucket=log_bucket,
        output_path=str(output_path),
        size=bytes_written,
    )
    return bytes_written


async def delete_file(
    key: str,
    bucket: str,
    *,
    redact_log_identifiers: bool = False,
) -> None:
    """Delete a file from S3.

    Args:
        key: The S3 object key
        bucket: Bucket name (required).
        redact_log_identifiers: Hide the key, bucket, and provider message in
            logs and raised errors.

    Raises:
        ClientError: If an unredacted deletion fails.
        StorageDeleteError: If a redacted deletion fails.
    """

    log_key, log_bucket = _storage_log_identifiers(
        key,
        bucket,
        redact=redact_log_identifiers,
    )
    try:
        async with get_storage_client() as s3_client:
            await s3_client.delete_object(Bucket=bucket, Key=key)
            logger.info(
                "File deleted successfully",
                key=log_key,
                bucket=log_bucket,
            )
    except ClientError as e:
        if redact_log_identifiers:
            error_code = _safe_storage_error_code(
                e.response.get("Error", {}).get("Code")
            )
            logger.error(
                "Failed to delete file",
                key=log_key,
                bucket=log_bucket,
                error_code=error_code,
                error_type=type(e).__name__,
            )
            raise StorageDeleteError(error_code=error_code) from None
        logger.error(
            "Failed to delete file",
            key=key,
            bucket=bucket,
            error=str(e),
        )
        raise
    except BotoCoreError as e:
        if not redact_log_identifiers:
            raise
        logger.error(
            "Failed to delete file",
            key=log_key,
            bucket=log_bucket,
            error_code=None,
            error_type=type(e).__name__,
        )
        raise StorageDeleteError(error_code=None) from None


async def file_exists(
    key: str,
    bucket: str,
    *,
    redact_log_identifiers: bool = False,
) -> bool:
    """Check if a file exists in S3.

    Args:
        key: The S3 object key
        bucket: Bucket name (required)
        redact_log_identifiers: Hide the key, bucket, and provider prose in logs
            and raised errors.

    Returns:
        True if the file exists, False otherwise

    Raises:
        ClientError: If an unredacted metadata request fails.
        StorageMetadataError: If a redacted metadata request fails.
    """
    log_key, log_bucket = _storage_log_identifiers(
        key,
        bucket,
        redact=redact_log_identifiers,
    )
    try:
        async with get_storage_client() as s3_client:
            await s3_client.head_object(Bucket=bucket, Key=key)
            return True
    except ClientError as e:
        error_code = _safe_storage_error_code(e.response.get("Error", {}).get("Code"))
        if error_code == "404":
            return False
        if redact_log_identifiers:
            logger.error(
                "Failed to check file existence",
                key=log_key,
                bucket=log_bucket,
                error_code=error_code,
                error_type=type(e).__name__,
            )
            raise StorageMetadataError(error_code=error_code) from None
        raise
    except BotoCoreError as e:
        if not redact_log_identifiers:
            raise
        logger.error(
            "Failed to check file existence",
            key=log_key,
            bucket=log_bucket,
            error_code=None,
            error_type=type(e).__name__,
        )
        raise StorageMetadataError(error_code=None) from None


async def select_object_content(
    key: str,
    bucket: str,
    expression: str,
) -> bytes:
    """Execute S3 Select SQL query on a JSON object.

    Uses S3 Select to query JSON documents without downloading the entire object.
    Useful for extracting specific fields or array elements.

    Args:
        key: The S3 object key
        bucket: Bucket name
        expression: SQL expression (e.g., "SELECT s.items[0] FROM s3object s")

    Returns:
        Query result as JSON bytes

    Raises:
        ClientError: If the query fails
    """
    async with get_storage_client() as s3_client:
        try:
            response = await s3_client.select_object_content(
                Bucket=bucket,
                Key=key,
                ExpressionType="SQL",
                Expression=expression,
                InputSerialization={"JSON": {"Type": "DOCUMENT"}},
                OutputSerialization={"JSON": {}},
            )

            # Collect streaming response payload
            result_bytes = b""
            async for event in response["Payload"]:
                if records := event.get("Records"):
                    if payload := records.get("Payload"):
                        result_bytes += payload

            logger.debug(
                "S3 Select query executed",
                key=key,
                bucket=bucket,
                expression=expression,
                result_size=len(result_bytes),
            )
            return result_bytes
        except ClientError as e:
            logger.error(
                "S3 Select query failed",
                key=key,
                bucket=bucket,
                expression=expression,
                error=str(e),
            )
            raise
