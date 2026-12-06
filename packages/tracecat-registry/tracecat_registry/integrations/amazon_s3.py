"""S3 integration to download files and return contents as a string."""

import asyncio
import base64
import binascii
import re
from typing import TYPE_CHECKING, Annotated, Any

from tenacity import retry, stop_after_attempt, wait_exponential
from typing_extensions import Doc

if TYPE_CHECKING:
    from types_aiobotocore_s3.type_defs import (
        DeleteObjectOutputTypeDef,
        ListObjectsV2OutputTypeDef,
    )
else:
    ListObjectsV2OutputTypeDef = dict[str, Any]
    DeleteObjectOutputTypeDef = dict[str, Any]

from tracecat_registry import RegistrySecret, registry
from tracecat_registry.config import (
    TRACECAT__MAX_FILE_SIZE_BYTES,
    TRACECAT__S3_CONCURRENCY_LIMIT,
)
import tracecat_registry.integrations.aws_boto3 as aws_boto3

# Add this at the top with other constants
BUCKET_REGEX = re.compile(r"^[a-z0-9][a-z0-9.-]*[a-z0-9]$")

# Semaphore to limit concurrent S3 operations to prevent resource exhaustion
# This limits the number of concurrent S3 API calls
_s3_semaphore = asyncio.Semaphore(TRACECAT__S3_CONCURRENCY_LIMIT)

s3_secret = RegistrySecret(
    name="amazon_s3",
    optional_keys=[
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "AWS_ROLE_ARN",
        "AWS_ROLE_SESSION_NAME",
    ],
    optional=True,  # Might be Minio etc.
)
"""AWS credentials.

- name: `amazon_s3`
- optional_keys:
    Either:
        - `AWS_ROLE_ARN` (recommended; Tracecat assumes the role on the host)
        - `AWS_ROLE_SESSION_NAME` (optional audit session label)
    Or:
        - `AWS_ACCESS_KEY_ID`
        - `AWS_SECRET_ACCESS_KEY`
        - `AWS_SESSION_TOKEN` (optional)
    And:
        - `AWS_REGION`

Tracecat automatically supplies the workspace-scoped AWS External ID used for
cross-account AssumeRole requests and uses a default STS session name when
`AWS_ROLE_SESSION_NAME` is unset.
"""

_AWS_SERVICE_REGION_DOC = (
    "AWS service region to use for this request. Overrides the AWS_REGION secret "
    "for the service client."
)


@registry.register(
    default_title="Parse S3 URI",
    description="Parse an S3 URI into bucket name and object key.",
    display_group="Amazon S3",
    doc_url="https://docs.aws.amazon.com/boto3/latest/guide/s3-example-download-file.html",
    namespace="tools.amazon_s3",
    secrets=[s3_secret],
)
async def parse_uri(uri: str) -> tuple[str, str]:
    uri = str(uri).strip()
    if not uri.startswith("s3://"):
        raise ValueError("S3 URI must start with 's3://'")

    uri_path = uri.replace("s3://", "")
    uri_paths = uri_path.split("/")
    bucket = uri_paths.pop(0)
    key = "/".join(uri_paths)

    return bucket, key


@registry.register(
    default_title="Call S3 method",
    description="Instantiate a S3 client and call a S3 method.",
    display_group="Amazon S3",
    doc_url="https://docs.aws.amazon.com/boto3/latest/guide/s3-example-download-file.html",
    namespace="tools.amazon_s3",
    secrets=[s3_secret],
)
async def call_method(
    method_name: Annotated[str, Doc("S3 method name.")],
    params: Annotated[dict[str, Any], Doc("S3 method parameters.")],
    endpoint_url: Annotated[
        str | None,
        Doc("Endpoint URL for the AWS S3 service."),
    ] = None,
    region_name: Annotated[
        str | None,
        Doc(_AWS_SERVICE_REGION_DOC),
    ] = None,
    role_arn: aws_boto3.RoleArn = None,
    role_session_name: aws_boto3.RoleSessionName = None,
    external_id: aws_boto3.ExternalId = None,
    duration_seconds: aws_boto3.DurationSeconds = None,
) -> dict[str, Any]:
    session = await aws_boto3.get_session(
        region_name=region_name,
        role_arn=role_arn,
        role_session_name=role_session_name,
        external_id=external_id,
        duration_seconds=duration_seconds,
    )
    async with session.client("s3", endpoint_url=endpoint_url) as s3_client:  # type: ignore
        return await getattr(s3_client, method_name)(
            **aws_boto3.drop_none_params(s3_client, method_name, params)
        )


