import pytest
from pydantic import ValidationError

from tracecat.exceptions import TracecatValidationError
from tracecat.response_actions.defend import (
    defend_technique_ids_under,
    get_defend_catalog,
    list_defend_techniques,
    normalize_defend_technique_ids,
    to_defend_technique_read,
)
from tracecat.response_actions.enums import DefendTactic
from tracecat.response_actions.schemas import DEFEND_TECHNIQUE_ID_MAX_LENGTH
from tracecat.response_actions.types import DefendCatalogFile


def test_bundled_catalog_is_a_tree_under_the_seven_tactics() -> None:
    catalog = get_defend_catalog()
    techniques = catalog.techniques

    assert catalog.version == "1.6.0"
    assert len(techniques) == 271
    assert {technique.tactic for technique in techniques.values()} == set(DefendTactic)
    for technique in techniques.values():
        assert len(technique.id) <= DEFEND_TECHNIQUE_ID_MAX_LENGTH
        assert technique.url.startswith("https://d3fend.mitre.org/technique/d3f:")
        if technique.parent_id is not None:
            # Children share their parent's tactic, so tactics are derivable
            assert techniques[technique.parent_id].tactic == technique.tactic


def test_technique_filter_includes_descendants() -> None:
    # Network Isolation > DNS Denylisting > Forward Resolution IP Denylisting
    ids = defend_technique_ids_under(technique_id="D3-NI")
    assert {"D3-NI", "D3-DNSDL", "D3-FRIDL"} <= ids
    assert "D3-PT" not in ids

    isolate = defend_technique_ids_under(tactic=DefendTactic.ISOLATE)
    assert ids <= isolate
    assert (
        defend_technique_ids_under(technique_id="D3-NI", tactic=DefendTactic.EVICT)
        == set()
    )
    assert defend_technique_ids_under(technique_id="D3-UNKNOWN") == {"D3-UNKNOWN"}


def test_normalize_sorts_deduplicates_and_rejects_unknown_ids() -> None:
    assert normalize_defend_technique_ids(["D3-PT", "D3-NI", "D3-PT"]) == [
        "D3-NI",
        "D3-PT",
    ]
    assert normalize_defend_technique_ids(None) == []
    with pytest.raises(TracecatValidationError, match="D3-NOPE"):
        normalize_defend_technique_ids(["D3-NI", "D3-NOPE"])


def test_read_models_resolve_names_and_keep_unknown_ids() -> None:
    network_isolation = to_defend_technique_read("D3-NI")
    assert network_isolation.name == "Network Isolation"
    assert network_isolation.tactic == DefendTactic.ISOLATE

    unknown = to_defend_technique_read("D3-NEWER")
    assert (unknown.id, unknown.name, unknown.tactic) == ("D3-NEWER", None, None)


def test_list_filters_by_tactic_and_search() -> None:
    evict = list_defend_techniques(tactic=DefendTactic.EVICT)
    assert {technique.tactic for technique in evict.techniques} == {DefendTactic.EVICT}
    found = list_defend_techniques(search="process termination")
    assert [technique.id for technique in found.techniques] == ["D3-PT"]
    assert [t.id for t in list_defend_techniques(search="d3-pt").techniques] == [
        "D3-PT"
    ]


def test_defend_catalog_schema_rejects_malformed_json() -> None:
    with pytest.raises(ValidationError):
        DefendCatalogFile.model_validate_json(
            '{"version": "1.6.0", "techniques": [{"id": "D3-NI", "name": "Net", '
            '"tactic": "InvalidTactic", "parent_id": null, "url": "https://example.com"}]}'
        )
    with pytest.raises(ValidationError):
        DefendCatalogFile.model_validate_json(
            '{"version": "1.6.0", "techniques": [{"id": "D3-NI", "name": "Net", '
            '"tactic": "Isolate", "url": "https://example.com"}]}'
        )
    with pytest.raises(ValidationError):
        DefendCatalogFile.model_validate_json('{"techniques": []}')
