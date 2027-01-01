import { endOfDay, format, isValid, parse } from "date-fns"
import type {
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

/** Display labels for the types of value an entry can match on. */
export const KNOWLEDGE_ENTITY_TYPE_LABELS: Record<KnowledgeEntityType, string> =
  {
    hostname: "Hostname",
    ip_address: "IP address",
    subnet: "Subnet",
    mac_address: "MAC address",
    user_name: "User name",
    email_address: "Email address",
    url_string: "URL",
    file_name: "File name",
    hash: "Hash",
    process_name: "Process name",
    command_line: "Command line",
    resource_uid: "Cloud resource",
    account_uid: "Cloud account",
    group_name: "Group",
    http_user_agent: "User agent",
    registry_key_path: "Registry key",
    fingerprint: "Fingerprint",
    message_uid: "Email message ID",
    domain: "Domain",
    other: "Other",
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
