"""Canonical forms and matching rules for knowledge entities.

An entity matches only by its canonical value: no substring matching. The two
exceptions are an IP address inside a stored ``cidr`` of the same family, and
a domain or host under a stored ``*.`` wildcard, on a label boundary.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass

from tracecat.knowledge.constants import (
    MIN_ENTITY_CHARS,
    MIN_IPV4_PREFIX,
    MIN_IPV6_PREFIX,
)
from tracecat.knowledge.enums import KnowledgeEntityType

_WILDCARD = "*."
_NAME_TYPES = (KnowledgeEntityType.DOMAIN, KnowledgeEntityType.HOST)
_QUERY_TYPES = tuple(
    kind
    for kind in KnowledgeEntityType
    if kind not in (KnowledgeEntityType.IP, KnowledgeEntityType.CIDR)
)


@dataclass(frozen=True, slots=True)
class EntityQuery:
    """What one value passed to a search can match."""

    raw: str
    exact: tuple[tuple[KnowledgeEntityType, str], ...]
    """``(type, canonical value)`` pairs to look up as they are stored."""
    ip: str | None = None
    """Canonical address to test against stored networks."""


def _unmap(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def canonical_ip(value: str) -> str | None:
    """Return the canonical address, with IPv4-mapped IPv6 as IPv4, or None."""
    try:
        return str(_unmap(ipaddress.ip_address(value.strip())))
    except ValueError:
        return None


def _canonical_network(value: str) -> str:
    try:
        network = ipaddress.ip_network(value.strip(), strict=False)
    except ValueError as e:
        raise ValueError(f"'{value}' is not a network in CIDR notation") from e
    if (
        isinstance(network, ipaddress.IPv6Network)
        and network.network_address.ipv4_mapped is not None
        and network.prefixlen >= 96
    ):
        network = ipaddress.IPv4Network(
            (int(network.network_address.ipv4_mapped), network.prefixlen - 96)
        )
    minimum = MIN_IPV4_PREFIX if network.version == 4 else MIN_IPV6_PREFIX
    if network.prefixlen < minimum:
        raise ValueError(
            f"'{value}' is too broad: an IPv{network.version} network needs a "
            f"prefix of /{minimum} or longer"
        )
    return str(network)


def _canonical_name(value: str) -> str:
    """Lowercase, IDNA-encode and strip the trailing dot of a DNS name."""
    name = value.strip().rstrip(".").lower()
    wildcard = name.startswith(_WILDCARD)
    labels = name.removeprefix(_WILDCARD)
    if not labels or "*" in labels:
        raise ValueError(
            f"'{value}': the only wildcard allowed is a leading '*.' label"
        )
    try:
        encoded = labels.encode("idna").decode("ascii")
    except UnicodeError as e:
        raise ValueError(f"'{value}' is not a valid name") from e
    if wildcard and "." not in encoded:
        raise ValueError(
            f"'{value}' is too broad: a wildcard needs at least two labels after '*.'"
        )
    return f"{_WILDCARD}{encoded}" if wildcard else encoded


def canonical_entity(kind: KnowledgeEntityType, value: str) -> str:
    """Return the stored form of an entity value.

    Raises:
        ValueError: The value is not valid for its type, or is over-broad.
    """
    match kind:
        case KnowledgeEntityType.IP:
            if (address := canonical_ip(value)) is None:
                raise ValueError(f"'{value}' is not an IP address")
            return address
        case KnowledgeEntityType.CIDR:
            return _canonical_network(value)
        case KnowledgeEntityType.DOMAIN | KnowledgeEntityType.HOST:
            canonical = _canonical_name(value)
        case KnowledgeEntityType.URL:
            canonical = value.strip()
        case _:
            canonical = value.strip().casefold()
    if len(canonical.removeprefix(_WILDCARD)) < MIN_ENTITY_CHARS:
        raise ValueError(
            f"'{value}' is too short: an entity needs at least "
            f"{MIN_ENTITY_CHARS} characters"
        )
    return canonical


def _wildcards(name: str) -> list[str]:
    """Wildcards a name falls under: ``a.b.example.com`` gives ``*.b.example.com``
    and ``*.example.com``. A name never falls under its own wildcard."""
    labels = name.split(".")
    return [
        f"{_WILDCARD}{'.'.join(labels[start:])}" for start in range(1, len(labels) - 1)
    ]


def entity_query(value: str) -> EntityQuery | None:
    """Work out what a searched value can match, or None when nothing.

    A search value has no type, so it is matched in the canonical form of
    every type it is valid for.
    """
    raw = value.strip()
    if (address := canonical_ip(raw)) is not None:
        return EntityQuery(
            raw=raw, exact=((KnowledgeEntityType.IP, address),), ip=address
        )
    exact: dict[tuple[KnowledgeEntityType, str], None] = {}
    for kind in _QUERY_TYPES:
        try:
            canonical = canonical_entity(kind, raw)
        except ValueError:
            continue
        if canonical.startswith(_WILDCARD):
            continue
        exact[(kind, canonical)] = None
        if kind in _NAME_TYPES:
            for wildcard in _wildcards(canonical):
                exact[(kind, wildcard)] = None
    if not exact:
        return None
    return EntityQuery(raw=raw, exact=tuple(exact))


def ip_in_network(address: str, network: str) -> bool:
    """Whether a canonical address is inside a canonical network of its family."""
    parsed = ipaddress.ip_address(address)
    net = ipaddress.ip_network(network)
    return parsed.version == net.version and parsed in net


def containing_networks(address: str) -> list[str]:
    """Every network an entry may hold that contains a canonical address."""
    parsed = ipaddress.ip_address(address)
    minimum = MIN_IPV4_PREFIX if parsed.version == 4 else MIN_IPV6_PREFIX
    return [
        str(ipaddress.ip_network((parsed, prefix), strict=False))
        for prefix in range(minimum, parsed.max_prefixlen + 1)
    ]
