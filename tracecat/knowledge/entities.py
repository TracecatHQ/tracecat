"""Canonical forms and matching rules for knowledge entities.

An entity matches only by its canonical value: no substring matching. The
exceptions are an IP address inside a stored ``subnet`` of the same family, a
domain or hostname under a stored ``*.`` wildcard on a label boundary, and a
cloud resource under a stored ``resource_uid`` prefix ending in ``*``.
"""

from __future__ import annotations

import ipaddress
import re
import uuid
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit, urlunsplit

from tracecat.knowledge.constants import (
    MAX_RESOURCE_PREFIX_CHARS,
    MIN_ENTITY_CHARS,
    MIN_IPV4_PREFIX,
    MIN_IPV6_PREFIX,
)
from tracecat.knowledge.enums import KnowledgeEntityType

_WILDCARD = "*."
_PREFIX_WILDCARD = "*"
_NAME_TYPES = (KnowledgeEntityType.DOMAIN, KnowledgeEntityType.HOSTNAME)
_QUERY_TYPES = tuple(
    kind
    for kind in KnowledgeEntityType
    if kind not in (KnowledgeEntityType.IP_ADDRESS, KnowledgeEntityType.SUBNET)
)
# Matched as written: the value is case-sensitive at its source.
_CASE_SENSITIVE_TYPES = frozenset(
    {
        KnowledgeEntityType.COMMAND_LINE,
        KnowledgeEntityType.HTTP_USER_AGENT,
    }
)
_DEFAULT_PORTS: Final = {"http": 80, "https": 443, "ftp": 21, "ws": 80, "wss": 443}
_HEX: Final = re.compile(r"^[0-9a-f]+$")
_MAC_SEPARATORS: Final = re.compile(r"[:\-.]")
_AWS_ACCOUNT: Final = re.compile(r"^\d{12}$")
_GCP_PROJECT: Final = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
# arn:partition:service:region:account:resource
_ARN: Final = re.compile(
    r"^arn:[a-z0-9-]+:[a-z0-9-]+:[a-z0-9-]*:(?P<account>\d{12}|aws)?:"
)
_AZURE_ID: Final = re.compile(
    r"^/subscriptions/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}/"
)
_GCP_NAME: Final = re.compile(
    r"^(?://[a-z0-9.-]+\.googleapis\.com/)?projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/"
)
_AWS_RESOURCE_ID: Final = re.compile(r"^[a-z]{1,12}-[0-9a-f]{8,17}$")
_REGISTRY_HIVES: Final = {
    "hklm": "hkey_local_machine",
    "hkcu": "hkey_current_user",
    "hkcr": "hkey_classes_root",
    "hku": "hkey_users",
    "hkcc": "hkey_current_config",
}
LEGACY_ENTITY_TYPES: Final = {
    "host": KnowledgeEntityType.HOSTNAME,
    "ip": KnowledgeEntityType.IP_ADDRESS,
    "cidr": KnowledgeEntityType.SUBNET,
    "user": KnowledgeEntityType.USER_NAME,
    "email": KnowledgeEntityType.EMAIL_ADDRESS,
    "url": KnowledgeEntityType.URL_STRING,
    "file": KnowledgeEntityType.FILE_NAME,
    "process": KnowledgeEntityType.PROCESS_NAME,
}
"""Type names used before the OCSF-aligned set, for rows stored under them."""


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


def _canonical_mac(value: str) -> str:
    digits = _MAC_SEPARATORS.sub("", value.strip().lower())
    if len(digits) != 12 or not _HEX.match(digits):
        raise ValueError(f"'{value}' is not a MAC address")
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def _canonical_hash(value: str) -> str:
    digest = value.strip().lower()
    if len(digest) < 32 or len(digest) % 2 or not _HEX.match(digest):
        raise ValueError(f"'{value}' is not a hex digest of 32 or more characters")
    return digest


def _canonical_url(value: str) -> str:
    """Lowercase the scheme and host, IDNA-encode the host and drop a default
    port. The path, query and fragment keep their case."""
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError as e:
        raise ValueError(f"'{value}' is not a URL") from e
    scheme = parts.scheme.lower()
    if not scheme or not parts.hostname:
        raise ValueError(f"'{value}' is not a URL with a scheme and a host")
    host = parts.hostname
    if canonical_ip(host) is None:
        try:
            host = host.rstrip(".").encode("idna").decode("ascii")
        except UnicodeError as e:
            raise ValueError(f"'{value}' is not a URL with a valid host") from e
    elif ":" in host:
        host = f"[{host}]"
    netloc = (
        host if port is None or _DEFAULT_PORTS.get(scheme) == port else f"{host}:{port}"
    )
    if parts.username:
        credentials = parts.username + (f":{parts.password}" if parts.password else "")
        netloc = f"{credentials}@{netloc}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))


def _canonical_account(value: str) -> str:
    """An AWS account ID, an Azure subscription ID or a GCP project ID."""
    account = value.strip()
    if _AWS_ACCOUNT.match(account):
        return account
    try:
        if len(account) == 36:
            return str(uuid.UUID(account))
    except ValueError:
        pass
    if _GCP_PROJECT.match(account):
        return account
    raise ValueError(
        f"'{value}' is not a 12-digit AWS account ID, an Azure subscription ID "
        "or a GCP project ID"
    )


