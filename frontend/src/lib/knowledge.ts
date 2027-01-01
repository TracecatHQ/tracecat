import { endOfDay, format, isValid, parse } from "date-fns"
import type {
  KnowledgeEntity,
  KnowledgeEntityType,
  KnowledgeKind,
  KnowledgeLevel,
  KnowledgeSignal,
  KnowledgeSource,
  KnowledgeStatus,
} from "@/client"
import { getApiErrorDetail, isRequestValidationErrorArray } from "@/lib/errors"

/** Display labels for what an entry states. */
export const KNOWLEDGE_KIND_LABELS: Record<KnowledgeKind, string> = {
  fact: "Fact",
  pattern: "Pattern",
}

/** Display labels for how a match should be read. */
export const KNOWLEDGE_SIGNAL_LABELS: Record<KnowledgeSignal, string> = {
  expected: "Expected",
  concerning: "Concerning",
}

/** Display labels for where an entry comes from. */
export const KNOWLEDGE_SOURCE_LABELS: Record<KnowledgeSource, string> = {
  builtin: "Built-in",
  custom: "Custom",
}

/** Display labels for an entry's status. */
export const KNOWLEDGE_STATUS_LABELS: Record<KnowledgeStatus, string> = {
  active: "Active",
  archived: "Archived",
}

/** Display labels for an entry's severity level, from lowest to highest. */
export const KNOWLEDGE_LEVEL_LABELS: Record<KnowledgeLevel, string> = {
  informational: "Informational",
  low: "Low",
  medium: "Medium",
  high: "High",
  critical: "Critical",
}

/** The sections of the entity type picker, in order. */
export const KNOWLEDGE_ENTITY_GROUPS = [
  "Endpoint",
  "Network",
  "Identity",
  "Cloud",
  "Email",
  "Other",
] as const

/** How a type of value an entry can match on is shown. */
export interface KnowledgeEntityTypeInfo {
  label: string
  /** What the type covers, added to the label in the picker. */
  detail?: string
  group: (typeof KNOWLEDGE_ENTITY_GROUPS)[number]
  /** A value the API accepts for the type. */
  placeholder: string
}

/** The types of value an entry can match on, in picker order. */
export const KNOWLEDGE_ENTITY_TYPES: Record<
  KnowledgeEntityType,
  KnowledgeEntityTypeInfo
> = {
  hostname: {
    label: "Hostname",
    group: "Endpoint",
    placeholder: "web-01.corp.example",
  },
  process_name: {
    label: "Process name",
    group: "Endpoint",
    placeholder: "backup-agent.exe",
  },
  command_line: {
    label: "Command line",
    group: "Endpoint",
    placeholder: "powershell.exe -File backup.ps1",
  },
  file_name: {
    label: "File name",
    group: "Endpoint",
    placeholder: "backup.ps1",
  },
  hash: {
    label: "Hash",
    detail: "MD5 / SHA-1 / SHA-256",
    group: "Endpoint",
    placeholder: "d41d8cd98f00b204e9800998ecf8427e",
  },
  registry_key_path: {
    label: "Registry key",
    group: "Endpoint",
    placeholder: "HKLM\\Software\\Example\\Run",
  },
  ip_address: {
    label: "IP address",
    group: "Network",
    placeholder: "203.0.113.10",
  },
  subnet: {
    label: "Subnet",
    detail: "CIDR",
    group: "Network",
    placeholder: "203.0.113.0/24",
  },
  domain: {
    label: "Domain",
    group: "Network",
    placeholder: "*.example.com",
  },
  url_string: {
    label: "URL",
    group: "Network",
    placeholder: "https://example.com/health",
  },
  mac_address: {
    label: "MAC address",
    group: "Network",
    placeholder: "00:00:5e:00:53:af",
  },
  http_user_agent: {
    label: "User agent",
    group: "Network",
    placeholder: "curl/8.5.0",
  },
  fingerprint: {
    label: "Fingerprint",
    detail: "JA3 / JA4 / certificate",
    group: "Network",
    placeholder: "t13d1516h2_8daaf6152771_b186095e22b6",
  },
  user_name: {
    label: "Username",
    group: "Identity",
    placeholder: "svc-backup",
  },
  group_name: {
    label: "Group",
    group: "Identity",
    placeholder: "Domain Admins",
  },
  resource_uid: {
    label: "Cloud resource",
    detail: "ARN / Azure / GCP",
    group: "Cloud",
    placeholder: "arn:aws:iam::123456789012:role/ci-*",
  },
  account_uid: {
    label: "Cloud account",
    detail: "AWS / Azure / GCP",
    group: "Cloud",
    placeholder: "123456789012",
  },
  email_address: {
    label: "Email address",
    group: "Email",
    placeholder: "alerts@example.com",
  },
  message_uid: {
    label: "Message ID",
    group: "Email",
    placeholder: "<20260101.1234@mail.example.com>",
  },
  other: {
    label: "Other",
    group: "Other",
    placeholder: "Any exact value",
  },
}

