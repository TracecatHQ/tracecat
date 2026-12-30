"""Where case attachment files are stored."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tracecat.db.models import File


def attachment_storage_key(file: File) -> str:
    """Storage key of a case attachment file in the attachments bucket."""
    if file.uses_workspace_path:
        return f"attachments/{file.workspace_id}/{file.id}"
    # Older files share one object per content hash across workspaces.
    return f"attachments/{file.sha256}"