@registry.register(
    default_title="Get S3 object",
    description="Download an object from S3 and return its body as a string.",
    display_group="Amazon S3",
    doc_url="https://docs.aws.amazon.com/boto3/latest/reference/services/s3.html#S3.Client.get_object",
    namespace="tools.amazon_s3",
    secrets=[s3_secret],
)
async def get_object(
    bucket: Annotated[str, Doc("S3 bucket name.")],
    key: Annotated[str, Doc("S3 object key.")],
    endpoint_url: Annotated[
        str | None,
        Doc("Endpoint URL for the AWS S3 service."),
    ] = None,
    region_name: Annotated[
        str | None,
        Doc(_AWS_SERVICE_REGION_DOC),
    ] = None,
    role_arn: aws_boto3.RoleArn = None,
    role_session_name: aws_boto3.RoleSessionName = None,
    external_id: aws_boto3.ExternalId = None,
    duration_seconds: aws_boto3.DurationSeconds = None,
) -> str:
    session = await aws_boto3.get_session(
        region_name=region_name,
        role_arn=role_arn,
        role_session_name=role_session_name,
        external_id=external_id,
        duration_seconds=duration_seconds,
    )
    async with session.client("s3", endpoint_url=endpoint_url) as s3_client:  # type: ignore
        obj = await s3_client.get_object(Bucket=bucket, Key=key)
        body = await obj["Body"].read()
        # Defensively handle different types of bodies
        if isinstance(body, bytes):
            return body.decode("utf-8")
        else:
            raise ValueError(f"Unexpected body type. Expected bytes, got {type(body)}")


@registry.register(
    default_title="List S3 objects",
    description="List objects in an S3 bucket.",
    display_group="Amazon S3",
    doc_url="https://docs.aws.amazon.com/boto3/latest/reference/services/s3.html#S3.Client.list_objects_v2",
    namespace="tools.amazon_s3",
    secrets=[s3_secret],
)
async def list_objects(
    bucket: Annotated[str, Doc("S3 bucket name.")],
    prefix: Annotated[str | None, Doc("S3 object key prefix.")] = None,
    limit: Annotated[
        int,
        Doc(
            "Maximum number of objects to return in this page. S3 returns at most 1,000."
        ),
    ] = 1000,
    endpoint_url: Annotated[
        str | None,
        Doc("Endpoint URL for the AWS S3 service."),
    ] = None,
    region_name: Annotated[
        str | None,
        Doc(_AWS_SERVICE_REGION_DOC),
    ] = None,
    role_arn: aws_boto3.RoleArn = None,
    role_session_name: aws_boto3.RoleSessionName = None,
    external_id: aws_boto3.ExternalId = None,
    duration_seconds: aws_boto3.DurationSeconds = None,
    continuation_token: Annotated[
        str | None,
        Doc(
            "`NextContinuationToken` from a previous response whose `IsTruncated` "
            "is true. Pass it to fetch the next page."
        ),
    ] = None,
) -> ListObjectsV2OutputTypeDef:
    session = await aws_boto3.get_session(
        region_name=region_name,
        role_arn=role_arn,
        role_session_name=role_session_name,
        external_id=external_id,
        duration_seconds=duration_seconds,
    )
    async with session.client("s3", endpoint_url=endpoint_url) as s3_client:  # type: ignore
        params: dict[str, Any] = {"Bucket": bucket, "MaxKeys": limit}
        if prefix:
            params["Prefix"] = prefix
        if continuation_token:
            params["ContinuationToken"] = continuation_token
        response = await s3_client.list_objects_v2(**params)
    return response


