import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.types import Role
from tracecat.db.models import HypothesisCard
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.feature_flags.enums import FeatureFlag
from tracecat.pagination import PageParams
from tracecat.triage.cards import service as cards_service_module
from tracecat.triage.cards.service import (
    HypothesisCardService,
    card_search_words,
)
from tracecat.triage.enums import (
    EvidenceLevel,
    HypothesisCardSource,
    HypothesisKind,
    MitreTactic,
)
from tracecat.triage.schemas import HypothesisCardCreate, HypothesisCardUpdate

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


@pytest.fixture
def service(session: AsyncSession, svc_role: Role) -> HypothesisCardService:
    return HypothesisCardService(session=session, role=svc_role)


def _create(slug: str, **overrides: object) -> HypothesisCardCreate:
    fields: dict[str, object] = {
        "slug": slug,
        "title": slug.replace("_", " ").title(),
        "description": "",
        **overrides,
    }
    return HypothesisCardCreate.model_validate(fields)


async def _builtin(session: AsyncSession, role: Role, slug: str) -> HypothesisCard:
    card = HypothesisCard(
        workspace_id=role.workspace_id,
        slug=slug,
        title="Encoded PowerShell command line",
        description="A PowerShell process started with an encoded command.",
        kind=HypothesisKind.MALICIOUS.value,
        mitre_tactic=MitreTactic.EXECUTION.value,
        mitre_technique="T1059",
        level=EvidenceLevel.HIGH.value,
        source=HypothesisCardSource.BUILTIN.value,
    )
    session.add(card)
    await session.commit()
    return card


async def test_create_get_and_duplicate_slug(service: HypothesisCardService) -> None:
    card = await service.create_card(
        _create(
            "ransom_note",
            description="A ransom note was written to many folders.",
            mitre_tactic="impact",
            mitre_technique="T1486",
            log_source="windows / file_event",
            false_positives=["Backup software"],
            level="critical",
            reference="https://example.com/rules/ransom_note",
        )
    )
    assert card.source == HypothesisCardSource.CUSTOM.value
    assert card.kind == HypothesisKind.MALICIOUS.value
    assert card.mitre_tactic == "impact"
    assert card.false_positives == ["Backup software"]
    assert card.enabled is True

    assert (await service.get_card(card.id)).id == card.id
    assert (await service.get_card("ransom_note")).id == card.id
    assert [c.id for c in await service.get_cards_by_slug(["ransom_note", "x"])] == [
        card.id
    ]
    with pytest.raises(TracecatNotFoundError):
        await service.get_card(uuid.uuid4())
    with pytest.raises(TracecatNotFoundError):
        await service.get_card("missing")
    with pytest.raises(TracecatConflictError):
        await service.create_card(_create("ransom_note"))


async def test_create_validates_mitre(service: HypothesisCardService) -> None:
    with pytest.raises(TracecatValidationError, match="T9999"):
        await service.create_card(_create("unknown", mitre_technique="T9999"))
    with pytest.raises(TracecatValidationError, match="impact"):
        await service.create_card(
            _create("wrong_tactic", mitre_tactic="impact", mitre_technique="T1059")
        )
    page = await service.list_cards(page=PageParams(limit=10))
    assert page.items == []


async def test_reserved_prefix_needs_the_content_pack(
    service: HypothesisCardService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )
    with pytest.raises(TracecatValidationError, match="reserved"):
        await service.create_card(_create("tc_mine"))

    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    card = await service.create_card(_create("tc_mine"))
    assert card.source == HypothesisCardSource.CUSTOM.value


