import pytest

from tracecat.api.app import app, check_health


@pytest.mark.anyio
async def test_check_health_returns_ok() -> None:
    health = await check_health()

    assert health.status == "ok"


def test_openapi_includes_health_not_ready() -> None:
    app.openapi_schema = None

    paths = app.openapi()["paths"]

    assert "/health" in paths
    assert "/ready" not in paths


def test_openapi_groups_paths_by_tag_alphabetically() -> None:
    app.openapi_schema = None

    first_tags = [
        operation["tags"][0]
        for path_item in app.openapi()["paths"].values()
        for operation in path_item.values()
        if isinstance(operation, dict) and operation.get("tags")
    ]
    tag_groups = list(dict.fromkeys(first_tags))

    assert tag_groups == sorted(tag_groups)
