import { z } from "zod"
import type {
  CaseDurationActorFilter,
  CaseDurationAnchor_Input,
  CaseDurationAnchor_Output,
  CaseDurationChangeAnchor_Output,
  CaseDurationChangeVia,
  CaseDurationEventFilters,
  CaseEventType,
  ChangeActorType,
  ChangeValue,
} from "@/client"
import { VERDICTS } from "@/components/cases/case-categories"
import {
  type CaseDurationLookups,
  type FixedChangeFieldName,
  fieldHasCreationValues,
  getChangeFieldLabel,
  isMembershipItem,
  parseChangeField,
} from "@/components/cases/case-duration-fields"
import { CASE_EVENT_FILTER_OPTIONS } from "@/components/cases/case-duration-options"

/** The kind of a duration anchor: a field change or an event occurrence. */
export type CaseDurationAnchorKind = "change" | "event"

const changeValueSchema = z.union([
  z.string(),
  z.number(),
  z.boolean(),
  z.null(),
])

/**
 * Form state for one side (start or end) of a duration definition.
 *
 * It holds the fields of both anchor kinds, so switching the kind back and
 * forth keeps what the user picked. For an event anchor, `legacyFilters` keeps
 * the filters of a stored anchor of a legacy event type, sent back unchanged
 * while the user keeps that type. For a change anchor, `field` is the field
 * key (such as `status` or `tag:<id>`), and empty `fromValues` or `toValues`
 * match any value.
 */
export const anchorFormSchema = z
  .object({
    kind: z.enum(["change", "event"]),
    selection: z.enum(["first", "last"]),
    eventType: z.custom<CaseEventType>(
      (value) => typeof value === "string" && value.length > 0
    ),
    legacyFilters: z.custom<CaseDurationEventFilters>().optional(),
    field: z.string(),
    fromValues: z.array(changeValueSchema),
    toValues: z.array(changeValueSchema),
    // Includes "unknown", which the builder doesn't offer but keeps when an
    // anchor read from the API filters on it.
    actorTypes: z.array(
      z.enum(["user", "agent", "service_account", "system", "unknown"])
    ),
    actorVia: z.array(z.enum(["direct", "workflow", "mcp"])),
    overridesOnly: z.boolean(),
    ignoreCreation: z.boolean(),
  })
  .superRefine((values, ctx) => {
    if (values.kind === "change" && !values.field) {
      ctx.addIssue({
        path: ["field"],
        code: z.ZodIssueCode.custom,
        message: "Select a field.",
      })
    }
  })

/** Form state for one side (start or end) of a duration definition. */
export type CaseDurationAnchorFormValues = z.infer<typeof anchorFormSchema>

/** The duration definition form: a name, a description and two anchors. */
export const caseDurationFormSchema = z.object({
  name: z
    .string()
    .trim()
    .min(1, "Name is required")
    .max(255, "Name must be 255 characters or fewer"),
  description: z
    .string()
    .max(1024, "Description must be 1024 characters or fewer")
    .optional(),
  start: anchorFormSchema,
  end: anchorFormSchema,
})

/** Form state for a whole duration definition. */
export type CaseDurationFormValues = z.infer<typeof caseDurationFormSchema>

/** Event types the builder offers: occurrences that change no field. */
export const OCCURRENCE_EVENT_TYPES = [
  "case_created",
  "case_viewed",
  "comment_created",
  "comment_deleted",
  "comment_reply_created",
  "comment_reply_deleted",
] as const satisfies readonly CaseEventType[]

/** Whether the builder offers an event type, rather than keeping it as legacy. */
export function isOccurrenceEventType(eventType: CaseEventType): boolean {
  return (OCCURRENCE_EVENT_TYPES as readonly CaseEventType[]).includes(
    eventType
  )
}

