"""Matching data: every models.dev provider row and base model, with provider logos."""

from pathlib import Path
from typing import Any

import orjson
import pytest

from scripts.generate_platform_catalog import (
    BASE_MODELS_PATH,
    MATCHING_PROVIDERS_DIR,
    PROVIDER_LOGOS_DIR,
    CatalogCheckError,
    MatchingData,
    MatchingRow,
    ModelFacts,
    UnsafeProviderLogoError,
    build_matching_data,
    load_models_dev,
    load_overrides,
    render_matching_data,
    unsafe_svg_reason,
)
from tests.support.models_dev_tree import (
    AS_OF,
    NO_REASONING,
    NO_REASONING_PRICE,
    SAFE_LOGO,
    SCRIPT_LOGO,
    SVG_OPEN,
    UNPRICED,
    replaced,
)

_PLAIN_FACTS: dict[str, Any] = {
    "name": None,
    "type": "chat",
    "context_window": 200_000,
    "input_limit": None,
    "output_limit": 64_000,
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "supports_tools": True,
    "supports_tool_choice": False,
    "supports_structured_output": False,
    "supports_reasoning": False,
    "reasoning_levels": ["off"],
    "default_reasoning_level": None,
}
_OMEGA_PRICE = {
    "cache_creation_input_token_cost": 3.125e-06,
    "cache_read_input_token_cost": 2.5e-07,
    "cache_read_input_token_cost_above_200k_tokens": 5e-07,
    "input_cost_per_token": 2.5e-06,
    "input_cost_per_token_above_200k_tokens": 5e-06,
    "output_cost_per_token": 1.5e-05,
    "output_cost_per_token_above_200k_tokens": 2.25e-05,
}
_ROW_KEYS = frozenset({"id", "base_model", "price", "price_unsupported"})
_NOT_PLAIN_XML = "not plain XML without a DTD"
_XHTML = 'xmlns="http://www.w3.org/1999/xhtml"'
_SVG_NS = 'xmlns="http://www.w3.org/2000/svg"'
# An input override on a condition the generator cannot read.
_ODD_PRICE = (
    NO_REASONING
    + '\n[[cost.text.input.overrides]]\nwhen = { mode = { equals = "pro" } }\nprice = 1\n'
)

pytest_plugins = ["tests.support.models_dev_tree"]


def _build(
    models_dev_dir: Path,
    excluded_logos: tuple[str, ...] = (),
    known_unsupported_prices: tuple[str, ...] = (),
) -> MatchingData:
    return build_matching_data(
        load_models_dev(models_dev_dir, {}),
        excluded_logos,
        known_unsupported_prices,
        AS_OF,
    )


def _rows(matching: MatchingData, provider: str) -> dict[str, MatchingRow]:
    return {row.id: row for row in matching.providers[provider].rows}


def _price(row: MatchingRow) -> dict[str, object] | None:
    return None if row.price is None else row.price.document()


def _acme_model(models_dev_dir: Path, name: str, content: str) -> None:
    (models_dev_dir / "providers/acme-router/models" / f"{name}.toml").write_text(
        content
    )


def test_base_models_keep_their_lab_facts(models_dev: Path) -> None:
    matching = _build(models_dev)

    assert {
        base_model: facts.model_dump(mode="json")
        for base_model, facts in matching.base_models.items()
    } == {
        "openai/omega-1": {
            "name": "Omega 1",
            "type": "chat",
            "context_window": 400_000,
            "input_limit": 272_000,
            "output_limit": 128_000,
            "input_modalities": ["text", "image/png", "application/pdf"],
            "output_modalities": ["text"],
            "supports_tools": True,
            "supports_tool_choice": False,
            "supports_structured_output": False,
            "supports_reasoning": True,
            "reasoning_levels": None,
            "default_reasoning_level": None,
        },
        "otherlab/guest-1": _PLAIN_FACTS,
    }


def test_matching_keeps_every_provider_with_its_logo(models_dev: Path) -> None:
    matching = _build(models_dev)

    assert matching.providers.keys() == {
        "acme-router",
        "anthropic",
        "google",
        "mistral",
        "openai",
    }
    acme_router = matching.providers["acme-router"]
    assert (acme_router.provider.name, acme_router.provider.api) == (
        "Acme Router",
        "https://acme.example/v1",
    )
    assert acme_router.logo == SAFE_LOGO.encode()
    assert matching.providers["openai"].logo is None


