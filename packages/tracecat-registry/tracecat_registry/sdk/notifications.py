"""Notifications SDK client for Tracecat API."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tracecat_registry.sdk.client import TracecatClient


class NotificationsClient:
    """Client for sending in-app notifications."""

    def __init__(self, client: TracecatClient) -> None:
        self._client = client

    async def send_message(
        self,
        *,
        title: str,
        body: str | None = None,
        link: str | None = None,
        user_ids: list[str] | None = None,
        to_workspace: bool = False,
    ) -> dict[str, Any]:
        """Queue a message for named members, or for every workspace member.

        Args:
            title: Short title shown in the inbox.
            body: Optional longer text.
            link: Optional Tracecat page path under ``/workspaces/`` or
                ``/organization/``.
            user_ids: Recipients. Each must be a member of the workspace.
            to_workspace: Send to every member instead of ``user_ids``.

        Returns:
            ``{"status": "queued"}``.
        """
        payload: dict[str, Any] = {
            "title": title,
            "user_ids": user_ids or [],
            "to_workspace": to_workspace,
        }
        if body is not None:
            payload["body"] = body
        if link is not None:
            payload["link"] = link
        return await self._client.post("/notifications", json=payload)
