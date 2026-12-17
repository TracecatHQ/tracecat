"""Measure the `tools/list` payload of the Tracecat MCP server.

Prints, per tool, the serialized size of its description, input schema and
output schema, plus whether it carries MCP annotations. Runs without a live
API, database or OIDC provider.

Usage:
    uv run python scripts/measure_mcp_surface.py
    uv run python scripts/measure_mcp_surface.py --tools get_case,search_cases
    uv run python scripts/measure_mcp_surface.py --json > surface.json
"""

from __future__ import annotations

import argparse
import asyncio
import os
from dataclasses import asdict, dataclass

import orjson

os.environ.setdefault("USER_AUTH_SECRET", "measure-mcp-surface")

import tracecat.mcp.auth as mcp_auth  # noqa: E402

# The real factory fetches OIDC metadata from a running API.
mcp_auth.create_mcp_auth = lambda: None  # ty: ignore[invalid-assignment] -- reason: offline measurement stub

from tracecat.mcp import server  # noqa: E402

CHARS_PER_TOKEN = 4


@dataclass(frozen=True, slots=True)
class ToolSize:
    name: str
    description: int
    input_schema: int
    output_schema: int
    params: int
    annotated: bool

    @property
    def total(self) -> int:
        return self.description + self.input_schema + self.output_schema


async def measure() -> list[ToolSize]:
    sizes: list[ToolSize] = []
    for tool in await server.mcp.list_tools():
        mcp_tool = tool.to_mcp_tool()
        sizes.append(
            ToolSize(
                name=tool.name,
                description=len(mcp_tool.description or ""),
                input_schema=len(orjson.dumps(mcp_tool.input_schema)),
                output_schema=len(orjson.dumps(mcp_tool.output_schema))
                if mcp_tool.output_schema
                else 0,
                params=len(mcp_tool.input_schema.get("properties", {})),
                annotated=mcp_tool.annotations is not None,
            )
        )
    return sizes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", help="Comma-separated tool names to report.")
    parser.add_argument("--json", action="store_true", help="Emit JSON.")
    args = parser.parse_args()

    sizes = asyncio.run(measure())
    if args.tools:
        wanted = set(args.tools.split(","))
        missing = wanted - {size.name for size in sizes}
        if missing:
            parser.error(f"Unknown tools: {', '.join(sorted(missing))}")
        sizes = [size for size in sizes if size.name in wanted]
    sizes.sort(key=lambda size: size.total, reverse=True)

    if args.json:
        rows = [asdict(size) | {"total": size.total} for size in sizes]
        print(orjson.dumps(rows, option=orjson.OPT_INDENT_2).decode())
        return

    print(
        f"{'tool':44s} {'total':>7s} {'desc':>6s} {'in':>7s} {'out':>7s} {'args':>4s} ann"
    )
    for size in sizes:
        print(
            f"{size.name:44s} {size.total:7d} {size.description:6d} "
            f"{size.input_schema:7d} {size.output_schema:7d} {size.params:4d} "
            f"{'yes' if size.annotated else 'NO'}"
        )
    total = sum(size.total for size in sizes)
    annotated = sum(size.annotated for size in sizes)
    print(
        f"\n{len(sizes)} tools, {total:,} chars (~{total // CHARS_PER_TOKEN:,} tokens): "
        f"descriptions {sum(s.description for s in sizes):,}, "
        f"input schemas {sum(s.input_schema for s in sizes):,}, "
        f"output schemas {sum(s.output_schema for s in sizes):,}; "
        f"{annotated}/{len(sizes)} annotated"
    )


if __name__ == "__main__":
    main()
