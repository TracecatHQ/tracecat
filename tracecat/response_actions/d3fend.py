"""The MITRE D3FEND catalog bundled with Tracecat.

Regenerate ``d3fend.json`` with ``just gen-d3fend-catalog``. It is read from
the installed package, never fetched, so air-gapped deployments work.
"""

from __future__ import annotations

import importlib.resources as resources
from collections.abc import Iterable
from functools import cache

import orjson

from tracecat.exceptions import TracecatValidationError
from tracecat.response_actions.enums import D3FENDTactic
from tracecat.response_actions.schemas import D3FENDCatalogRead, D3FENDTechniqueRead
from tracecat.response_actions.types import D3FENDCatalog, D3FENDTechnique


@cache
def get_d3fend_catalog() -> D3FENDCatalog:
    """Load the bundled catalog once per process."""
    document = orjson.loads(
        resources.files("tracecat.response_actions")
        .joinpath("d3fend.json")
        .read_bytes()
    )
    techniques = {
        item["id"]: D3FENDTechnique(
            id=item["id"],
            name=item["name"],
            tactic=D3FENDTactic(item["tactic"]),
            parent_id=item["parent_id"],
            url=item["url"],
        )
        for item in document["techniques"]
    }
    return D3FENDCatalog(version=document["version"], techniques=techniques)


def normalize_d3fend_technique_ids(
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
    allowed = get_d3fend_catalog().techniques.keys() | set(saved)
    if unknown := [technique_id for technique_id in ids if technique_id not in allowed]:
        raise TracecatValidationError(
            f"Unknown D3FEND technique IDs: {', '.join(unknown)}",
            detail={"unknown_d3fend_techniques": unknown},
        )
    return ids


def to_d3fend_technique_read(technique_id: str) -> D3FENDTechniqueRead:
    """Resolve a stored ID; an ID missing from the catalog keeps only its ID."""
    technique = get_d3fend_catalog().techniques.get(technique_id)
    if technique is None:
        return D3FENDTechniqueRead(id=technique_id)
    return D3FENDTechniqueRead(
        id=technique.id,
        name=technique.name,
        tactic=technique.tactic,
        parent_id=technique.parent_id,
        url=technique.url,
    )


def list_d3fend_techniques(
    *, tactic: D3FENDTactic | None = None, search: str | None = None
) -> D3FENDCatalogRead:
    """List catalog techniques in matrix order, filtered by tactic and search.

    ``search`` matches the technique ID or name, case-insensitively.
    """
    catalog = get_d3fend_catalog()
    term = (search or "").strip().casefold()
    techniques = [
        to_d3fend_technique_read(technique.id)
        for technique in catalog.techniques.values()
        if (tactic is None or technique.tactic == tactic)
        and (
            not term
            or term in technique.id.casefold()
            or term in technique.name.casefold()
        )
    ]
    return D3FENDCatalogRead(version=catalog.version, techniques=techniques)


def d3fend_technique_ids_under(
    *, technique_id: str | None = None, tactic: D3FENDTactic | None = None
) -> set[str]:
    """Return the catalog IDs matching a technique (with its descendants) and a tactic.

    A technique filter keeps itself and every technique below it, since D3FEND
    techniques form a tree. An ID that is not in the catalog matches only itself.
    """
    techniques = get_d3fend_catalog().techniques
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
