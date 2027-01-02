import pytest

from tracecat.exceptions import TracecatValidationError
from tracecat.triage.enums import MitreTactic
from tracecat.triage.mitre import (
    get_mitre_catalog,
    get_mitre_technique,
    list_mitre_catalog,
    parent_technique_id,
    validate_mitre,
)


def test_catalog_has_every_tactic_and_only_parent_techniques() -> None:
    catalog = get_mitre_catalog()
    assert list(catalog.tactics) == [tactic.value for tactic in MitreTactic]
    assert len(catalog.techniques) > 150
    for technique in catalog.techniques.values():
        assert "." not in technique.id
        assert technique.tactics
        assert set(technique.tactics) <= set(catalog.tactics)
    assert get_mitre_catalog() is catalog


def test_technique_lookup() -> None:
    technique = get_mitre_technique("T1059")
    assert technique is not None
    assert technique.name == "Command and Scripting Interpreter"
    assert technique.tactics == ("execution",)
    assert get_mitre_technique("T9999") is None
    assert get_mitre_technique("T1059.001") is None
    assert parent_technique_id(" t1059.001 ") == "T1059"


def test_validate_mitre() -> None:
    validate_mitre(None, None)
    validate_mitre(MitreTactic.EXECUTION, None)
    validate_mitre(None, "T1059")
    validate_mitre(MitreTactic.EXECUTION, "T1059")
    validate_mitre("persistence", "T1078")
    validate_mitre("initial_access", "T1078")
    with pytest.raises(TracecatValidationError, match="T9999"):
        validate_mitre(None, "T9999")
    with pytest.raises(TracecatValidationError):
        validate_mitre(None, "T1059.001")
    with pytest.raises(TracecatValidationError, match="impact"):
        validate_mitre(MitreTactic.IMPACT, "T1059")


def test_list_mitre_catalog_filters() -> None:
    full = list_mitre_catalog()
    assert len(full.tactics) == len(MitreTactic) == 15
    assert [t.id for t in full.techniques] == sorted(t.id for t in full.techniques)

    impact = list_mitre_catalog(tactic=MitreTactic.IMPACT)
    assert len(impact.tactics) == 15
    assert impact.techniques
    assert all(MitreTactic.IMPACT in t.tactics for t in impact.techniques)

    assert [t.id for t in list_mitre_catalog(search="t1486").techniques] == ["T1486"]
    named = list_mitre_catalog(search="phishing")
    assert {"T1566", "T1598"} <= {t.id for t in named.techniques}
