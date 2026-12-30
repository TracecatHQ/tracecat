"""The MITRE ATT&CK Enterprise catalog bundled with Tracecat.

Regenerate ``mitre_attack.json`` with ``just gen-mitre-attack-catalog``. It is
read from the installed package, never fetched, so air-gapped deployments work.
Only parent techniques are bundled; sub-techniques are not valid in triage.
"""

from __future__ import annotations

import importlib.resources as resources
from dataclasses import dataclass
from functools import cache

from pydantic import BaseModel, ConfigDict

from tracecat.exceptions import TracecatValidationError
from tracecat.triage.enums import MitreTactic
from tracecat.triage.schemas import (
    MitreCatalogRead,
    MitreTacticRead,
    MitreTechniqueRead,
)

# The file models live here, not in a shared ``types.py``, because nothing
# outside this module reads the bundled file.


class _TacticEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    key: MitreTactic
    name: str


class _TechniqueEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    tactics: list[MitreTactic]


class _CatalogFile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: str
    tactics: list[_TacticEntry]
    techniques: list[_TechniqueEntry]


@dataclass(frozen=True, slots=True)
class MitreTacticInfo:
    key: MitreTactic
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class MitreTechniqueInfo:
    id: str
    name: str
    tactics: tuple[MitreTactic, ...]


@dataclass(frozen=True, slots=True)
class MitreCatalog:
    version: str
    tactics: dict[MitreTactic, MitreTacticInfo]
    """Tactics in matrix (kill-chain) order."""
    techniques: dict[str, MitreTechniqueInfo]
    """Parent techniques by ID, sorted by ID."""


@cache
def get_mitre_catalog() -> MitreCatalog:
    """Load the bundled catalog once per process."""
    document = _CatalogFile.model_validate_json(
        resources.files("tracecat.triage").joinpath("mitre_attack.json").read_bytes()
    )
    return MitreCatalog(
        version=document.version,
        tactics={
            item.key: MitreTacticInfo(key=item.key, id=item.id, name=item.name)
            for item in document.tactics
        },
        techniques={
            item.id: MitreTechniqueInfo(
                id=item.id, name=item.name, tactics=tuple(item.tactics)
            )
            for item in document.techniques
        },
    )


def get_mitre_technique(technique_id: str) -> MitreTechniqueInfo | None:
    """Look up a parent technique by ID, such as ``T1059``."""
    return get_mitre_catalog().techniques.get(technique_id)


def parent_technique_id(technique_id: str) -> str:
    """Drop the sub-technique suffix: ``T1059.001`` becomes ``T1059``."""
    return technique_id.strip().upper().split(".", 1)[0]


def validate_mitre(tactic: MitreTactic | str | None, technique_id: str | None) -> None:
    """Check that a technique exists and belongs to the tactic given with it.

    A tactic without a technique is always valid.

    Raises:
        TracecatValidationError: The technique is not a bundled parent
            technique, or it is not listed under ``tactic``.
    """
    if technique_id is None:
        return
    technique = get_mitre_technique(technique_id)
    if technique is None:
        raise TracecatValidationError(
            f"Unknown MITRE ATT&CK technique: {technique_id}",
            detail={"unknown_mitre_technique": technique_id},
        )
    if tactic is None:
        return
    if MitreTactic(tactic) not in technique.tactics:
        allowed = ", ".join(item.value for item in technique.tactics)
        raise TracecatValidationError(
            f"MITRE ATT&CK technique {technique_id} does not belong to tactic "
            f"{MitreTactic(tactic).value}. Its tactics: {allowed}",
            detail={
                "mitre_technique": technique_id,
                "mitre_tactics": [item.value for item in technique.tactics],
            },
        )


def list_mitre_catalog(
    *, tactic: MitreTactic | None = None, search: str | None = None
) -> MitreCatalogRead:
    """List the tactics and the parent techniques, filtered by tactic and search.

    ``search`` matches the technique ID or name, case-insensitively.
    """
    catalog = get_mitre_catalog()
    term = (search or "").strip().casefold()
    techniques = [
        MitreTechniqueRead(
            id=technique.id, name=technique.name, tactics=list(technique.tactics)
        )
        for technique in catalog.techniques.values()
        if (tactic is None or tactic in technique.tactics)
        and (
            not term
            or term in technique.id.casefold()
            or term in technique.name.casefold()
        )
    ]
    return MitreCatalogRead(
        version=catalog.version,
        tactics=[
            MitreTacticRead(key=item.key, id=item.id, name=item.name)
            for item in catalog.tactics.values()
        ],
        techniques=techniques,
    )
