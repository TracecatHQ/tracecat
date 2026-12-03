import pytest

from tracecat.exceptions import TracecatValidationError
from tracecat.response_actions.d3fend import (
    d3fend_technique_ids_under,
    get_d3fend_catalog,
    list_d3fend_techniques,
    normalize_d3fend_technique_ids,
    to_d3fend_technique_read,
)
from tracecat.response_actions.enums import D3FENDTactic
from tracecat.response_actions.schemas import D3FEND_TECHNIQUE_ID_MAX_LENGTH


def test_bundled_catalog_is_a_tree_under_the_seven_tactics() -> None:
    catalog = get_d3fend_catalog()
    techniques = catalog.techniques

    assert catalog.version == "1.6.0"
    assert len(techniques) == 271
    assert {technique.tactic for technique in techniques.values()} == set(D3FENDTactic)
    for technique in techniques.values():
        assert len(technique.id) <= D3FEND_TECHNIQUE_ID_MAX_LENGTH
        assert technique.url.startswith("https://d3fend.mitre.org/technique/d3f:")
        if technique.parent_id is not None:
            # Children share their parent's tactic, so tactics are derivable
            assert techniques[technique.parent_id].tactic == technique.tactic


def test_technique_filter_includes_descendants() -> None:
    # Network Isolation > DNS Denylisting > Forward Resolution IP Denylisting
    ids = d3fend_technique_ids_under(technique_id="D3-NI")
    assert {"D3-NI", "D3-DNSDL", "D3-FRIDL"} <= ids
    assert "D3-PT" not in ids

    isolate = d3fend_technique_ids_under(tactic=D3FENDTactic.ISOLATE)
    assert ids <= isolate
    assert (
        d3fend_technique_ids_under(technique_id="D3-NI", tactic=D3FENDTactic.EVICT)
        == set()
    )
    assert d3fend_technique_ids_under(technique_id="D3-UNKNOWN") == {"D3-UNKNOWN"}


def test_normalize_sorts_deduplicates_and_rejects_unknown_ids() -> None:
    assert normalize_d3fend_technique_ids(["D3-PT", "D3-NI", "D3-PT"]) == [
        "D3-NI",
        "D3-PT",
    ]
    assert normalize_d3fend_technique_ids(None) == []
    with pytest.raises(TracecatValidationError, match="D3-NOPE"):
        normalize_d3fend_technique_ids(["D3-NI", "D3-NOPE"])


def test_read_models_resolve_names_and_keep_unknown_ids() -> None:
    network_isolation = to_d3fend_technique_read("D3-NI")
    assert network_isolation.name == "Network Isolation"
    assert network_isolation.tactic == D3FENDTactic.ISOLATE

    unknown = to_d3fend_technique_read("D3-NEWER")
    assert (unknown.id, unknown.name, unknown.tactic) == ("D3-NEWER", None, None)


def test_list_filters_by_tactic_and_search() -> None:
    evict = list_d3fend_techniques(tactic=D3FENDTactic.EVICT)
    assert {technique.tactic for technique in evict.techniques} == {D3FENDTactic.EVICT}
    found = list_d3fend_techniques(search="process termination")
    assert [technique.id for technique in found.techniques] == ["D3-PT"]
    assert [t.id for t in list_d3fend_techniques(search="d3-pt").techniques] == [
        "D3-PT"
    ]
