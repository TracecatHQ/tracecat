"""Publish scenario telemetry where ``core.duckdb.execute_sql`` can read it."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Self

import boto3
import orjson
from botocore.exceptions import ClientError

from .scenarios import DATA_DIR, TELEMETRY_DIR, SeedScenario

DEFAULT_BUCKET = "tracecat-triage-seed"
DEFAULT_PREFIX = "nano-bench"
DATASET_PREFIXES: tuple[str, ...] = (DEFAULT_PREFIX, "socbench", "lookalike")
"""Every dataset folder in the bucket; all stay publicly readable."""
DEFAULT_UPLOAD_ENDPOINT = "http://localhost:9000"
DEFAULT_READ_ENDPOINT = "http://minio:9000"


@dataclass(frozen=True, slots=True)
class TelemetryStore:
    upload_endpoint: str
    read_endpoint: str
    bucket: str
    prefix: str
    access_key: str
    secret_key: str

    @classmethod
    def from_env(cls, prefix: str = DEFAULT_PREFIX) -> Self:
        access_key = os.environ.get("MINIO_ROOT_USER")
        secret_key = os.environ.get("MINIO_ROOT_PASSWORD")
        if not access_key or not secret_key:
            raise RuntimeError(
                "MINIO_ROOT_USER and MINIO_ROOT_PASSWORD must be set "
                "(source the dev stack's .env)."
            )
        return cls(
            upload_endpoint=os.environ.get("TRACECAT__SEED_S3_UPLOAD_ENDPOINT")
            or DEFAULT_UPLOAD_ENDPOINT,
            read_endpoint=os.environ.get("TRACECAT__SEED_S3_READ_ENDPOINT")
            or DEFAULT_READ_ENDPOINT,
            bucket=os.environ.get("TRACECAT__SEED_S3_BUCKET") or DEFAULT_BUCKET,
            prefix=prefix,
            access_key=access_key,
            secret_key=secret_key,
        )

    @property
    def base_url(self) -> str:
        """Base URL the DuckDB action reads from, without credentials."""
        return f"{self.read_endpoint.rstrip('/')}/{self.bucket}/{self.prefix}"


def _public_read_policy(bucket: str, prefixes: list[str]) -> str:
    statement = {
        "Effect": "Allow",
        "Principal": {"AWS": ["*"]},
        "Action": ["s3:GetObject"],
        "Resource": [f"arn:aws:s3:::{bucket}/{prefix}/*" for prefix in prefixes],
    }
    return orjson.dumps({"Version": "2012-10-17", "Statement": [statement]}).decode()


def upload_telemetry(
    store: TelemetryStore,
    scenarios: list[SeedScenario],
    data_dir: Path = DATA_DIR,
) -> int:
    """Upload each scenario's Parquet tables. Overwrites, so re-runs are safe.

    Only the telemetry directory is read: the answer key never leaves disk.
    """
    s3 = boto3.client(
        "s3",
        endpoint_url=store.upload_endpoint,
        aws_access_key_id=store.access_key,
        aws_secret_access_key=store.secret_key,
        region_name="us-east-1",
    )
    try:
        s3.head_bucket(Bucket=store.bucket)
    except ClientError:
        s3.create_bucket(Bucket=store.bucket)
    # One bucket policy covers every dataset: a policy for this prefix alone
    # would make the datasets seeded before it unreadable.
    s3.put_bucket_policy(
        Bucket=store.bucket,
        Policy=_public_read_policy(store.bucket, list(DATASET_PREFIXES)),
    )
    uploaded = 0
    for scenario in scenarios:
        for table in scenario.tables:
            name = f"{table}.parquet"
            s3.upload_file(
                str(data_dir / TELEMETRY_DIR / scenario.key / name),
                store.bucket,
                f"{store.prefix}/{scenario.key}/{name}",
            )
            uploaded += 1
    return uploaded