@registry.register(
    default_title="Copy S3 objects",
    description="Copy S3 objects from one bucket to another.",
    display_group="Amazon S3",
    doc_url="https://docs.aws.amazon.com/boto3/latest/reference/services/s3.html#S3.Client.copy_object",
    namespace="tools.amazon_s3",
    secrets=[s3_secret],
)
async def copy_objects(
    src_bucket: Annotated[str, Doc("Source S3 bucket name.")],
    dst_bucket: Annotated[str, Doc("Destination S3 bucket name.")],
    prefix: Annotated[
        str,
        Doc(
            "Prefix to filter objects (e.g., 'manuals_' for keys starting with 'manuals_')."
        ),
    ],
    endpoint_url: Annotated[
        str | None,
        Doc("Endpoint URL for the AWS S3 service."),
    ] = None,
    region_name: Annotated[
        str | None,
        Doc(_AWS_SERVICE_REGION_DOC),
    ] = None,
    role_arn: aws_boto3.RoleArn = None,
    role_session_name: aws_boto3.RoleSessionName = None,
    external_id: aws_boto3.ExternalId = None,
    duration_seconds: aws_boto3.DurationSeconds = None,
) -> list[dict[str, Any]]:
    """Copy S3 objects from one bucket to another.

    Lists objects in source bucket with the given prefix and copies them to
    the destination bucket, keeping the same S3 keys. Returns a list of copy operation results from S3.

    Returns:
        A list of copy operation results from S3.
    """
    session = await aws_boto3.get_session(
        region_name=region_name,
        role_arn=role_arn,
        role_session_name=role_session_name,
        external_id=external_id,
        duration_seconds=duration_seconds,
    )
    results = []

    async with session.client("s3", endpoint_url=endpoint_url) as s3_client:
        # ListObjectsV2 returns at most 1,000 keys per call, so follow every page.
        paginator = s3_client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(Bucket=src_bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj.get("Key")
                if not key:
                    continue

                try:
                    copy_source = f"{src_bucket}/{key}"
                    copy_response = await s3_client.copy_object(
                        CopySource=copy_source, Bucket=dst_bucket, Key=key
                    )
                    # Create a new dict with response data plus metadata
                    result = {
                        **copy_response,
                        "Key": key,
                        "SourceBucket": src_bucket,
                        "DestinationBucket": dst_bucket,
                    }
                    results.append(result)
                except Exception as e:
                    # Include failed operations in results with error info
                    results.append(
                        {
                            "Key": key,
                            "SourceBucket": src_bucket,
                            "DestinationBucket": dst_bucket,
                            "Error": str(e),
                            "Success": False,
                        }
                    )

    return results


@registry.register(
    default_title="Get S3 objects",
    description="Download multiple S3 objects and return their bodies as strings.",
    display_group="Amazon S3",
    doc_url="https://docs.aws.amazon.com/boto3/latest/reference/services/s3.html#S3.Client.get_object",
    namespace="tools.amazon_s3",
    secrets=[s3_secret],
)
async def get_objects(
    bucket: Annotated[str, Doc("S3 bucket name.")],
    keys: Annotated[list[str], Doc("S3 object keys.")],
    endpoint_url: Annotated[
        str | None,
        Doc("Endpoint URL for the AWS S3 service."),
    ] = None,
    region_name: Annotated[
        str | None,
        Doc(_AWS_SERVICE_REGION_DOC),
    ] = None,
    role_arn: aws_boto3.RoleArn = None,
    role_session_name: aws_boto3.RoleSessionName = None,
    external_id: aws_boto3.ExternalId = None,
    duration_seconds: aws_boto3.DurationSeconds = None,
) -> list[str]:
    # To prevent Amazon S3 rate limits and resource exhaustion
    @retry(
        stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=4, max=10)
    )
    async def get_object_fn(key: str) -> str:
        # Use semaphore to limit concurrent S3 operations
        async with _s3_semaphore:
            return await get_object(
                bucket,
                key,
                endpoint_url=endpoint_url,
                region_name=region_name,
                role_arn=role_arn,
                role_session_name=role_session_name,
                external_id=external_id,
                duration_seconds=duration_seconds,
            )

    return await asyncio.gather(*[get_object_fn(key) for key in keys])


