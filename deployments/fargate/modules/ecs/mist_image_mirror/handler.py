"""Copy the mist images from Tracecat's private ECR registry into this deployment's ECR.

Terraform passes the source and destination repository paths in the event.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from collections.abc import Iterator
from typing import Any, BinaryIO

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

INDEX_MEDIA_TYPES = frozenset(
    {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    }
)
ACCEPTED_MEDIA_TYPES = sorted(
    INDEX_MEDIA_TYPES
    | {
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }
)
# ECR requires parts of at least 5 MiB (except the last) and at most 20 MiB.
PART_SIZE = 10 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 120
SOURCE_CREDENTIAL_KEYS = ("aws_access_key_id", "aws_secret_access_key")


def error_code(error: ClientError) -> str:
    return error.response.get("Error", {}).get("Code", "")


def iter_parts(stream: BinaryIO, part_size: int = PART_SIZE) -> Iterator[bytes]:
    """Yield part_size chunks from stream; only the last one may be shorter."""
    buffer = bytearray()
    while chunk := stream.read(part_size - len(buffer)):
        buffer += chunk
        if len(buffer) == part_size:
            yield bytes(buffer)
            buffer.clear()
    if buffer:
        yield bytes(buffer)


class MistImageMirror:
    def __init__(self, source: Any, source_registry_id: str, destination: Any):
        self.source = source
        self.source_registry_id = source_registry_id
        self.destination = destination

    def mirror(self, source_repo: str, destination_repo: str, tag: str) -> None:
        """Copy source_repo:tag to destination_repo:tag with the same digest."""
        image = self._source_image(source_repo, {"imageTag": tag})
        try:
            self._copy_manifest(source_repo, destination_repo, image, tag)
        except ClientError as e:
            if error_code(e) == "ImageTagAlreadyExistsException":
                raise RuntimeError(
                    f"{destination_repo}:{tag} already holds a different image than "
                    f"{source_repo}:{tag}; tags are immutable"
                ) from e
            raise
        logger.info(
            "Mirrored mist image %s:%s to %s", source_repo, tag, destination_repo
        )

    def _source_image(self, repo: str, image_id: dict[str, str]) -> dict[str, Any]:
        response = self.source.batch_get_image(
            registryId=self.source_registry_id,
            repositoryName=repo,
            imageIds=[image_id],
            acceptedMediaTypes=ACCEPTED_MEDIA_TYPES,
        )
        if not response["images"]:
            raise LookupError(
                f"mist source image {repo} {image_id} not found: {response.get('failures')}"
            )
        return response["images"][0]

    def _copy_manifest(
        self,
        source_repo: str,
        destination_repo: str,
        image: dict[str, Any],
        tag: str | None,
    ) -> None:
        manifest = json.loads(image["imageManifest"])
        # The API documents imageManifestMediaType as optional.
        media_type = image.get("imageManifestMediaType") or manifest["mediaType"]
        if media_type in INDEX_MEDIA_TYPES:
            # Children must exist before the index that references them.
            for child in manifest["manifests"]:
                child_image = self._source_image(
                    source_repo, {"imageDigest": child["digest"]}
                )
                self._copy_manifest(source_repo, destination_repo, child_image, None)
        else:
            blobs = [manifest["config"]["digest"]]
            blobs += [layer["digest"] for layer in manifest["layers"]]
            self._copy_blobs(source_repo, destination_repo, blobs)
        # Raw manifest bytes keep the digest identical to the source.
        params: dict[str, Any] = {
            "repositoryName": destination_repo,
            "imageManifest": image["imageManifest"],
            "imageManifestMediaType": media_type,
            "imageDigest": image["imageId"]["imageDigest"],
        }
        if tag is not None:
            params["imageTag"] = tag
        try:
            self.destination.put_image(**params)
        except ClientError as e:
            if error_code(e) != "ImageAlreadyExistsException":
                raise

    def _copy_blobs(
        self, source_repo: str, destination_repo: str, digests: list[str]
    ) -> None:
        response = self.destination.batch_check_layer_availability(
            repositoryName=destination_repo, layerDigests=list(dict.fromkeys(digests))
        )
        missing = [
            layer["layerDigest"]
            for layer in response["layers"]
            if layer["layerAvailability"] != "AVAILABLE"
        ]
        missing += [failure["layerDigest"] for failure in response["failures"]]
        for digest in missing:
            self._copy_blob(source_repo, destination_repo, digest)

    def _copy_blob(self, source_repo: str, destination_repo: str, digest: str) -> None:
        url = self.source.get_download_url_for_layer(
            registryId=self.source_registry_id,
            repositoryName=source_repo,
            layerDigest=digest,
        )["downloadUrl"]
        upload_id = self.destination.initiate_layer_upload(
            repositoryName=destination_repo
        )["uploadId"]
        offset = 0
        with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            for part in iter_parts(response):
                self.destination.upload_layer_part(
                    repositoryName=destination_repo,
                    uploadId=upload_id,
                    partFirstByte=offset,
                    partLastByte=offset + len(part) - 1,
                    layerPartBlob=part,
                )
                offset += len(part)
        try:
            # ECR verifies the uploaded bytes against the digest.
            self.destination.complete_layer_upload(
                repositoryName=destination_repo,
                uploadId=upload_id,
                layerDigests=[digest],
            )
        except ClientError as e:
            if error_code(e) != "LayerAlreadyExistsException":
                raise
        logger.info("Copied %s (%d bytes) to %s", digest, offset, destination_repo)


def parse_source_credentials(
    secret_string: str | None, secret_arn: str
) -> dict[str, str]:
    """Return the source access key pair; errors name keys, never values."""
    shape = ", ".join(f'"{key}": "..."' for key in SOURCE_CREDENTIAL_KEYS)
    expected = f"Secret {secret_arn} must be a JSON object {{{shape}}}"
    if secret_string is None:
        raise ValueError(f"{expected}; it has no SecretString")
    try:
        credentials = json.loads(secret_string)
    except json.JSONDecodeError:
        raise ValueError(f"{expected}; its SecretString is not JSON") from None
    if not isinstance(credentials, dict):
        raise ValueError(f"{expected}; its SecretString is not a JSON object")
    invalid = [
        key
        for key in SOURCE_CREDENTIAL_KEYS
        if not isinstance(credentials.get(key), str) or not credentials[key]
    ]
    if invalid:
        raise ValueError(f"{expected}; missing or empty keys: {', '.join(invalid)}")
    return {key: credentials[key] for key in SOURCE_CREDENTIAL_KEYS}


def handler(event: dict[str, Any], context: Any) -> dict[str, str]:
    version = event["version"]
    # Terraform validates the host as <account>.dkr.ecr.<region>.<suffix>.
    registry_id, _, _, region = event["source_registry"].split(".")[:4]
    secret_arn = event["source_credentials_secret_arn"]
    secret = boto3.client("secretsmanager").get_secret_value(SecretId=secret_arn)
    credentials = parse_source_credentials(secret.get("SecretString"), secret_arn)
    source = boto3.client(
        "ecr",
        region_name=region,
        aws_access_key_id=credentials["aws_access_key_id"],
        aws_secret_access_key=credentials["aws_secret_access_key"],
    )
    mirror = MistImageMirror(source, registry_id, boto3.client("ecr"))
    for image in event["images"]:
        mirror.mirror(image["source"], image["destination"], version)
    return {"tag": version}
