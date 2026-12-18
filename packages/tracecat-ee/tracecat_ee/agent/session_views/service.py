"""Saved views of the agent sessions list."""

from tracecat.agent.session.view_schemas import (
    AgentSessionViewOrder,
    AgentSessionViewQuery,
)
from tracecat.db.models import AgentSessionView, AgentSessionViewPin
from tracecat_ee.views.service import SavedViewsService


class AgentSessionViewsService(
    SavedViewsService[AgentSessionViewQuery, AgentSessionViewOrder]
):
    """Saved session views. Sharing one with the workspace needs agent:update."""

    service_name = "agent_session_views"
    view_model = AgentSessionView
    pin_model = AgentSessionViewPin
    query_model = AgentSessionViewQuery
    shared_view_scope = "agent:update"
    default_view_setting_key = "default_session_view_id"
