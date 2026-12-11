"""Matching data: every models.dev provider row and base model, with provider logos.

API and MCP code read these files to match a model a user names; the runtime
never lists or seeds them.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

import defusedxml.ElementTree as defused_element_tree
import orjson
from defusedxml import DefusedXmlException

from scripts.platform_catalog_models_dev import (
    ModelFacts,
    ModelsDevProvider,
    ModelsDevSnapshot,
)
from scripts.platform_catalog_pricing import (
    MatchingPrice,
    UnsupportedPriceError,
    matching_price,
)

MATCHING_DIR = (
    Path(__file__).resolve().parents[1]
    / "tracecat"
    / "agent"
    / "platform_catalog_matching"
)
BASE_MODELS_PATH = MATCHING_DIR / "base_models.json"
MATCHING_PROVIDERS_DIR = MATCHING_DIR / "providers"
PROVIDER_LOGOS_DIR = MATCHING_DIR / "logos"

_SVG_NAMESPACE = "{http://www.w3.org/2000/svg}"
# Case-sensitive SVG 1.1 and SVG 2 element names, less script, style, image,
# foreignObject and the animation elements, which run script or rewrite attributes.
_ALLOWED_SVG_ELEMENTS = frozenset(
    {
        "a",
        "altGlyph",
        "altGlyphDef",
        "altGlyphItem",
        "circle",
        "clipPath",
        "color-profile",
        "cursor",
        "defs",
        "desc",
        "ellipse",
        "feBlend",
        "feColorMatrix",
        "feComponentTransfer",
        "feComposite",
        "feConvolveMatrix",
        "feDiffuseLighting",
        "feDisplacementMap",
        "feDistantLight",
        "feDropShadow",
        "feFlood",
        "feFuncA",
        "feFuncB",
        "feFuncG",
        "feFuncR",
        "feGaussianBlur",
        "feImage",
        "feMerge",
        "feMergeNode",
        "feMorphology",
        "feOffset",
        "fePointLight",
        "feSpecularLighting",
        "feSpotLight",
        "feTile",
        "feTurbulence",
        "filter",
        "font",
        "font-face",
        "font-face-format",
        "font-face-name",
        "font-face-src",
        "font-face-uri",
        "g",
        "glyph",
        "glyphRef",
        "hkern",
        "line",
        "linearGradient",
        "marker",
        "mask",
        "metadata",
        "missing-glyph",
        "mpath",
        "path",
        "pattern",
        "polygon",
        "polyline",
        "radialGradient",
        "rect",
        "stop",
        "svg",
        "switch",
        "symbol",
        "text",
        "textPath",
        "title",
        "tref",
        "tspan",
        "use",
        "view",
        "vkern",
    }
)
# Lowercase attribute names that load a resource.
_RESOURCE_ATTRIBUTES = frozenset({"src", "data"})
# The leading XML declaration; ElementTree drops every processing instruction.
_XML_DECLARATION = re.compile(rb"\A(?:\xef\xbb\xbf)?<\?xml(?:\s[^?]*)?\?>")
_DECLARED_ENCODING = re.compile(rb"\sencoding\s*=\s*[\"']([^\"']*)[\"']")
# A CSS ``url(`` or ``src(`` and the first character it points at.
_CSS_URL = re.compile(r"(?:url|src)\(\s*['\"]?\s*(.?)", re.IGNORECASE)
# CSS functions that load or paint an image, which no logo needs.
_CSS_IMAGE_FUNCTION = re.compile(
    r"(?:image-set|image|cross-fade|element)\s*\(", re.IGNORECASE
)


class CatalogCheckError(ValueError):
    """Listed rows or override entries that fail the catalog's checks."""


def raise_catalog_problems(problems: Mapping[str, Collection[Any]]) -> None:
    """Raise one error naming every problem that has entries."""
    if failures := [
        f"{problem}: {sorted(entries)}"
        for problem, entries in problems.items()
        if entries
    ]:
        raise CatalogCheckError("; ".join(failures))


class UnsafeProviderLogoError(ValueError):
    """A provider logo the generator refuses to bundle."""

    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(
            f"Provider {provider!r} logo.svg is unsafe to bundle: {reason}"
        )


