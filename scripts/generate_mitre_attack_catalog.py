"""Regenerate the bundled MITRE ATT&CK Enterprise catalog from the ATT&CK STIX data.

Run with `just gen-mitre-attack-catalog`. Tracecat reads the committed file at
runtime and never fetches ATT&CK, so air-gapped deployments work unchanged.
Only parent techniques are kept: sub-techniques, revoked and deprecated
techniques are dropped.

The release is pinned because triage uses the 15 tactics Sigma rules are
tagged with (``MitreTactic``). The script fails if the pinned release and the
enum disagree, so a release that changes the tactics means changing the enum.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from tracecat.triage.enums import MitreTactic

ATTACK_VERSION = "20.2"
ATTACK_STIX_URL = (
    "https://raw.githubusercontent.com/mitre-attack/attack-stix-data/master/"
    f"enterprise-attack/enterprise-attack-{ATTACK_VERSION}.json"
)
OUTPUT = (
    Path(__file__).resolve().parents[1] / "tracecat" / "triage" / "mitre_attack.json"
)


def _attack_id(obj: dict[str, Any]) -> str | None:
    for reference in obj.get("external_references", []):
        if reference.get("source_name") == "mitre-attack":
            return reference.get("external_id")
    return None


def _is_live(obj: dict[str, Any]) -> bool:
    return not obj.get("revoked") and not obj.get("x_mitre_deprecated")


def main() -> None:
    with httpx.Client(timeout=120, follow_redirects=True) as client:
        bundle = client.get(ATTACK_STIX_URL).raise_for_status().json()
    objects = bundle["objects"]
    version = next(
        obj["x_mitre_version"] for obj in objects if obj["type"] == "x-mitre-collection"
    )
    matrix = next(obj for obj in objects if obj["type"] == "x-mitre-matrix")
    tactics_by_ref = {
        obj["id"]: obj for obj in objects if obj["type"] == "x-mitre-tactic"
    }
    # Matrix order is the kill-chain order the UI shows.
    tactics = [
        {
            "id": _attack_id(tactic),
            "key": tactic["x_mitre_shortname"].replace("-", "_"),
            "name": tactic["name"],
        }
        for tactic in (tactics_by_ref[ref] for ref in matrix["tactic_refs"])
    ]
    if [tactic["key"] for tactic in tactics] != [
        tactic.value for tactic in MitreTactic
    ]:
        raise SystemExit(
            f"ATT&CK {version} tactics do not match MitreTactic; update the enum first"
        )
    tactic_order = {tactic["key"]: index for index, tactic in enumerate(tactics)}
    techniques = []
    for obj in objects:
        if obj["type"] != "attack-pattern" or not _is_live(obj):
            continue
        if obj.get("x_mitre_is_subtechnique"):
            continue
        technique_id = _attack_id(obj)
        if technique_id is None:
            continue
        keys = {
            phase["phase_name"].replace("-", "_")
            for phase in obj.get("kill_chain_phases", [])
            if phase["kill_chain_name"] == "mitre-attack"
        }
        techniques.append(
            {
                "id": technique_id,
                "name": obj["name"],
                "tactics": sorted(keys, key=tactic_order.__getitem__),
            }
        )
    techniques.sort(key=lambda technique: technique["id"])
    # One entry per line keeps catalog updates reviewable as line diffs
    tactic_rows = ",\n".join(f"    {json.dumps(tactic)}" for tactic in tactics)
    technique_rows = ",\n".join(
        f"    {json.dumps(technique, ensure_ascii=False)}" for technique in techniques
    )
    OUTPUT.write_text(
        f'{{\n  "version": {json.dumps(version)},\n'
        f'  "tactics": [\n{tactic_rows}\n  ],\n'
        f'  "techniques": [\n{technique_rows}\n  ]\n}}\n'
    )
    print(f"Wrote {len(techniques)} ATT&CK Enterprise {version} parent techniques")


if __name__ == "__main__":
    main()
