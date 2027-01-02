"""Reuse the HTTP test clients and roles of the API tests."""

from collections.abc import Generator

import pytest
from _pytest.fixtures import FixtureRequest
from fastapi.testclient import TestClient

from tests.unit.api.conftest import (
    _test_client,
    action_gateway_client,
    test_admin_role,
)
from tracecat.api.app import app as api_app

__all__ = ["action_gateway_client", "client", "test_admin_role"]


@pytest.fixture
def client(request: FixtureRequest) -> Generator[TestClient, None, None]:
    """Test client for the public API app.

    Another test in the same worker may already have started the app, so its
    middleware stack is reset to let the test-role middleware be added.
    """
    api_app.middleware_stack = None
    yield from _test_client(api_app, request)