/** Actor types the builder offers in its "Changed by" filter. */
export const ACTOR_TYPE_OPTIONS: Array<{
  value: ChangeActorType
  label: string
}> = [
  { value: "user", label: "User" },
  { value: "agent", label: "Agent" },
  { value: "service_account", label: "Service account" },
  { value: "system", label: "System" },
]

/**
 * The actor type for changes with no known actor. The builder doesn't offer
 * it, but keeps and shows it when a stored anchor filters on it.
 */
export const UNKNOWN_ACTOR_TYPE_OPTION: {
  value: ChangeActorType
  label: string
} = { value: "unknown", label: "Unknown" }

/** Ways a change can be made, for the "Changed by" filter. */
export const ACTOR_VIA_OPTIONS: Array<{
  value: CaseDurationChangeVia
  label: string
}> = [
  { value: "direct", label: "Directly" },
  { value: "workflow", label: "Workflow" },
  { value: "mcp", label: "MCP client" },
]

/** One choice in a change value picker. */
export interface ChangeValueOption {
  value: ChangeValue
  label: string
}

/** How the builder lets the user pick values for a change anchor's field. */
export type ChangeValuePicker =
  | { kind: "options"; options: ChangeValueOption[] }
  /** Tags, linked rows and sub-cases: added (true) or removed (false). */
  | { kind: "membership" }
  /** Free-text and other fields: any change matches. */
  | { kind: "none" }

const NONE_LABEL = "None"

/** Labels for membership changes (true = added, false = removed). */
export const MEMBERSHIP_OPTIONS: ChangeValueOption[] = [
  { value: true, label: "Added" },
  { value: false, label: "Removed" },
]

/** Empty form state for one side, matching the given anchor kind. */
export function createEmptyAnchorFormValues(
  overrides: Partial<CaseDurationAnchorFormValues> = {}
): CaseDurationAnchorFormValues {
  return {
    kind: "event",
    selection: "first",
    eventType: "case_created",
    legacyFilters: undefined,
    field: "",
    fromValues: [],
    toValues: [],
    actorTypes: [],
    actorVia: [],
    overridesOnly: false,
    ignoreCreation: false,
    ...overrides,
  }
}

/** Whether an anchor matches a field change rather than an event type. */
export function isChangeAnchor(
  anchor: CaseDurationAnchor_Output
): anchor is CaseDurationChangeAnchor_Output {
  return anchor.kind === "change"
}

/** Form state for an anchor read from the API. */
export function anchorToFormValues(
  anchor: CaseDurationAnchor_Output
): CaseDurationAnchorFormValues {
  const selection = anchor.selection ?? "first"
  if (isChangeAnchor(anchor)) {
    return createEmptyAnchorFormValues({
      kind: "change",
      selection,
      field: anchor.field,
      fromValues: anchor.from_values ?? [],
      toValues: anchor.to_values ?? [],
      // Keep every stored type, "unknown" included, so saving an unchanged
      // form doesn't broaden what the anchor matches.
      actorTypes: anchor.actor?.types ?? [],
      actorVia: anchor.actor?.via ?? [],
      overridesOnly: anchor.actor?.overrides_only ?? false,
      ignoreCreation: anchor.ignore_creation ?? false,
    })
  }
  return createEmptyAnchorFormValues({
    kind: "event",
    selection,
    eventType: anchor.event_type,
    legacyFilters: isOccurrenceEventType(anchor.event_type)
      ? undefined
      : anchor.filters,
  })
}

function buildActorFilter(
  values: CaseDurationAnchorFormValues
): CaseDurationActorFilter | null {
  if (
    values.actorTypes.length === 0 &&
    values.actorVia.length === 0 &&
    !values.overridesOnly
  ) {
    return null
  }
  return {
    types: values.actorTypes,
    via: values.actorVia,
    overrides_only: values.overridesOnly,
  }
}