def test_rows_keep_full_facts_and_the_merged_price(models_dev: Path) -> None:
    rows = _rows(_build(models_dev), "acme-router")

    omega = rows["openai/omega-1"]
    assert (omega.base_model, _price(omega)) == ("openai/omega-1", _OMEGA_PRICE)
    # The lab file, the provider file on top, limit.input omitted.
    assert omega.facts.model_dump(mode="json") == {
        "name": "Omega 1",
        "type": "chat",
        "context_window": 400_000,
        "input_limit": None,
        "output_limit": 64_000,
        "input_modalities": ["text", "image/png", "application/pdf"],
        "output_modalities": ["text"],
        "supports_tools": True,
        "supports_tool_choice": True,
        "supports_structured_output": True,
        "supports_reasoning": True,
        "reasoning_levels": ["off", "low", "high"],
        "default_reasoning_level": "off",
    }
    # Embedding models are kept, typed as models.dev types them.
    embed = rows["embed-1"]
    assert (embed.price, embed.facts.type) == (None, "embedding")


def test_zero_default_rates_are_unpriced(models_dev: Path) -> None:
    _acme_model(
        models_dev,
        "free-1",
        replaced(
            replaced(NO_REASONING, "price = 3\n", "price = 0\n"),
            "price = 15",
            "price = 0",
        ),
    )
    _acme_model(
        models_dev,
        "cache-free-1",
        replaced(NO_REASONING, "price = 3\n", "price = 3\ncache = { read = 0 }\n"),
    )

    rows = _rows(_build(models_dev), "acme-router")

    assert rows["free-1"].price is None
    assert _price(rows["cache-free-1"]) == NO_REASONING_PRICE


def test_matching_keeps_rows_the_listed_catalog_rejects(models_dev: Path) -> None:
    _acme_model(models_dev, "unpriced-1", UNPRICED)
    _acme_model(
        models_dev,
        "old-1",
        replaced(NO_REASONING, "schema = 2\n", 'schema = 2\nstatus = "deprecated"\n'),
    )

    rows = _rows(_build(models_dev), "acme-router")

    assert rows["unpriced-1"].price is None
    assert _price(rows["old-1"]) == NO_REASONING_PRICE


def test_unreadable_price_fails_open_with_its_reason(models_dev: Path) -> None:
    _acme_model(models_dev, "odd-1", _ODD_PRICE)

    matching = _build(models_dev)

    odd = _rows(matching, "acme-router")["odd-1"]
    assert odd.price is None
    assert odd.facts == ModelFacts.model_validate(_PLAIN_FACTS)
    assert matching.unsupported_price_rows() == {
        "acme-router/odd-1": "Unsupported price condition {'mode': {'equals': 'pro'}}"
    }
    [document] = [
        row
        for row in orjson.loads(
            render_matching_data(matching)[MATCHING_PROVIDERS_DIR / "acme-router.json"]
        )["models"]
        if row["id"] == "odd-1"
    ]
    assert document["price_unsupported"] == odd.price_unsupported


def test_rendered_rows_store_facts_as_deltas_from_their_base_model(
    models_dev: Path,
) -> None:
    matching = _build(models_dev)

    files = render_matching_data(matching)

    base_models = orjson.loads(files[BASE_MODELS_PATH])
    assert base_models["otherlab/guest-1"] == {"lab": "otherlab", **_PLAIN_FACTS}
    acme_rows = orjson.loads(files[MATCHING_PROVIDERS_DIR / "acme-router.json"])[
        "models"
    ]
    omega = next(row for row in acme_rows if row["id"] == "openai/omega-1")
    assert omega == {
        "id": "openai/omega-1",
        "base_model": "openai/omega-1",
        "price": _OMEGA_PRICE,
        "input_limit": None,
        "output_limit": 64_000,
        "supports_tool_choice": True,
        "supports_structured_output": True,
        "reasoning_levels": ["off", "low", "high"],
        "default_reasoning_level": "off",
    }
    # A row without a base model carries its full facts.
    small = next(row for row in acme_rows if row["id"] == "small-1")
    assert small == {
        "id": "small-1",
        "base_model": None,
        "price": NO_REASONING_PRICE,
        **_PLAIN_FACTS,
        "context_window": 32_000,
    }