@dataclass(frozen=True, slots=True)
class MatchingRow:
    """One provider model with its full facts and its default request's rates."""

    id: str
    base_model: str | None
    price: MatchingPrice | None
    # Why the generator could not read the row's price; ``price`` is then None.
    price_unsupported: str | None
    facts: ModelFacts


@dataclass(frozen=True, slots=True)
class MatchingProvider:
    """One models.dev provider's rows and its bundled logo."""

    provider: ModelsDevProvider
    rows: list[MatchingRow]
    logo: bytes | None


@dataclass(frozen=True, slots=True)
class MatchingData:
    """Every models.dev base model and provider row, for matching only."""

    base_models: dict[str, ModelFacts]
    providers: dict[str, MatchingProvider]

    def unsupported_price_rows(self) -> dict[str, str]:
        """Each ``provider/model`` whose price the generator could not read, with why."""
        return {
            f"{provider}/{row.id}": row.price_unsupported
            for provider, document in self.providers.items()
            for row in document.rows
            if row.price_unsupported is not None
        }


def _unsafe_attribute_reason(tag: str, attribute: str, value: str) -> str | None:
    name = attribute.rpartition("}")[2].lower()
    if name.startswith("on"):
        return f"{attribute} attribute on <{tag}>"
    if name in _RESOURCE_ATTRIBUTES:
        return f"{attribute} attribute on <{tag}> loads a resource"
    # xml:base can resolve a fragment href against an outside document.
    if name == "base":
        return f"{attribute} attribute on <{tag}> changes where references resolve"
    if name == "href" and not value.startswith("#"):
        return f"{attribute} on <{tag}> points outside the document"
    # A CSS escape can spell url( so the check below would miss it.
    if "\\" in value:
        return f"{attribute} on <{tag}> has a backslash escape"
    if any(match[1] != "#" for match in _CSS_URL.finditer(value)):
        return f"{attribute} on <{tag}> has a url() or src() outside the document"
    if _CSS_IMAGE_FUNCTION.search(value):
        return f"{attribute} on <{tag}> has a CSS image function"
    return None


def unsafe_svg_reason(svg: bytes) -> str | None:
    """Why an SVG could run script or load anything outside itself; None when safe."""
    # Other encodings hide processing instructions from the byte check below;
    # ASCII-only UTF-16/32 decodes as UTF-8 but always contains a zero byte.
    try:
        svg.decode("utf-8")
    except UnicodeDecodeError:
        return "not UTF-8"
    if b"\x00" in svg:
        return "not UTF-8"
    declaration = _XML_DECLARATION.match(svg)
    if (
        declaration is not None
        and (encoding := _DECLARED_ENCODING.search(declaration[0])) is not None
        and encoding[1].lower() != b"utf-8"
    ):
        return f"declares the {encoding[1].decode()} encoding"
    if b"<?" in svg[declaration.end() if declaration else 0 :]:
        return "processing instruction other than the XML declaration"
    try:
        root = defused_element_tree.fromstring(svg, forbid_dtd=True)
    except (DefusedXmlException, ParseError) as error:
        return f"not plain XML without a DTD ({error!r})"
    for element in root.iter():
        namespace, _, tag = element.tag.rpartition("}")
        if f"{namespace}}}" != _SVG_NAMESPACE:
            return f"<{element.tag}> element outside the SVG namespace"
        if tag not in _ALLOWED_SVG_ELEMENTS:
            return f"<{tag}> element is not an allowed SVG element"
        for attribute, value in element.attrib.items():
            if reason := _unsafe_attribute_reason(tag, attribute, value):
                return reason
    return None


def _bundled_logo(provider: str, logo: bytes | None) -> bytes | None:
    if logo is not None and (reason := unsafe_svg_reason(logo)) is not None:
        raise UnsafeProviderLogoError(provider, reason)
    return logo