/** The API anchor for one side of the form. */
export function formValuesToAnchor(
  values: CaseDurationAnchorFormValues
): CaseDurationAnchor_Input {
  if (values.kind === "change") {
    const actor = buildActorFilter(values)
    return {
      kind: "change",
      field: values.field,
      // An empty list is invalid; omitting it matches any value.
      from_values: values.fromValues.length > 0 ? values.fromValues : null,
      to_values: values.toValues.length > 0 ? values.toValues : null,
      actor,
      // The API rejects ignore_creation on fields without creation values.
      ignore_creation:
        values.ignoreCreation && fieldHasCreationValues(values.field),
      selection: values.selection,
    }
  }
  return {
    kind: "event",
    event_type: values.eventType,
    selection: values.selection,
    ...(values.legacyFilters ? { filters: values.legacyFilters } : {}),
  }
}

function getMemberLabel(
  member: NonNullable<CaseDurationLookups["members"]>[number]
): string {
  const name = [member.first_name, member.last_name].filter(Boolean).join(" ")
  return name || member.email
}

function getFixedFieldPicker(
  name: FixedChangeFieldName,
  lookups: CaseDurationLookups
): ChangeValuePicker {
  switch (name) {
    case "status":
      return {
        kind: "options",
        options: [...CASE_EVENT_FILTER_OPTIONS.status_changed.options],
      }
    case "priority":
      return {
        kind: "options",
        options: [...CASE_EVENT_FILTER_OPTIONS.priority_changed.options],
      }
    case "severity":
      return {
        kind: "options",
        options: [...CASE_EVENT_FILTER_OPTIONS.severity_changed.options],
      }
    case "verdict":
      return {
        kind: "options",
        options: [
          { value: null, label: NONE_LABEL },
          ...Object.values(VERDICTS).map(({ value, label }) => ({
            value,
            label,
          })),
        ],
      }
    case "assignee":
      return {
        kind: "options",
        options: [
          { value: null, label: "No one" },
          ...(lookups.members ?? []).map((member) => ({
            value: member.user_id,
            label: getMemberLabel(member),
          })),
        ],
      }
    case "summary":
    case "description":
    case "payload":
    case "parent":
      return { kind: "none" }
  }
}

/** The value picker for a change anchor's field. */
export function getChangeValuePicker(
  field: string,
  lookups: CaseDurationLookups = {}
): ChangeValuePicker {
  const parsed = parseChangeField(field)
  switch (parsed.kind) {
    case "fixed":
      return getFixedFieldPicker(parsed.name, lookups)
    case "tag":
      return { kind: "membership" }
    case "wildcard":
      return isMembershipItem(parsed.item)
        ? { kind: "membership" }
        : { kind: "none" }
    case "dropdown": {
      const definition = lookups.dropdowns?.find((d) => d.id === parsed.id)
      return {
        kind: "options",
        options: [
          { value: null, label: NONE_LABEL },
          ...(definition?.options ?? []).map((option) => ({
            value: option.id,
            label: option.label,
          })),
        ],
      }
    }
    case "custom":
    case "task":
    case "unknown":
      return { kind: "none" }
  }
}

/** Whether an attachment anchor matches attachments being added or removed. */
export type AttachmentChange = "added" | "removed"

const ATTACHMENT_CHANGE_LABELS: Record<AttachmentChange, string> = {
  added: "Attachment added",
  removed: "Attachment removed",
}

/**
 * Whether an attachment anchor matches attachments being added or removed.
 *
 * Anchors converted from the old attachment events match the attachment's
 * value going from nothing (`from_values: [null]`, added) or to nothing
 * (`to_values: [null]`, removed). Returns null for any other anchor.
 */
