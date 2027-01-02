"""Enums for workspace knowledge."""

from enum import StrEnum
from typing import Final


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


class KnowledgeEntityType(StrEnum):
    """Entity types, named after OCSF observable types (``type_id`` in comments).

    ``domain`` is the one Tracecat extension: OCSF has no observable for a
    DNS domain, and a hostname names one device.
    """

    HOSTNAME = "hostname"  # 1
    IP_ADDRESS = "ip_address"  # 2
    MAC_ADDRESS = "mac_address"  # 3
    USER_NAME = "user_name"  # 4
    EMAIL_ADDRESS = "email_address"  # 5
    URL_STRING = "url_string"  # 6
    FILE_NAME = "file_name"  # 7
    HASH = "hash"  # 8
    PROCESS_NAME = "process_name"  # 9
    RESOURCE_UID = "resource_uid"  # 10
    SUBNET = "subnet"  # 12
    COMMAND_LINE = "command_line"  # 13
    HTTP_USER_AGENT = "http_user_agent"  # 16
    FINGERPRINT = "fingerprint"  # 30
    GROUP_NAME = "group_name"  # 32
    ACCOUNT_UID = "account_uid"  # 35
    MESSAGE_UID = "message_uid"  # 42
    REGISTRY_KEY_PATH = "registry_key_path"  # 46
    DOMAIN = "domain"  # Tracecat extension
    OTHER = "other"  # 99


OCSF_OBSERVABLE_TYPE_IDS: Final[dict[KnowledgeEntityType, int | None]] = {
    KnowledgeEntityType.HOSTNAME: 1,
    KnowledgeEntityType.IP_ADDRESS: 2,
    KnowledgeEntityType.MAC_ADDRESS: 3,
    KnowledgeEntityType.USER_NAME: 4,
    KnowledgeEntityType.EMAIL_ADDRESS: 5,
    KnowledgeEntityType.URL_STRING: 6,
    KnowledgeEntityType.FILE_NAME: 7,
    KnowledgeEntityType.HASH: 8,
    KnowledgeEntityType.PROCESS_NAME: 9,
    KnowledgeEntityType.RESOURCE_UID: 10,
    KnowledgeEntityType.SUBNET: 12,
    KnowledgeEntityType.COMMAND_LINE: 13,
    KnowledgeEntityType.HTTP_USER_AGENT: 16,
    KnowledgeEntityType.FINGERPRINT: 30,
    KnowledgeEntityType.GROUP_NAME: 32,
    KnowledgeEntityType.ACCOUNT_UID: 35,
    KnowledgeEntityType.MESSAGE_UID: 42,
    KnowledgeEntityType.REGISTRY_KEY_PATH: 46,
    KnowledgeEntityType.DOMAIN: None,
    KnowledgeEntityType.OTHER: 99,
}
"""OCSF observable ``type_id`` per entity type; None for a Tracecat extension."""
