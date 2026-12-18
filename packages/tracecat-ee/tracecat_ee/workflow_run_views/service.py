"""Saved views of the workflow runs list."""

from tracecat.db.models import WorkflowRunView, WorkflowRunViewPin
from tracecat.workflow.executions.view_schemas import (
    WorkflowRunViewOrder,
    WorkflowRunViewQuery,
)
from tracecat_ee.views.service import SavedViewsService


class WorkflowRunViewsService(
    SavedViewsService[WorkflowRunViewQuery, WorkflowRunViewOrder]
):
    """Saved run views. Sharing one with the workspace needs workflow:update."""

    service_name = "workflow_run_views"
    view_model = WorkflowRunView
    pin_model = WorkflowRunViewPin
    query_model = WorkflowRunViewQuery
    shared_view_scope = "workflow:update"
    default_view_setting_key = "default_run_view_id"