def _resource_scope_end(resource: str) -> int | None:
    """Where the account, subscription or project part of a cloud resource
    identifier ends, or None when the value is not one."""
    if (arn := _ARN.match(resource)) is not None:
        if arn.group("account"):
            return arn.end()
        # No account in the ARN (S3): the first resource segment stands in.
        boundary = re.search(r"[/:]", resource[arn.end() :])
        # One short of the boundary, so "bucket/*" names something under it.
        return arn.end() + boundary.end() - 1 if boundary else None
    for pattern in (_AZURE_ID, _GCP_NAME):
        if (found := pattern.match(resource)) is not None:
            return found.end()
    return None


def is_cloud_resource(value: str) -> bool:
    """Whether a value reads as a cloud resource identifier by itself."""
    return (
        _ARN.match(value) is not None
        or _AZURE_ID.match(value) is not None
        or _GCP_NAME.match(value) is not None
        or _AWS_RESOURCE_ID.match(value) is not None
    )


def _canonical_resource(value: str) -> str:
    """Case-sensitive, with a trailing ``*`` allowed only past the account."""
    resource = value.strip()
    if _PREFIX_WILDCARD not in resource:
        return resource
    prefix = resource[:-1]
    if not resource.endswith(_PREFIX_WILDCARD) or _PREFIX_WILDCARD in prefix:
        raise ValueError(f"'{value}': the only wildcard allowed is one trailing '*'")
    if len(prefix) > MAX_RESOURCE_PREFIX_CHARS:
        raise ValueError(
            f"'{value[:64]}...': a prefix can be at most "
            f"{MAX_RESOURCE_PREFIX_CHARS} characters before the '*'"
        )
    scope_end = _resource_scope_end(prefix)
    if scope_end is None or len(prefix) <= scope_end:
        raise ValueError(
            f"'{value}' is too broad: a prefix must name the account, "
            "subscription or project (for an ARN without an account, the "
            "first resource segment) and something under it"
        )
    return resource


def resource_prefixes(resource: str) -> list[str]:
    """Every stored prefix a canonical resource identifier falls under."""
    scope_end = _resource_scope_end(resource)
    if scope_end is None:
        return []
    return [
        f"{resource[:end]}{_PREFIX_WILDCARD}"
        for end in range(
            scope_end + 1, min(len(resource), MAX_RESOURCE_PREFIX_CHARS) + 1
        )
    ]


def _canonical_registry_key(value: str) -> str:
    key = value.strip().replace("/", "\\").rstrip("\\").casefold()
    hive, _, rest = key.partition("\\")
    hive = _REGISTRY_HIVES.get(hive, hive)
    if hive not in _REGISTRY_HIVES.values() or not rest:
        raise ValueError(f"'{value}' is not a registry key path under a hive")
    return f"{hive}\\{rest}"


def canonical_entity(kind: KnowledgeEntityType, value: str) -> str:
    """Return the stored form of an entity value.

    Raises:
        ValueError: The value is not valid for its type, or is over-broad.
    """
    match kind:
        case KnowledgeEntityType.IP_ADDRESS:
            if (address := canonical_ip(value)) is None:
                raise ValueError(f"'{value}' is not an IP address")
            return address
        case KnowledgeEntityType.SUBNET:
            return _canonical_network(value)
        case KnowledgeEntityType.MAC_ADDRESS:
            return _canonical_mac(value)
        case KnowledgeEntityType.HASH:
            return _canonical_hash(value)
        case KnowledgeEntityType.ACCOUNT_UID:
            return _canonical_account(value)
        case KnowledgeEntityType.DOMAIN | KnowledgeEntityType.HOSTNAME:
            canonical = _canonical_name(value)
        case KnowledgeEntityType.URL_STRING:
            canonical = _canonical_url(value)
        case KnowledgeEntityType.RESOURCE_UID:
            canonical = _canonical_resource(value)
        case KnowledgeEntityType.REGISTRY_KEY_PATH:
            canonical = _canonical_registry_key(value)
        case KnowledgeEntityType.EMAIL_ADDRESS:
            canonical = value.strip().casefold()
            if "@" not in canonical.strip("@"):
                raise ValueError(f"'{value}' is not an email address")
        case KnowledgeEntityType.MESSAGE_UID:
            canonical = value.strip().removeprefix("<").removesuffix(">")
        case _ if kind in _CASE_SENSITIVE_TYPES:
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
    every type it is valid for. It is tried as a ``resource_uid`` or an
    ``account_uid`` only when it parses as one.
    """
    raw = value.strip()
    if (address := canonical_ip(raw)) is not None:
        return EntityQuery(
            raw=raw, exact=((KnowledgeEntityType.IP_ADDRESS, address),), ip=address
        )
    exact: dict[tuple[KnowledgeEntityType, str], None] = {}
    for kind in _QUERY_TYPES:
        # A bare word is not read as a cloud resource: only a value that is one.
        if kind is KnowledgeEntityType.RESOURCE_UID and not is_cloud_resource(raw):
            continue
        try:
            canonical = canonical_entity(kind, raw)
        except ValueError:
            continue
        if canonical.startswith(_WILDCARD):
            continue
        if kind is KnowledgeEntityType.RESOURCE_UID:
            if canonical.endswith(_PREFIX_WILDCARD):
                continue
            for prefix in resource_prefixes(canonical):
                exact[(kind, prefix)] = None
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
