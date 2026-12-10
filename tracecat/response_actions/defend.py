"""The MITRE D3FEND catalog bundled with Tracecat.

Regenerate ``defend.json`` with ``just gen-defend-catalog``. It is read from
the installed package, never fetched, so air-gapped deployments work.
"""

from __future__ import annotations

import importlib.resources as resources
from collections.abc import Iterable
from functools import cache

from pydantic import BaseModel, ConfigDict, Field

from tracecat.exceptions import TracecatValidationError
from tracecat.response_actions.enums import DefendTactic
from tracecat.response_actions.schemas import DefendCatalogRead, DefendTechniqueRead
from tracecat.response_actions.types import DefendCatalog, DefendTechnique


class _DefendTechniqueEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    tactic: DefendTactic
    parent_id: str | None = Field(default=None)
    url: str


class _DefendCatalogFile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: str
    techniques: list[_DefendTechniqueEntry]


@cache
def get_defend_catalog() -> DefendCatalog:
    """Load the bundled catalog once per process."""
    document = _DefendCatalogFile.model_validate_json(
        resources.files("tracecat.response_actions")
        .joinpath("defend.json")
        .read_bytes()
    )
    techniques = {
        item.id: DefendTechnique(
            id=item.id,
            name=item.name,
            tactic=item.tactic,
            parent_id=item.parent_id,
            url=item.url,
        )
        for item in document.techniques
    }
    return DefendCatalog(version=document.version, techniques=techniques)


def normalize_defend_technique_ids(
    technique_ids: Iterable[str] | None, *, saved: Iterable[str] = ()
) -> list[str]:
    """Sort and deduplicate technique IDs, rejecting IDs not in the catalog.

    Args:
        technique_ids: The requested IDs.
        saved: IDs already stored, which stay accepted. Git sync may store IDs
            from a newer catalog, and resaving them must not fail.

    Raises:
        TracecatValidationError: A new ID is not in the bundled catalog.
    """
    ids = sorted(set(technique_ids or ()))
    allowed = get_defend_catalog().techniques.keys() | set(saved)
    if unknown := [technique_id for technique_id in ids if technique_id not in allowed]:
        raise TracecatValidationError(
            f"Unknown D3FEND technique IDs: {', '.join(unknown)}",
            detail={"unknown_defend_techniques": unknown},
        )
    return ids


def to_defend_technique_read(technique_id: str) -> DefendTechniqueRead:
    """Resolve a stored ID; an ID missing from the catalog keeps only its ID."""
    technique = get_defend_catalog().techniques.get(technique_id)
    if technique is None:
        return DefendTechniqueRead(id=technique_id)
    return DefendTechniqueRead(
        id=technique.id,
        name=technique.name,
        tactic=technique.tactic,
        parent_id=technique.parent_id,
        url=technique.url,
    )


def list_defend_techniques(
    *, tactic: DefendTactic | None = None, search: str | None = None
) -> DefendCatalogRead:
    """List catalog techniques in matrix order, filtered by tactic and search.

    ``search`` matches the technique ID or name, case-insensitively.
    """
    catalog = get_defend_catalog()
    term = (search or "").strip().casefold()
    techniques = [
        to_defend_technique_read(technique.id)
        for technique in catalog.techniques.values()
        if (tactic is None or technique.tactic == tactic)
        and (
            not term
            or term in technique.id.casefold()
            or term in technique.name.casefold()
        )
    ]
    return DefendCatalogRead(version=catalog.version, techniques=techniques)


def defend_technique_ids_under(
    *, technique_id: str | None = None, tactic: DefendTactic | None = None
) -> set[str]:
    """Return the catalog IDs matching a technique (with its descendants) and a tactic.

    A technique filter keeps itself and every technique below it, since D3FEND
    techniques form a tree. An ID that is not in the catalog matches only itself.
    """
    techniques = get_defend_catalog().techniques
    if technique_id is None:
        ids = set(techniques)
    else:
        ids = {technique_id}
        frontier = [technique_id]
        children: dict[str, list[str]] = {}
        for technique in techniques.values():
            if technique.parent_id is not None:
                children.setdefault(technique.parent_id, []).append(technique.id)
        while frontier:
            for child in children.get(frontier.pop(), []):
                if child not in ids:
                    ids.add(child)
                    frontier.append(child)
    if tactic is not None:
        ids = {
            technique
            for technique in ids
            if technique in techniques and techniques[technique].tactic == tactic
        }
    return ids
