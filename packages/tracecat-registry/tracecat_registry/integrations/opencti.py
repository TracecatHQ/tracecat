"""Generic interface for the OpenCTI GraphQL API."""

from typing import Annotated, Any

import httpx
from pydantic import Field

from tracecat_registry import RegistrySecret, registry, secrets

opencti_secret = RegistrySecret(name="opencti", keys=["OPENCTI_API_TOKEN"])
"""OpenCTI API token.

- name: `opencti`
- keys:
    - `OPENCTI_API_TOKEN`
"""


class OpenCTIGraphQLError(Exception):
    """Raised when the OpenCTI GraphQL API returns errors in the response body."""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        messages = "; ".join(str(error.get("message", error)) for error in errors)
        super().__init__(f"OpenCTI GraphQL API returned errors: {messages}")


@registry.register(
    default_title="Call GraphQL API",
    description="Run a GraphQL query or mutation against the OpenCTI GraphQL API.",
    display_group="OpenCTI",
    doc_url="https://github.com/OpenCTI-Platform/opencti/blob/master/docs/docs/reference/api.md",
    namespace="tools.opencti",
    secrets=[opencti_secret],
)
async def call_graphql(
    base_url: Annotated[
        str,
        Field(
            ...,
            description=(
                "OpenCTI platform URL, including the base path if any "
                "(e.g. https://opencti.example.com). `/graphql` is appended."
            ),
        ),
    ],
    query: Annotated[
        str,
        Field(..., description="GraphQL query or mutation document."),
    ],
    variables: Annotated[
        dict[str, Any] | None,
        Field(..., description="Variables to bind to the GraphQL document."),
    ] = None,
    operation_name: Annotated[
        str | None,
        Field(
            ...,
            description="Operation to run when the document defines several.",
        ),
    ] = None,
) -> dict[str, Any]:
    """Return the GraphQL response body (`data` and any `extensions`).

    Variables are forwarded untouched, including `None` values, as pycti does.
    GraphQL reports failures with HTTP 200 and an `errors` array, so the wrapper
    raises when `errors` is present, matching `OpenCTIApiClient.query` in pycti.
    """
    token = secrets.get("OPENCTI_API_TOKEN")
    payload: dict[str, Any] = {"query": query, "variables": variables or {}}
    if operation_name:
        payload["operationName"] = operation_name
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{base_url.rstrip('/')}/graphql",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            json=payload,
        )
        response.raise_for_status()
    body = response.json()
    if errors := body.get("errors"):
        raise OpenCTIGraphQLError(errors)
    return body