async def test_list_filters_search_and_pagination(
    service: HypothesisCardService, session: AsyncSession, svc_role: Role
) -> None:
    await service.create_card(
        _create(
            "a_powershell",
            title="Encoded PowerShell",
            description="Base64 command line",
            mitre_tactic="execution",
            mitre_technique="T1059",
            level="high",
        )
    )
    await service.create_card(
        _create(
            "b_ransomware",
            title="Ransomware",
            description="Files encrypted for impact",
            mitre_tactic="impact",
            mitre_technique="T1486",
            level="critical",
            enabled=False,
        )
    )
    await service.create_card(
        _create("c_maintenance", title="Admin maintenance", kind="benign", level="low")
    )
    await _builtin(session, svc_role, "tc_builtin")

    async def slugs(**filters: Any) -> list[str]:
        page = await service.list_cards(page=PageParams(limit=50), **filters)
        return [item.slug for item in page.items]

    assert await slugs() == [
        "a_powershell",
        "b_ransomware",
        "c_maintenance",
        "tc_builtin",
    ]
    assert await slugs(mitre_tactic=MitreTactic.EXECUTION) == [
        "a_powershell",
        "tc_builtin",
    ]
    assert await slugs(mitre_technique="T1486") == ["b_ransomware"]
    assert await slugs(level=EvidenceLevel.LOW) == ["c_maintenance"]
    assert await slugs(enabled=False) == ["b_ransomware"]
    assert await slugs(source=HypothesisCardSource.BUILTIN) == ["tc_builtin"]
    assert await slugs(source=HypothesisCardSource.CUSTOM, enabled=True) == [
        "a_powershell",
        "c_maintenance",
    ]
    assert await slugs(search="powershell") == ["a_powershell", "tc_builtin"]
    assert await slugs(search="encoded base64") == ["a_powershell"]
    assert await slugs(search="RANSOMWARE") == ["b_ransomware"]
    assert await slugs(search="nothing-matches") == []
    assert await slugs(search="  ") == await slugs()

    first = await service.list_cards(page=PageParams(limit=3))
    assert [item.slug for item in first.items] == [
        "a_powershell",
        "b_ransomware",
        "c_maintenance",
    ]
    assert first.has_more is True
    assert first.total == 4
    filtered = await service.list_cards(
        page=PageParams(limit=1), source=HypothesisCardSource.CUSTOM
    )
    assert (len(filtered.items), filtered.total) == (1, 3)
    second = await service.list_cards(
        page=PageParams(limit=3, cursor=first.next_cursor)
    )
    assert [item.slug for item in second.items] == ["tc_builtin"]
    assert second.has_more is False


async def test_list_is_scoped_to_the_workspace(
    service: HypothesisCardService, session: AsyncSession, svc_role: Role
) -> None:
    card = await service.create_card(_create("mine"))
    other = HypothesisCardService(
        session=session,
        role=svc_role.model_copy(update={"workspace_id": uuid.uuid4()}),
    )
    assert (await other.list_cards(page=PageParams(limit=10))).items == []
    with pytest.raises(TracecatNotFoundError):
        await other.get_card(card.id)


async def test_update_custom_card(service: HypothesisCardService) -> None:
    card = await service.create_card(
        _create("phish", mitre_tactic="initial_access", mitre_technique="T1566")
    )
    updated = await service.update_card(
        card.id,
        HypothesisCardUpdate(
            title="Phishing link clicked",
            level=EvidenceLevel.HIGH,
            false_positives=["Awareness training"],
            enabled=False,
        ),
    )
    assert updated.title == "Phishing link clicked"
    assert updated.level == "high"
    assert updated.false_positives == ["Awareness training"]
    assert updated.enabled is False
    assert updated.mitre_technique == "T1566"

    # The technique is checked against the tactic the card keeps.
    with pytest.raises(TracecatValidationError):
        await service.update_card(
            "phish", HypothesisCardUpdate(mitre_technique="T1486")
        )
    with pytest.raises(TracecatValidationError):
        await service.update_card(
            "phish", HypothesisCardUpdate(mitre_tactic=MitreTactic.IMPACT)
        )
    with pytest.raises(TracecatValidationError):
        await service.update_card(
            "phish", HypothesisCardUpdate.model_validate({"title": None})
        )

    cleared = await service.update_card(
        "phish",
        HypothesisCardUpdate.model_validate(
            {"mitre_tactic": None, "mitre_technique": None}
        ),
    )
    assert cleared.mitre_tactic is None
    assert cleared.mitre_technique is None
    assert cleared.title == "Phishing link clicked"


async def test_builtin_card_can_only_be_enabled_or_disabled(
    service: HypothesisCardService, session: AsyncSession, svc_role: Role
) -> None:
    card = await _builtin(session, svc_role, "tc_builtin")

    disabled = await service.update_card(card.id, HypothesisCardUpdate(enabled=False))
    assert disabled.enabled is False
    enabled = await service.update_card(
        "tc_builtin", HypothesisCardUpdate(enabled=True)
    )
    assert enabled.enabled is True

    with pytest.raises(TracecatConflictError) as exc:
        await service.update_card(
            card.id, HypothesisCardUpdate(enabled=False, title="Changed")
        )
    assert exc.value.detail == {"code": "hypothesis_card_builtin", "fields": ["title"]}
    with pytest.raises(TracecatConflictError):
        await service.delete_card(card.id)

    await session.refresh(card)
    assert card.enabled is True
    assert card.title == "Encoded PowerShell command line"