/** An entry's entities as one line of text each, such as `Subnet: 10.0.0.0/24`. */
export function describeEntities(entities: readonly KnowledgeEntity[]): string {
  return entities
    .map(({ type, value }) => `${KNOWLEDGE_ENTITY_TYPES[type].label}: ${value}`)
    .join("\n")
}

/** An entry's values by type, in the order the types first appear. */
export function entitiesByType(
  entities: readonly KnowledgeEntity[]
): [KnowledgeEntityType, string[]][] {
  const byType = new Map<KnowledgeEntityType, string[]>()
  for (const { type, value } of entities) {
    byType.set(type, [...(byType.get(type) ?? []), value])
  }
  return [...byType]
}

/** The tool triage searches knowledge with. */
export const SEARCH_KNOWLEDGE_TOOL = "internal.triage.search_knowledge"

/** One entry a knowledge search showed the agent, as the call stored it. */
export interface ShownKnowledgeEntry {
  id: string
  /** When the entry was last edited before the search. */
  updatedAt: string | null
  /** The values and words of the search that found it. */
  matchedOn: string[]
}

/** The entries a knowledge search stored, or null when it stored something else. */
export function shownKnowledgeEntries(
  result: unknown
): ShownKnowledgeEntry[] | null {
  if (
    typeof result !== "object" ||
    result === null ||
    !("shown" in result) ||
    !Array.isArray(result.shown)
  ) {
    return null
  }
  const shown: ShownKnowledgeEntry[] = []
  for (const item of result.shown) {
    if (
      typeof item !== "object" ||
      item === null ||
      !("id" in item) ||
      typeof item.id !== "string"
    ) {
      continue
    }
    const matchedOn =
      "matched_on" in item && Array.isArray(item.matched_on)
        ? item.matched_on.filter((value: unknown) => typeof value === "string")
        : []
    shown.push({
      id: item.id,
      updatedAt:
        "updated_at" in item && typeof item.updated_at === "string"
          ? item.updated_at
          : null,
      matchedOn,
    })
  }
  return shown
}

/** What the API refused when saving an entry, by where to show it. */
export interface KnowledgeSaveErrors {
  /** Messages by request field, such as `title` or `attack`. */
  fields: Partial<Record<string, string>>
  /** Messages by position in the submitted `entities`. */
  entities: Partial<Record<number, string>>
  /** Anything that belongs to no single field. */
  form: string | null
}

/** Sort a refused save into field, entity and form messages. */
export function knowledgeSaveErrors(error: unknown): KnowledgeSaveErrors {
  const result: KnowledgeSaveErrors = { fields: {}, entities: {}, form: null }
  const detail =
    error instanceof Error &&
    "body" in error &&
    typeof error.body === "object" &&
    error.body !== null &&
    "detail" in error.body
      ? error.body.detail
      : null
  if (!isRequestValidationErrorArray(detail) || detail.length === 0) {
    result.form = getApiErrorDetail(error) ?? "Could not save the entry."
    return result
  }
  for (const item of detail) {
    const message = item.msg.replace(/^Value error, /, "")
    // `body` is where FastAPI found it, then the field, then a position.
    const [, field, position] = item.loc
    if (field === "entities" && position !== undefined) {
      result.entities[Number(position)] ??= message
    } else if (field === "classification" && position !== undefined) {
      result.fields[position] ??= message
    } else if (field !== undefined) {
      result.fields[field] ??= message
    } else {
      result.form ??= message
    }
  }
  return result
}

/** The local calendar day of a timestamp, as a date input holds it. */
export function toDateInput(timestamp: string | null): string {
  return timestamp ? format(new Date(timestamp), "yyyy-MM-dd") : ""
}

/** The end of a date input's day in local time, so the day itself counts. */
export function endOfDateInput(value: string): string | null {
  const day = parse(value, "yyyy-MM-dd", new Date())
  return isValid(day) ? endOfDay(day).toISOString() : null
}
