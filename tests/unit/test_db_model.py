"""Unit tests for tracecat.db.models._to_dict function.

Tests the _to_dict helper function that converts RecordModel instances to dictionaries,
ensuring it properly excludes ignored fields and unset values.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import (
    Workspace,
    WorkspaceVariable,
    _to_dict,
)

pytestmark = pytest.mark.usefixtures("db")


@pytest.mark.anyio
class TestToDict:
    """Test the _to_dict function with various RecordModel instances."""

    async def test_to_dict_basic_fields(
        self, session: AsyncSession, svc_workspace: Workspace
    ) -> None:
        """Test _to_dict returns basic fields and excludes ignored fields."""
        # Create a WorkspaceVariable instance
        var = WorkspaceVariable(
            workspace_id=svc_workspace.id,
            name="test_var",
            description="Test variable",
            values={"key": "value"},
            environment="default",
        )
        session.add(var)
        await session.flush()

        result = _to_dict(var)

        # Should include these fields
        assert "id" in result
        assert "workspace_id" in result
        assert "name" in result
        assert "description" in result
        assert "values" in result
        assert "environment" in result
        assert "created_at" in result
        assert "updated_at" in result

        # Should exclude surrogate_id (in __pydantic_ignore_fields__)
        assert "surrogate_id" not in result

        # Verify values
        assert result["name"] == "test_var"
        assert result["description"] == "Test variable"
        assert result["values"] == {"key": "value"}
        assert result["environment"] == "default"
        assert result["workspace_id"] == svc_workspace.id