def build_matching_data(
    snapshot: ModelsDevSnapshot,
    excluded_logos: Collection[str],
    known_unsupported_prices: Collection[str],
    as_of: date,
) -> MatchingData:
    """Every base model and provider row of models.dev, with each provider's logo.

    Matching applies no agent model rule. A row whose price the generator
    cannot read keeps a null price and the reason, so generation never stops.
    Logo exclusions and known unsupported prices (``provider/model``) must
    still name what they expect.
    """
    providers: dict[str, MatchingProvider] = {}
    for provider, directory in snapshot.providers.items():
        rows: list[MatchingRow] = []
        for provider_model in directory.models:
            try:
                price = matching_price(provider_model.model.cost, as_of)
                unsupported = None
            except UnsupportedPriceError as error:
                price, unsupported = None, str(error)
            rows.append(
                MatchingRow(
                    id=provider_model.model_name,
                    base_model=provider_model.base_model,
                    price=price,
                    price_unsupported=unsupported,
                    facts=ModelFacts.from_model(provider_model.model),
                )
            )
        providers[provider] = MatchingProvider(
            provider=directory.provider,
            rows=rows,
            logo=None
            if provider in excluded_logos
            else _bundled_logo(provider, directory.logo),
        )
    matching = MatchingData(
        base_models={
            base_model: ModelFacts.from_model(model)
            for base_model, model in snapshot.base_models.items()
        },
        providers=providers,
    )
    logos = {
        provider: snapshot.providers[provider].logo
        for provider in excluded_logos
        if provider in snapshot.providers
    }
    row_keys = {
        f"{provider}/{row.id}"
        for provider, document in providers.items()
        for row in document.rows
    }
    raise_catalog_problems(
        {
            "Logo exclusions name unknown providers": set(excluded_logos)
            - snapshot.providers.keys(),
            "Logo exclusions name providers without a logo": {
                provider for provider, logo in logos.items() if logo is None
            },
            "Logo exclusions name safe logos": {
                provider
                for provider, logo in logos.items()
                if logo is not None and unsafe_svg_reason(logo) is None
            },
            "Unsupported prices name unknown rows": set(known_unsupported_prices)
            - row_keys,
            "Unsupported prices name rows whose price now maps": (
                set(known_unsupported_prices) & row_keys
            )
            - matching.unsupported_price_rows().keys(),
        }
    )
    return matching


def _render_one_entry_per_line(
    opening: bytes, entries: Iterable[bytes], closing: bytes
) -> bytes:
    """Compact JSON with one entry per line, so a models.dev update diffs row by row."""
    return opening + b"\n" + b",\n".join(entries) + b"\n" + closing + b"\n"


def _row_document(
    row: MatchingRow, base_models: Mapping[str, Mapping[str, object]]
) -> dict[str, object]:
    """A row's id, base model and price, then only the facts that differ from its base model."""
    facts = row.facts.model_dump(mode="json")
    if row.base_model is not None:
        base_facts = base_models[row.base_model]
        facts = {
            field: value for field, value in facts.items() if base_facts[field] != value
        }
    document: dict[str, object] = {
        "id": row.id,
        "base_model": row.base_model,
        "price": None if row.price is None else row.price.document(),
    }
    if row.price_unsupported is not None:
        document["price_unsupported"] = row.price_unsupported
    return document | facts


def render_matching_data(matching: MatchingData) -> dict[Path, bytes]:
    """Each matching file's path and content, logos included."""
    base_models = {
        base_model: facts.model_dump(mode="json")
        for base_model, facts in matching.base_models.items()
    }
    files = {
        BASE_MODELS_PATH: _render_one_entry_per_line(
            b"{",
            (
                orjson.dumps(base_model)
                + b": "
                + orjson.dumps({"lab": base_model.split("/", 1)[0], **facts})
                for base_model, facts in base_models.items()
            ),
            b"}",
        )
    }
    for provider, document in matching.providers.items():
        metadata = {
            "name": document.provider.name,
            "api": document.provider.api,
            "has_logo": document.logo is not None,
        }
        files[MATCHING_PROVIDERS_DIR / f"{provider}.json"] = _render_one_entry_per_line(
            b'{"provider": ' + orjson.dumps(metadata) + b', "models": [',
            (orjson.dumps(_row_document(row, base_models)) for row in document.rows),
            b"]}",
        )
        if document.logo is not None:
            files[PROVIDER_LOGOS_DIR / f"{provider}.svg"] = document.logo
    return files