async def test_builtin_card_level_can_only_move_to_or_from_decisive(
    service: HypothesisCardService,
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = await _builtin(session, svc_role, "tc_builtin")
    shipped = card.level
    assert shipped != EvidenceLevel.DECISIVE.value

    with pytest.raises(TracecatConflictError) as exc:
        await service.update_card(
            card.id, HypothesisCardUpdate(level=EvidenceLevel.INFORMATIONAL)
        )
    assert exc.value.detail == {"code": "hypothesis_card_builtin", "fields": ["level"]}

    decisive = await service.update_card(
        card.id, HypothesisCardUpdate(level=EvidenceLevel.DECISIVE)
    )
    assert decisive.level == EvidenceLevel.DECISIVE.value
    # Leaving decisive restores the shipped level, not the one the update names.
    monkeypatch.setattr(
        cards_service_module,
        "shipped_hypothesis_card_level",
        lambda slug: EvidenceLevel(shipped) if slug == "tc_builtin" else None,
    )
    restored = await service.update_card(
        card.id, HypothesisCardUpdate(level=EvidenceLevel.CRITICAL)
    )
    assert restored.level == shipped


async def test_delete_custom_card(service: HypothesisCardService) -> None:
    card = await service.create_card(_create("temporary"))
    await service.delete_card(card.id)
    with pytest.raises(TracecatNotFoundError):
        await service.get_card(card.id)
    with pytest.raises(TracecatNotFoundError):
        await service.delete_card(card.id)


_BUILTIN_CARDS_DIR = (
    Path(__file__).resolve().parents[2] / "content" / "builtin" / "hypothesis_cards"
)
# Queries a triage agent sent in a live run, with a card each should surface.
_AGENT_QUERIES: tuple[tuple[str, str], ...] = (
    ("port scan", "tc_t1590_proxy_pua_advanced_ip_scanner"),
    ("C2 beacon periodic", "tc_t1071_net_dns_mal_cobaltstrike"),
    ("data exfiltration large upload", "tc_t1567_proc_creation_win_pua_rclone"),
    ("nmap network service discovery", "tc_t1046_proc_creation_win_pua_nmap_zenmap"),
    ("vulnerability scanner authorised", "tc_benign_approved_vulnerability_scanner"),
)


async def _install_builtin_cards(session: AsyncSession, role: Role) -> int:
    documents = [
        yaml.safe_load(path.read_text())
        for path in sorted(_BUILTIN_CARDS_DIR.glob("*.yml"))
    ]
    session.add_all(
        HypothesisCard(
            workspace_id=role.workspace_id,
            slug=document["slug"],
            title=document["title"],
            description=document.get("description") or "",
            kind=document["kind"],
            mitre_tactic=document.get("mitre_tactic"),
            mitre_technique=document.get("mitre_technique"),
            level=document["level"],
            source=HypothesisCardSource.BUILTIN.value,
        )
        for document in documents
    )
    await session.commit()
    return len(documents)


async def test_agent_search_matches_any_word_and_ranks(
    service: HypothesisCardService, session: AsyncSession, svc_role: Role
) -> None:
    assert await _install_builtin_cards(session, svc_role) > 60

    for query, expected in _AGENT_QUERIES:
        # The listing search needs every word verbatim, so it finds nothing.
        listed = await service.list_cards(page=PageParams(limit=25), search=query)
        assert listed.items == [], query

        found = [card.slug for card in await service.search_cards(query=query)]
        assert found, query
        assert any(slug.startswith(expected) for slug in found[:5]), (query, found)

    # More matching words rank higher; a word inside "IP/Port" is found.
    ranked = await service.search_cards(query="port scanner")
    assert ranked[0].slug.startswith("tc_t1590_")
    # A partial word matches, and only enabled cards come back.
    beacons = await service.search_cards(query="beacon")
    assert [card.title for card in beacons] == ["Cobalt Strike DNS Beaconing"]
    await service.update_card(beacons[0].id, HypothesisCardUpdate(enabled=False))
    assert await service.search_cards(query="beacon") == []
    # The MITRE filters narrow a word search.
    discovery = await service.search_cards(
        query="scan", mitre_tactic=MitreTactic.RECONNAISSANCE
    )
    assert discovery and all(
        card.mitre_tactic == MitreTactic.RECONNAISSANCE for card in discovery
    )
    assert await service.search_cards(query="zzzqqq") == []
    # Query syntax and filler words are data, not operators.
    by_slug = await service.search_cards()
    assert await service.search_cards(query="the & | ! :* ( of") == by_slug
    assert len(await service.search_cards(limit=7)) == 7


def test_card_search_words_are_plain_and_capped() -> None:
    assert card_search_words("C2 beacon, the PERIODIC beacon!") == [
        "c2",
        "beacon",
        "periodic",
    ]
    assert card_search_words("a:* | b' -- x") == []
    assert len(card_search_words(" ".join(f"word{i}" for i in range(40)))) == 12
    assert card_search_words(None) == []
