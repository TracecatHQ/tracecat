"""Enums for workspace knowledge."""

from enum import StrEnum


# What an entry states.
class KnowledgeKind(StrEnum):
    FACT = "fact"
    """Something true of this environment: a range, an account, a schedule."""
    PATTERN = "pattern"
    """A recurring behaviour and how to tell it apart."""


# How a match should be read.
class KnowledgeSignal(StrEnum):
    EXPECTED = "expected"
    CONCERNING = "concerning"


class KnowledgeSource(StrEnum):
    BUILTIN = "builtin"
    CUSTOM = "custom"


class KnowledgeStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"
    """Kept for history; never shown to an agent."""


# Severity of what an entry describes, matching Sigma rule levels.
class KnowledgeLevel(StrEnum):
    INFORMATIONAL = "informational"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


# The case entity types plus ``cidr``, which only an entry can hold.
class KnowledgeEntityType(StrEnum):
    HOST = "host"
    USER = "user"
    IP = "ip"
    CIDR = "cidr"
    DOMAIN = "domain"
    URL = "url"
    EMAIL = "email"
    HASH = "hash"
    FILE = "file"
    PROCESS = "process"
    OTHER = "other"
