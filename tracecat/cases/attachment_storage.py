"""Where case attachment files are stored."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tracecat.db.locks import derive_lock_key_from_parts

if TYPE_CHECKING:
    from tracecat.db.models import File


def attachment_storage_key(file: File) -> str:
    """Storage key of a case attachment file in the attachments bucket."""
    if file.uses_workspace_path:
        return f"attachments/{file.workspace_id}/{file.id}"
    # Older files share one object per content hash across workspaces.
    return f"attachments/{file.sha256}"


def blob_lock_key(sha256: str) -> int:
    """Lock on one stored object: writers hold it shared, deletes exclusive."""
    return derive_lock_key_from_parts("tracecat.case_attachment.blob", sha256)


def blob_import_lock_key(sha256: str) -> int:
    """Coarse lock for case imports, which hold one per hash prefix until commit."""
    return derive_lock_key_from_parts(
        "tracecat.case_attachment.blob_import", sha256[:2]
    )