export function getAttachmentChange(
  field: string,
  fromValues: ChangeValue[] | null | undefined,
  toValues: ChangeValue[] | null | undefined
): AttachmentChange | null {
  const parsed = parseChangeField(field)
  if (parsed.kind !== "wildcard" || parsed.item !== "attachment") {
    return null
  }
  const isOnlyNull = (values: ChangeValue[] | null | undefined) =>
    values?.length === 1 && values[0] === null
  const isAny = (values: ChangeValue[] | null | undefined) =>
    !values || values.length === 0
  if (isOnlyNull(fromValues) && isAny(toValues)) {
    return "added"
  }
  if (isAny(fromValues) && isOnlyNull(toValues)) {
    return "removed"
  }
  return null
}

/** The choices a value picker offers; none for fields without a picker. */
export function getPickerOptions(
  picker: ChangeValuePicker
): ChangeValueOption[] {
  switch (picker.kind) {
    case "options":
      return picker.options
    case "membership":
      return MEMBERSHIP_OPTIONS
    case "none":
      return []
  }
}

/** A readable label for one value a change anchor matches. */
export function formatChangeValue(
  field: string,
  value: ChangeValue,
  lookups: CaseDurationLookups = {}
): string {
  const option = getPickerOptions(getChangeValuePicker(field, lookups)).find(
    (candidate) => candidate.value === value
  )
  if (option) {
    return option.label
  }
  if (value === null) {
    return NONE_LABEL
  }
  return String(value)
}

const VIA_SUMMARY_LABELS: Record<CaseDurationChangeVia, string> = {
  direct: "directly",
  workflow: "via workflow",
  mcp: "via MCP",
}

/** Readable parts of a change anchor, for the table and the builder. */
export interface ChangeAnchorSummary {
  field: string
  /** What the anchor matches, such as "Status changed" or "Attachment added". */
  title: string
  /** Set for attachment anchors converted from the old attachment events. */
  attachmentChange: AttachmentChange | null
  /** The from values, named and joined; null matches any value. */
  from: string | null
  /** The to values, named and joined; null matches any value. */
  to: string | null
  actor: string | null
  ignoreCreation: boolean
}

/** Summarize a change anchor with field and value names resolved. */
export function summarizeChangeAnchor(
  anchor: CaseDurationChangeAnchor_Output,
  lookups: CaseDurationLookups = {}
): ChangeAnchorSummary {
  const formatValues = (values: ChangeValue[] | null | undefined) =>
    values && values.length > 0
      ? values
          .map((value) => formatChangeValue(anchor.field, value, lookups))
          .join(", ")
      : null
  const actorParts = [
    ...(anchor.actor?.types ?? []).map(
      (type) =>
        [...ACTOR_TYPE_OPTIONS, UNKNOWN_ACTOR_TYPE_OPTION].find(
          (option) => option.value === type
        )?.label ?? type
    ),
    ...(anchor.actor?.via ?? []).map((via) => VIA_SUMMARY_LABELS[via]),
    ...(anchor.actor?.overrides_only ? ["overrides only"] : []),
  ]
  const field = getChangeFieldLabel(anchor.field, lookups)
  const actor = actorParts.length > 0 ? actorParts.join(", ") : null
  const attachmentChange = getAttachmentChange(
    anchor.field,
    anchor.from_values,
    anchor.to_values
  )
  if (attachmentChange) {
    return {
      field,
      title: ATTACHMENT_CHANGE_LABELS[attachmentChange],
      attachmentChange,
      from: null,
      to: null,
      actor,
      ignoreCreation: anchor.ignore_creation ?? false,
    }
  }
  return {
    field,
    title: `${field} changed`,
    attachmentChange: null,
    from: formatValues(anchor.from_values),
    to: formatValues(anchor.to_values),
    actor,
    ignoreCreation: anchor.ignore_creation ?? false,
  }
}

/** Encode a change value as a unique string for select inputs. */
export function encodeChangeValue(value: ChangeValue): string {
  return JSON.stringify(value)
}

/** Decode a string made by {@link encodeChangeValue}. */
export function decodeChangeValue(token: string): ChangeValue {
  return JSON.parse(token) as ChangeValue
}