@registry.register(
    default_title="Put S3 object",
    description="Put an object to S3.",
    display_group="Amazon S3",
    doc_url="https://docs.aws.amazon.com/boto3/latest/reference/services/s3.html#S3.Client.put_object",
    namespace="tools.amazon_s3",
    secrets=[s3_secret],
)
async def put_object(
    bucket: Annotated[str, Doc("S3 bucket name.")],
    key: Annotated[str, Doc("S3 object key.")],
    file_data: Annotated[str, Doc("Base64 encoded content of the file to upload.")],
    endpoint_url: Annotated[
        str | None,
        Doc("Endpoint URL for the AWS S3 service."),
    ] = None,
    region_name: Annotated[
        str | None,
        Doc(_AWS_SERVICE_REGION_DOC),
    ] = None,
    role_arn: aws_boto3.RoleArn = None,
    role_session_name: aws_boto3.RoleSessionName = None,
    external_id: aws_boto3.ExternalId = None,
    duration_seconds: aws_boto3.DurationSeconds = None,
) -> None:
    """Uploads an object to S3. The object key is validated and content decoded.

    Args:
        bucket: S3 bucket name.
        key: S3 object key. Will be validated for null bytes.
        file_data: Base64 encoded string of the file content.
    Raises:
        ValueError: If key is invalid, file_data is not valid base64, or file exceeds size limit.
    """
    if not key or "\x00" in key:
        raise ValueError(
            f"Invalid S3 object key '{key}': cannot be empty or contain null bytes."
        )

    try:
        content_bytes = base64.b64decode(file_data, validate=True)
    except binascii.Error as e:
        raise ValueError(f"Invalid base64 data for S3 object '{key}': {str(e)}") from e

    if len(content_bytes) > TRACECAT__MAX_FILE_SIZE_BYTES:
        raise ValueError(
            f"S3 object '{key}' exceeds maximum size limit of "
            f"{TRACECAT__MAX_FILE_SIZE_BYTES // 1024 // 1024}MB."
        )

    session = await aws_boto3.get_session(
        region_name=region_name,
        role_arn=role_arn,
        role_session_name=role_session_name,
        external_id=external_id,
        duration_seconds=duration_seconds,
    )
    async with session.client("s3", endpoint_url=endpoint_url) as s3_client:  # type: ignore
        await s3_client.put_object(Bucket=bucket, Key=key, Body=content_bytes)


@registry.register(
    default_title="Delete S3 object",
    description="Delete an object from S3.",
    display_group="Amazon S3",
    doc_url="https://docs.aws.amazon.com/boto3/latest/reference/services/s3.html#S3.Client.delete_object",
    namespace="tools.amazon_s3",
    secrets=[s3_secret],
)
async def delete_object(
    bucket: Annotated[str, Doc("S3 bucket name.")],
    key: Annotated[str, Doc("S3 object key.")],
    endpoint_url: Annotated[
        str | None,
        Doc("Endpoint URL for the AWS S3 service."),
    ] = None,
    region_name: Annotated[
        str | None,
        Doc(_AWS_SERVICE_REGION_DOC),
    ] = None,
    role_arn: aws_boto3.RoleArn = None,
    role_session_name: aws_boto3.RoleSessionName = None,
    external_id: aws_boto3.ExternalId = None,
    duration_seconds: aws_boto3.DurationSeconds = None,
) -> DeleteObjectOutputTypeDef:
    session = await aws_boto3.get_session(
        region_name=region_name,
        role_arn=role_arn,
        role_session_name=role_session_name,
        external_id=external_id,
        duration_seconds=duration_seconds,
    )
    async with session.client("s3", endpoint_url=endpoint_url) as s3_client:  # type: ignore
        response = await s3_client.delete_object(Bucket=bucket, Key=key)
    return response
