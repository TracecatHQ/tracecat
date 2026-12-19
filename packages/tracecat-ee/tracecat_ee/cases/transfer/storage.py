"""Object storage keys for case bundles; callers never accept keys from users."""

from __future__ import annotations

import uuid

from tracecat import config

EXPORT_FILE_NAME = "cases-export.zip"


def transfer_bucket() -> str:
    """Private bucket that holds export bundles and import uploads."""
    return config.TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW


def export_key(workspace_id: uuid.UUID, job_id: uuid.UUID) -> str:
    """Key of the bundle an export job writes."""
    return f"case-transfer/{workspace_id}/exports/{job_id}/{EXPORT_FILE_NAME}"


def upload_key(workspace_id: uuid.UUID, upload_id: uuid.UUID) -> str:
    """Key of a bundle uploaded for import."""
    return f"case-transfer/{workspace_id}/uploads/{upload_id}.zip"
