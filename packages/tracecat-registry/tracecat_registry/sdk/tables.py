"""Tables SDK client for Tracecat API."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import quote

from tracecat_registry import types
from tracecat_registry.sdk.types import UNSET, Unset, is_set

if TYPE_CHECKING:
    from tracecat_registry.sdk.client import TracecatClient


class TablesClient:
    """Client for Tables API operations."""

    def __init__(self, client: TracecatClient) -> None:
        self._client = client

    async def aggregate_rows(
        self, table_name: str, spec: dict[str, Any]
    ) -> types.AggregateResponse:
        """Aggregate table rows using the server's JSON query specification.

        Args:
            table_name: Name of the workspace table.
            spec: Plain JSON filters, grouping, calculations, and result options.
                The server owns validation; its recursive models cannot be
                imported or mirrored by the standalone registry package.

        Returns:
            Flat groups and whether additional groups were omitted.

        Raises:
            ValueError: If the table name is not a single identifier.
        """
        # Legacy metadata names may contain punctuation or Unicode. Reject URL
        # routing syntax, not names that fail today's table-creation rules.
        if (
            not table_name
            or table_name in {".", ".."}
            or any(
                char in "/\\%?#" or ord(char) < 32 or ord(char) == 127
                for char in table_name
            )
        ):
            raise ValueError("Table name must be a single URL path segment")
        encoded_name = quote(table_name, safe="")
        return await self._client.post(f"/tables/{encoded_name}/aggregate", json=spec)

    async def search(
        self,
        table: str,
        query: str,
        *,
        limit: int = 10,
        cursor: str | None = None,
        allow_partial: bool = False,
    ) -> types.SemanticSearchPage:
        """Search selected text by meaning, returning bounded row excerpts."""
        if (
            not table
            or table in {".", ".."}
            or any(
                char in "/\\%?#" or ord(char) < 32 or ord(char) == 127 for char in table
            )
        ):
            raise ValueError("Table name must be a single URL path segment")
        return await self._client.post(
            f"/tables/{quote(table, safe='')}/rows/semantic-search",
            json={
                "query": query,
                "limit": limit,
                "cursor": cursor,
                "allow_partial": allow_partial,
            },
        )

    async def list_tables(self) -> list[types.Table]:
        """List tables in the workspace."""
        return await self._client.get("/tables")

    async def create_table(
        self,
        *,
        name: str,
        columns: list[dict[str, Any]] | Unset = UNSET,
        raise_on_duplicate: bool = True,
    ) -> types.Table:
        """Create a new table.

        Args:
            name: Table name.
            columns: Optional column definitions.
            raise_on_duplicate: If False, return existing table when duplicate.

        Returns:
            Created table metadata.
        """
        data: dict[str, Any] = {
            "name": name,
            "raise_on_duplicate": raise_on_duplicate,
        }
        if is_set(columns):
            data["columns"] = columns
        return await self._client.post("/tables", json=data)

    async def get_table_metadata(self, name: str) -> types.TableRead:
        """Get table metadata and columns by name."""
        return await self._client.get(f"/tables/{name}/metadata")

    async def update_table(
        self,
        *,
        name: str,
        new_name: str,
    ) -> types.TableRead:
        """Rename a table by name."""
        return await self._client.patch(f"/tables/{name}", json={"name": new_name})

    async def create_column(
        self,
        *,
        table: str,
        column: dict[str, Any],
    ) -> types.TableRead:
        """Create a column on a table by name."""
        return await self._client.post(f"/tables/{table}/columns", json=column)

    async def update_column(
        self,
        *,
        table: str,
        column: str,
        update: dict[str, Any],
    ) -> types.TableRead:
        """Update a column on a table by table and column name."""
        return await self._client.patch(
            f"/tables/{table}/columns/{column}",
            json=update,
        )

    async def delete_column(
        self,
        *,
        table: str,
        column: str,
    ) -> types.TableRead:
        """Delete a column from a table by table and column name."""
        return await self._client.delete(f"/tables/{table}/columns/{column}")

    async def lookup(
        self,
        *,
        table: str,
        column: str,
        value: Any,
    ) -> dict[str, Any] | None:
        """Lookup a single row by column value."""
        rows = await self._client.post(
            f"/tables/{table}/lookup",
            json={"columns": [column], "values": [value], "limit": 1},
        )
        if not isinstance(rows, list):
            raise ValueError("Unexpected lookup response")
        return rows[0] if rows else None

    async def lookup_many(
        self,
        *,
        table: str,
        column: str,
        value: Any,
        limit: int | Unset = UNSET,
        cursor: str | Unset = UNSET,
        paginate: bool | Unset = UNSET,
    ) -> types.TableSearchResponse | list[dict[str, Any]]:
        """Lookup multiple rows by column value."""
        data: dict[str, Any] = {"columns": [column], "values": [value]}
        if is_set(limit):
            data["limit"] = limit
        if is_set(cursor):
            data["cursor"] = cursor
        if is_set(paginate):
            data["paginate"] = paginate
        response = await self._client.post(f"/tables/{table}/lookup", json=data)
        if isinstance(response, list):
            return cast(list[dict[str, Any]], response)
        if isinstance(response, dict) and isinstance(response.get("items"), list):
            return cast(types.TableSearchResponse, response)
        raise ValueError("Unexpected lookup response")

    async def exists(
        self,
        *,
        table: str,
        column: str,
        value: Any,
    ) -> bool:
        """Check if a value exists in a table column."""
        return await self._client.post(
            f"/tables/{table}/exists",
            json={"columns": [column], "values": [value]},
        )

    async def search_rows(
        self,
        *,
        table: str,
        search_term: str | Unset = UNSET,
        start_time: datetime | str | Unset = UNSET,
        end_time: datetime | str | Unset = UNSET,
        updated_before: datetime | str | Unset = UNSET,
        updated_after: datetime | str | Unset = UNSET,
        cursor: str | Unset = UNSET,
        reverse: bool | Unset = UNSET,
        limit: int | Unset = UNSET,
    ) -> types.TableSearchResponse | list[dict[str, Any]]:
        """Search rows with optional filters."""
        data: dict[str, Any] = {}
        if is_set(search_term):
            data["search_term"] = search_term
        if is_set(start_time):
            data["start_time"] = (
                start_time.isoformat()
                if isinstance(start_time, datetime)
                else start_time
            )
        if is_set(end_time):
            data["end_time"] = (
                end_time.isoformat() if isinstance(end_time, datetime) else end_time
            )
        if is_set(updated_before):
            data["updated_before"] = (
                updated_before.isoformat()
                if isinstance(updated_before, datetime)
                else updated_before
            )
        if is_set(updated_after):
            data["updated_after"] = (
                updated_after.isoformat()
                if isinstance(updated_after, datetime)
                else updated_after
            )
        if is_set(cursor):
            data["cursor"] = cursor
        if is_set(reverse):
            data["reverse"] = reverse
        if is_set(limit):
            data["limit"] = limit
        response = await self._client.post(f"/tables/{table}/search", json=data)
        if isinstance(response, list):
            return cast(list[dict[str, Any]], response)
        if not isinstance(response, dict):
            raise ValueError("Unexpected search response")
        if isinstance(response.get("items"), list):
            return cast(types.TableSearchResponse, response)

        # Backward compatibility for historical payloads that used "rows"
        # instead of "items" for paginated search responses.
        if isinstance(response.get("rows"), list):
            normalized_response: types.TableSearchResponse = {
                "items": cast(list[dict[str, Any]], response["rows"]),
                "next_cursor": cast(str | None, response.get("next_cursor")),
                "prev_cursor": cast(str | None, response.get("prev_cursor")),
                "has_more": bool(response.get("has_more", False)),
                "has_previous": bool(response.get("has_previous", False)),
            }
            if "total_estimate" in response:
                normalized_response["total_estimate"] = cast(
                    int | None, response.get("total_estimate")
                )
            return normalized_response

        raise ValueError("Unexpected search response")

    async def insert_row(
        self,
        *,
        table: str,
        row_data: dict[str, Any],
        upsert: bool = False,
    ) -> dict[str, Any]:
        """Insert a row into a table."""
        return await self._client.post(
            f"/tables/{table}/rows",
            json={"data": row_data, "upsert": upsert},
        )

    async def insert_rows(
        self,
        *,
        table: str,
        rows_data: list[dict[str, Any]],
        upsert: bool = False,
    ) -> int:
        """Insert multiple rows into a table."""
        response = await self._client.post(
            f"/tables/{table}/rows/batch",
            json={"rows": rows_data, "upsert": upsert},
        )
        if isinstance(response, dict) and "rows_inserted" in response:
            return int(response["rows_inserted"])
        if isinstance(response, int):
            return response
        raise ValueError("Unexpected batch insert response")

    async def update_row(
        self,
        *,
        table: str,
        row_id: str,
        row_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Update a row in a table."""
        return await self._client.patch(
            f"/tables/{table}/rows/{row_id}",
            json={"data": row_data},
        )

    async def delete_row(self, *, table: str, row_id: str) -> None:
        """Delete a row from a table."""
        await self._client.delete(f"/tables/{table}/rows/{row_id}")

    async def download(
        self,
        *,
        table: str,
        format: Literal["json", "ndjson", "csv", "markdown"] | Unset = UNSET,
        limit: int | Unset = UNSET,
    ) -> list[dict[str, Any]] | str:
        """Download table data in the requested format."""
        params: dict[str, Any] = {}
        if is_set(format):
            params["format"] = format
        if is_set(limit):
            params["limit"] = limit
        return await self._client.get(
            f"/tables/{table}/download", params=params or None
        )