def test_rendered_rows_rebuild_their_full_facts(models_dev: Path) -> None:
    matching = _build(models_dev)
    files = render_matching_data(matching)
    base_models = orjson.loads(files[BASE_MODELS_PATH])

    for provider, document in matching.providers.items():
        rendered = orjson.loads(files[MATCHING_PROVIDERS_DIR / f"{provider}.json"])
        for row, stored in zip(document.rows, rendered["models"], strict=True):
            base_model = stored["base_model"]
            inherited = (
                {}
                if base_model is None
                else {k: v for k, v in base_models[base_model].items() if k != "lab"}
            )
            own = {k: v for k, v in stored.items() if k not in _ROW_KEYS}
            assert ModelFacts.model_validate(inherited | own) == row.facts


def test_matching_files_hold_one_entry_per_line(models_dev: Path) -> None:
    matching = _build(models_dev)

    files = render_matching_data(matching)

    acme_file = files[MATCHING_PROVIDERS_DIR / "acme-router.json"]
    assert orjson.loads(acme_file)["provider"] == {
        "name": "Acme Router",
        "api": "https://acme.example/v1",
        "has_logo": True,
    }
    assert acme_file.count(b"\n") == len(matching.providers["acme-router"].rows) + 2
    assert files[PROVIDER_LOGOS_DIR / "acme-router.svg"] == SAFE_LOGO.encode()
    assert PROVIDER_LOGOS_DIR / "openai.svg" not in files


def test_known_unsupported_price_stays_null(models_dev: Path) -> None:
    _acme_model(models_dev, "odd-1", _ODD_PRICE)

    matching = _build(models_dev, known_unsupported_prices=("acme-router/odd-1",))

    assert _rows(matching, "acme-router")["odd-1"].price is None
    assert matching.unsupported_price_rows().keys() == {"acme-router/odd-1"}


@pytest.mark.parametrize(
    ("excluded_logos", "known_unsupported_prices", "match"),
    [
        pytest.param(
            ("missing-router",),
            (),
            r"Logo exclusions name unknown providers: \['missing-router'\]",
            id="logo-exclusion-unknown-provider",
        ),
        pytest.param(
            ("openai",),
            (),
            r"Logo exclusions name providers without a logo: \['openai'\]",
            id="logo-exclusion-without-logo",
        ),
        pytest.param(
            ("acme-router",),
            (),
            r"Logo exclusions name safe logos: \['acme-router'\]",
            id="logo-exclusion-safe-logo",
        ),
        pytest.param(
            (),
            ("acme-router/missing-1",),
            r"Unsupported prices name unknown rows: \['acme-router/missing-1'\]",
            id="unsupported-price-unknown-row",
        ),
        pytest.param(
            (),
            ("acme-router/small-1",),
            r"Unsupported prices name rows whose price now maps: \['acme-router/small-1'\]",
            id="unsupported-price-now-maps",
        ),
    ],
)
def test_matching_overrides_must_name_what_they_expect(
    models_dev: Path,
    excluded_logos: tuple[str, ...],
    known_unsupported_prices: tuple[str, ...],
    match: str,
) -> None:
    with pytest.raises(CatalogCheckError, match=match):
        _build(models_dev, excluded_logos, known_unsupported_prices)


def test_matching_override_problems_share_one_error(models_dev: Path) -> None:
    with pytest.raises(CatalogCheckError) as error:
        _build(models_dev, ("acme-router",), ("acme-router/small-1",))

    assert "Logo exclusions name safe logos" in str(error.value)
    assert "Unsupported prices name rows whose price now maps" in str(error.value)


