"""Limits and patterns for workspace knowledge."""

from typing import Final

KNOWLEDGE_SLUG_PATTERN: Final = r"^[a-z0-9][a-z0-9_-]{0,127}$"
ATTACK_TECHNIQUE_ID_PATTERN: Final = r"^T\d{4}(\.\d{3})?$"
"""A MITRE ATT&CK technique or sub-technique ID: ``T1059`` or ``T1059.001``."""
CVE_ID_PATTERN: Final = r"^CVE-\d{4}-\d{4,}$"
MAX_CLASSIFICATION_IDS: Final = 50

MAX_BODY_CHARS: Final = 10_000
MAX_ALTERNATIVES: Final = 20
MAX_ALTERNATIVE_CHARS: Final = 500
MAX_ENTITIES: Final = 50
MAX_ENTITY_CHARS: Final = 2048
MAX_RESOURCE_PREFIX_CHARS: Final = 512
"""Longest ``resource_uid`` prefix, so a search tries a bounded number of them."""
MIN_ENTITY_CHARS: Final = 3
"""Shorter values match too much to be worth storing."""
MIN_IPV4_PREFIX: Final = 8
MIN_IPV6_PREFIX: Final = 32
"""A network wider than this is rejected as over-broad."""

MAX_SEARCH_RESULTS: Final = 10
"""Most entries one agent search returns."""
MAX_SEARCH_TERMS: Final = 8
MAX_SEARCH_TERM_CHARS: Final = 200
MAX_SEARCH_ENTITIES: Final = 16
