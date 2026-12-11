"""Tests for the portable SKILL.md frontmatter contract."""

import uuid

import pytest
from pydantic import ValidationError

from tracecat.agent.skill.frontmatter import parse_skill_markdown
from tracecat.agent.skill.types import MAX_SKILL_RESOURCES


def test_parse_skill_frontmatter_canonicalizes_and_deduplicates_tools() -> None:
    parsed = parse_skill_markdown(
        """---
name: incident-triage
license: Apache-2.0
metadata:
  owner: security
  tools:
    - " core.cases.get_case "
    - mcp.slack.post_message
    - core.cases.get_case
---

# Incident triage
"""
    )

    assert parsed is not None
    assert parsed.metadata.tools == [
        "core.cases.get_case",
        "mcp.slack.post_message",
    ]
    assert parsed.model_dump()["license"] == "Apache-2.0"
    assert parsed.metadata.model_dump()["owner"] == "security"


def test_parse_skill_frontmatter_accepts_underscore_mcp_slug() -> None:
    parsed = parse_skill_markdown(
        "---\nname: example\nmetadata:\n  tools:\n    - mcp.github_mcp\n---\n"
    )

    assert parsed is not None
    assert parsed.metadata.tools == ["mcp.github_mcp"]


@pytest.mark.parametrize(
    "tool_id",
    [
        "mcp",
        "mcp.slack.issue.get",
        "mcp.Slack.post_message",
        "MCP.slack.post_message",
        "core",
        "core.Cases.get_case",
        "core..get_case",
    ],
)
def test_parse_skill_frontmatter_rejects_invalid_tool_ids(tool_id: str) -> None:
    with pytest.raises(ValidationError):
        parse_skill_markdown(
            f"""---
name: incident-triage
metadata:
  tools:
    - {tool_id}
---
"""
        )


def test_parse_skill_frontmatter_caps_tool_count() -> None:
    tools = "\n".join(f"    - ns.tool_{index}" for index in range(65))

    with pytest.raises(ValidationError):
        parse_skill_markdown(
            f"""---
name: incident-triage
metadata:
  tools:
{tools}
---
"""
        )


@pytest.mark.parametrize(
    "markdown",
    [
        pytest.param(
            "---\r\nname: portable-skill\r\ndescription: Portable\r\n---\r\n# Skill\r\n",
            id="crlf",
        ),
        pytest.param(
            "\ufeff---\nname: portable-skill\ndescription: Portable\n---\n# Skill\n",
            id="utf8-bom",
        ),
        pytest.param(
            "---\nname: portable-skill\ndescription: Portable\n---", id="closing-at-eof"
        ),
    ],
)
def test_parse_skill_frontmatter_accepts_portable_delimiters(markdown: str) -> None:
    parsed = parse_skill_markdown(markdown)

    assert parsed is not None
    assert parsed.name == "portable-skill"
    assert parsed.description == "Portable"


def test_parse_skill_frontmatter_reads_resources() -> None:
    parsed = parse_skill_markdown(
        "---\nname: triage\nmetadata:\n  resources:\n    tables:\n"
        "      - name: alerts\n        access: write\n    cases:\n"
        "      - id: 00000000-0000-0000-0000-000000000001\n---\n"
    )

    assert parsed is not None
    resources = parsed.metadata.resources
    assert [(t.name, t.access) for t in resources.tables] == [("alerts", "write")]
    assert [str(c.id) for c in resources.cases] == [
        "00000000-0000-0000-0000-000000000001"
    ]
    assert resources.cases[0].access == "read"


@pytest.mark.parametrize(
    "resources",
    [
        "    tables:\n      - name: alerts\n        access: admin\n",
        "    tables:\n      - name: alerts\n        table_id: x\n",
        "    cases:\n      - id: not-a-uuid\n",
        pytest.param('    tables:\n      - name: ""\n', id="empty-table-name"),
        pytest.param(f"    tables:\n      - name: {'t' * 101}\n", id="long-table-name"),
        pytest.param("    tables:\n      - name: my-table\n", id="not-a-table-name"),
        pytest.param(
            "    tables:\n"
            + "".join(f"      - name: t{i}\n" for i in range(MAX_SKILL_RESOURCES + 1)),
            id="too-many-tables",
        ),
        pytest.param(
            "    cases:\n"
            + "".join(
                f"      - id: {uuid.UUID(int=i)}\n"
                for i in range(MAX_SKILL_RESOURCES + 1)
            ),
            id="too-many-cases",
        ),
    ],
)
def test_parse_skill_frontmatter_rejects_invalid_resources(resources: str) -> None:
    with pytest.raises(ValidationError):
        parse_skill_markdown(
            f"---\nname: triage\nmetadata:\n  resources:\n{resources}---\n"
        )


def test_parse_skill_frontmatter_accepts_uppercase_table_name() -> None:
    parsed = parse_skill_markdown(
        "---\nname: triage\nmetadata:\n  resources:\n    tables:\n"
        "      - name: Customers\n---\n"
    )

    assert parsed is not None
    assert [t.name for t in parsed.metadata.resources.tables] == ["Customers"]