def test_committed_matching_rows_have_readable_prices() -> None:
    provider_files = sorted(MATCHING_PROVIDERS_DIR.glob("*.json"))
    assert provider_files, f"No matching data under {MATCHING_PROVIDERS_DIR}"
    assert BASE_MODELS_PATH.exists()
    unsupported = {
        f"{path.stem}/{row['id']}": row["price_unsupported"]
        for path in provider_files
        for row in orjson.loads(path.read_bytes())["models"]
        if "price_unsupported" in row
    }
    known = load_overrides().known_unsupported_prices

    assert unsupported.keys() <= known, (
        "The generator cannot read these models.dev prices; map the new price"
        " shapes in scripts/generate_platform_catalog.py: "
        f"{ {key: unsupported[key] for key in unsupported.keys() - known} }"
    )
    assert known <= unsupported.keys(), (
        "These [[unsupported_price]] entries now map; remove them: "
        f"{sorted(known - unsupported.keys())}"
    )


@pytest.mark.parametrize(
    ("svg", "reason"),
    [
        pytest.param(SCRIPT_LOGO, "<script>", id="script"),
        pytest.param(
            f"{SVG_OPEN}<foreignObject><div/></foreignObject></svg>",
            "<foreignObject>",
            id="foreign-object",
        ),
        pytest.param(
            f"{SVG_OPEN}<foreignobject><div/></foreignobject></svg>",
            "<foreignobject>",
            id="foreign-object-lowercase",
        ),
        pytest.param(
            f"{SVG_OPEN}<style>rect {{}}</style></svg>", "<style>", id="style"
        ),
        pytest.param(f'{SVG_OPEN}<image width="1"/></svg>', "<image>", id="image"),
        pytest.param(
            f'{SVG_OPEN}<animate attributeName="href" to="x"/></svg>',
            "<animate>",
            id="animate",
        ),
        pytest.param(
            f'{SVG_OPEN}<ANIMATE attributeName="href" to="x"/></svg>',
            "<ANIMATE>",
            id="animate-uppercase",
        ),
        pytest.param(
            f'{SVG_OPEN}<set attributeName="href" to="x"/></svg>', "<set>", id="set"
        ),
        pytest.param(
            f'{SVG_OPEN}<rect onClick="alert(1)"/></svg>',
            "onClick attribute",
            id="on-attribute",
        ),
        pytest.param(
            f'{SVG_OPEN}<a href="javascript:alert(1)"><rect/></a></svg>',
            "href on <a> points outside",
            id="external-href",
        ),
        pytest.param(
            f'{SVG_OPEN}<a HREF="javascript:alert(1)"><rect/></a></svg>',
            "HREF on <a> points outside",
            id="external-href-uppercase",
        ),
        pytest.param(
            f'{SVG_OPEN}<use xlink:href="https://example.com/a.svg#mark"/></svg>',
            "href on <use> points outside",
            id="external-xlink-href",
        ),
        pytest.param(
            f'<?xml-stylesheet type="text/css" href="https://example.com/x.css"?>{SVG_OPEN}</svg>',
            "processing instruction",
            id="stylesheet-instruction",
        ),
        pytest.param(
            f'<?xml version="1.0"?>{SVG_OPEN}<?xml-stylesheet href="x.xsl"?></svg>',
            "processing instruction",
            id="instruction-after-declaration",
        ),
        pytest.param(
            f'{SVG_OPEN}<rect style="fill:url(https://example.com/p.svg#a)"/></svg>',
            "style on <rect> has a url()",
            id="style-url",
        ),
        pytest.param(
            f"{SVG_OPEN}<rect fill=\"URL( 'https://example.com/p.svg#a' )\"/></svg>",
            "fill on <rect> has a url()",
            id="presentation-url",
        ),
        pytest.param(
            f'{SVG_OPEN}<rect style="fill:u\\72l(https://example.com/p.svg)"/></svg>',
            "backslash escape",
            id="escaped-url",
        ),
        pytest.param(
            f'{SVG_OPEN}<rect src="https://example.com/t.gif"/></svg>',
            "src attribute",
            id="src-attribute",
        ),
        pytest.param(
            f'{SVG_OPEN}<rect data="https://example.com/x.svg"/></svg>',
            "data attribute",
            id="data-attribute",
        ),
        pytest.param(
            f'{SVG_OPEN}<g xml:base="https://example.com/"><use href="#mark"/></g></svg>',
            "changes where references resolve",
            id="xml-base",
        ),
        pytest.param(
            f'{SVG_OPEN}<img {_XHTML} src="https://example.com/t.gif"/></svg>',
            "xhtml}img> element outside the SVG namespace",
            id="xhtml-img",
        ),
        pytest.param(
            f'{SVG_OPEN}<iframe {_XHTML} src="https://example.com"/></svg>',
            "xhtml}iframe> element outside the SVG namespace",
            id="xhtml-iframe",
        ),
        pytest.param(
            f"<html {_XHTML}><body/></html>",
            "xhtml}html> element outside the SVG namespace",
            id="xhtml-root",
        ),
        pytest.param("<svg/>", "<svg> element outside the SVG namespace", id="no-ns"),
        pytest.param(
            f'{SVG_OPEN}<img srcset="https://example.com/t.gif 1x"/></svg>',
            "<img> element is not an allowed SVG element",
            id="svg-namespace-img",
        ),
        pytest.param(
            f'{SVG_OPEN}<meta http-equiv="refresh" content="0"/></svg>',
            "<meta> element is not an allowed SVG element",
            id="svg-namespace-meta",
        ),
        pytest.param(
            f'{SVG_OPEN}<animateTransform attributeName="href" values="x"/></svg>',
            "<animateTransform> element is not an allowed SVG element",
            id="animate-transform",
        ),
        pytest.param(
            f"<svg {_SVG_NS} style=\"background:image-set('https://example.com/x.png' 1x)\"/>",
            "style on <svg> has a CSS image function",
            id="image-set",
        ),
        pytest.param(
            f'{SVG_OPEN}<rect style="fill:-WEBKIT-CROSS-FADE(a, b, 50%)"/></svg>',
            "style on <rect> has a CSS image function",
            id="cross-fade-uppercase",
        ),
        pytest.param(
            f"{SVG_OPEN}<rect style=\"mask:src('https://example.com/m.svg')\"/></svg>",
            "style on <rect> has a url() or src()",
            id="css-src",
        ),
        pytest.param(
            f'<?xml version="1.0" encoding="UTF-7"?>{SVG_OPEN}</svg>',
            "declares the UTF-7 encoding",
            id="declared-encoding",
        ),
        pytest.param(
            f'<!DOCTYPE svg [<!ENTITY mark "x">]>{SVG_OPEN}&mark;</svg>',
            _NOT_PLAIN_XML,
            id="entity",
        ),
        pytest.param(
            f'<!DOCTYPE svg SYSTEM "https://example.com/svg.dtd">{SVG_OPEN}</svg>',
            _NOT_PLAIN_XML,
            id="dtd",
        ),
        pytest.param("<svg>", _NOT_PLAIN_XML, id="not-xml"),
    ],
)
def test_unsafe_svg_constructs_are_rejected(svg: str, reason: str) -> None:
    assert reason in (unsafe_svg_reason(svg.encode()) or "")


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32"])
def test_svg_that_is_not_utf8_is_rejected(encoding: str) -> None:
    svg = f'<?xml-stylesheet href="https://example.com/x.css"?>{SVG_OPEN}</svg>'

    assert unsafe_svg_reason(svg.encode(encoding)) == "not UTF-8"


@pytest.mark.parametrize(
    "svg",
    [
        pytest.param(SAFE_LOGO, id="same-document-href"),
        pytest.param(
            f'<?xml version="1.0" encoding="UTF-8"?>\n{SVG_OPEN}<rect fill="url(#mark)"/></svg>',
            id="declaration-and-local-url",
        ),
    ],
)
def test_same_document_references_are_safe(svg: str) -> None:
    assert unsafe_svg_reason(svg.encode()) is None


def test_unsafe_logo_fails_the_generator_naming_its_provider(
    models_dev: Path,
) -> None:
    (models_dev / "providers/acme-router/logo.svg").write_text(SCRIPT_LOGO)

    with pytest.raises(UnsafeProviderLogoError, match="'acme-router'"):
        _build(models_dev)


def test_excluded_logo_is_not_bundled(models_dev: Path) -> None:
    (models_dev / "providers/acme-router/logo.svg").write_text(SCRIPT_LOGO)

    matching = _build(models_dev, excluded_logos=("acme-router",))

    assert matching.providers["acme-router"].logo is None
    acme_file = render_matching_data(matching)[
        MATCHING_PROVIDERS_DIR / "acme-router.json"
    ]
    assert orjson.loads(acme_file)["provider"]["has_logo"] is False
