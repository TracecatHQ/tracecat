from typing import Annotated, Any

from typing_extensions import Doc

from tracecat_registry import ctx, registry


@registry.register(
    default_title="Send notification",
    display_group="Notifications",
    description=(
        "Send an in-app notification to workspace members. Set either user_ids "
        "or to_workspace. The user or service account the run acts as needs "
        "workspace:read, and notification:broadcast to send to the whole "
        "workspace. Links must be Tracecat page paths under /workspaces/ or "
        "/organization/."
    ),
    namespace="core.notifications",
)
async def send(
    title: Annotated[str, Doc("Short title shown in the inbox, up to 255 characters.")],
    body: Annotated[
        str | None, Doc("Optional longer text, up to 2,000 characters.")
    ] = None,
    link: Annotated[
        str | None,
        Doc(
            "Optional Tracecat page path that the notification opens, under "
            "/workspaces/ or /organization/, such as "
            "/workspaces/{workspace_id}/cases/{case_id}. Links to other sites "
            "are rejected; put them in the body instead."
        ),
    ] = None,
    user_ids: Annotated[
        list[str] | None,
        Doc("IDs of the workspace members to notify."),
    ] = None,
    to_workspace: Annotated[
        bool,
        Doc("Notify every member of the workspace instead of user_ids."),
    ] = False,
) -> dict[str, Any]:
    return await ctx.notifications.aio.send_message(
        title=title,
        body=body,
        link=link,
        user_ids=user_ids,
        to_workspace=to_workspace,
    )
