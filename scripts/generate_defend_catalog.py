"""Regenerate the bundled MITRE D3FEND catalog from the D3FEND API.

Run with `just gen-defend-catalog`. Tracecat reads the committed file at
runtime and never fetches D3FEND, so air-gapped deployments work unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

DEFEND_API = "https://d3fend.mitre.org/api"
OUTPUT = (
    Path(__file__).resolve().parents[1]
    / "tracecat"
    / "response_actions"
    / "defend.json"
)


def _techniques(
    node: dict[str, Any], tactic: str, parent_id: str | None
) -> list[dict[str, Any]]:
    """Flatten a matrix node's technique tree in display order."""
    items: list[dict[str, Any]] = []
    technique_id = node.get("d3f:d3fend-id")
    if technique_id:
        iri = node["@id"]
        items.append(
            {
                "id": technique_id,
                "name": node["rdfs:label"],
                "tactic": tactic,
                "parent_id": parent_id,
                "url": f"https://d3fend.mitre.org/technique/{iri}/",
            }
        )
    for child in node.get("children", []):
        items.extend(_techniques(child, tactic, technique_id or parent_id))
    return items


def main() -> None:
    with httpx.Client(timeout=60) as client:
        version = client.get(f"{DEFEND_API}/version.json").raise_for_status().json()
        matrix = client.get(f"{DEFEND_API}/matrix.json").raise_for_status().json()
    techniques = [
        technique
        for tactic in matrix
        for technique in _techniques(tactic, tactic["rdfs:label"], None)
    ]
    ids = [technique["id"] for technique in techniques]
    if len(ids) != len(set(ids)):
        raise SystemExit("D3FEND matrix lists a technique under more than one tactic")
    # One technique per line keeps catalog updates reviewable as line diffs
    rows = ",\n".join(
        f"    {json.dumps(technique, ensure_ascii=False)}" for technique in techniques
    )
    version_json = json.dumps(version["version"])
    OUTPUT.write_text(
        f'{{\n  "version": {version_json},\n  "techniques": [\n{rows}\n  ]\n}}\n'
    )
    print(f"Wrote {len(techniques)} D3FEND {version['version']} techniques")


if __name__ == "__main__":
    main()
