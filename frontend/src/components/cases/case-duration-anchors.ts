import { z } from "zod"
import type {
  CaseDropdownDefinitionRead,
  CaseDurationActorFilter,
  CaseDurationAnchor_Input,
  CaseDurationAnchor_Output,
  CaseDurationChangeAnchor_Output,
  CaseDurationChangeVia,
  CaseDurationEventFilters,
  CaseEventType,
  CaseFieldRead,
  CaseTagRead,
  ChangeActorType,
  ChangeValue,
  WorkspaceMember,
} from "@/client"
import { VERDICTS } from "@/components/cases/case-categories"
import { CASE_EVENT_FILTER_OPTIONS } from "@/components/cases/case-duration-options"

/** The kind of a duration anchor: a field change or an event occurrence. */
export type CaseDurationAnchorKind = "change" | "event"

/** Actor types a change anchor can filter on. */
export type CaseDurationActorType = Exclude<ChangeActorType, "unknown">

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
    actorTypes: z.array(z.enum(["user", "agent", "service_account", "system"])),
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

/** Labels of the fixed case fields a change anchor can name. */
export const FIXED_CHANGE_FIELDS: Array<{ value: string; label: string }> = [
  { value: "status", label: "Status" },
  { value: "priority", label: "Priority" },
  { value: "severity", label: "Severity" },
  { value: "verdict", label: "Verdict" },
  { value: "assignee", label: "Assignee" },
  { value: "summary", label: "Summary" },
  { value: "description", label: "Description" },
  { value: "payload", label: "Payload" },
  { value: "parent", label: "Parent case" },
]

/** Task attributes a `task:*:<attribute>` field can name, with labels. */
export const TASK_CHANGE_ATTRIBUTES: Array<{ value: string; label: string }> = [
  { value: "status", label: "status" },
  { value: "priority", label: "priority" },
  { value: "assignee", label: "assignee" },
  { value: "workflow", label: "workflow" },
  { value: "title", label: "title" },
  { value: "description", label: "description" },
  { value: "response_action_id", label: "response action" },
  { value: "default_trigger_values", label: "default trigger values" },
]

/** Fields that match any attachment, linked table row or sub-case. */
export const WILDCARD_CHANGE_FIELDS: Array<{ value: string; label: string }> = [
  { value: "attachment:*", label: "Any attachment" },
  { value: "row:*", label: "Any linked row" },
  { value: "sub_case:*", label: "Any sub-case" },
]

export const ACTOR_TYPE_OPTIONS: Array<{
  value: CaseDurationActorType
  label: string
}> = [
  { value: "user", label: "User" },
  { value: "agent", label: "Agent" },
  { value: "service_account", label: "Service account" },
  { value: "system", label: "System" },
]

export const ACTOR_VIA_OPTIONS: Array<{
  value: CaseDurationChangeVia
  label: string
}> = [
  { value: "direct", label: "Directly" },
  { value: "workflow", label: "Workflow" },
  { value: "mcp", label: "MCP client" },
]

/** Workspace data used to name tags, custom fields, dropdowns and members. */
export interface CaseDurationLookups {
  tags?: Array<Pick<CaseTagRead, "id" | "name">>
  fields?: Array<Pick<CaseFieldRead, "id" | "display_name" | "reserved">>
  dropdowns?: Array<Pick<CaseDropdownDefinitionRead, "id" | "name" | "options">>
  members?: Array<
    Pick<WorkspaceMember, "user_id" | "email" | "first_name" | "last_name">
  >
}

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

function isChangeAnchorOutput(
  anchor: CaseDurationAnchor_Output
): anchor is CaseDurationChangeAnchor_Output {
  return anchor.kind === "change"
}

/** Form state for an anchor read from the API. */
export function anchorToFormValues(
  anchor: CaseDurationAnchor_Output
): CaseDurationAnchorFormValues {
  const selection = anchor.selection ?? "first"
  if (isChangeAnchorOutput(anchor)) {
    return createEmptyAnchorFormValues({
      kind: "change",
      selection,
      field: anchor.field,
      fromValues: anchor.from_values ?? [],
      toValues: anchor.to_values ?? [],
      actorTypes: (anchor.actor?.types ?? []).filter(
        (type): type is CaseDurationActorType => type !== "unknown"
      ),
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
      ignore_creation: values.ignoreCreation,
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

/** Whether a change field is a tag, linked row or sub-case (added/removed). */
function isMembershipField(field: string): boolean {
  return field.startsWith("tag:") || field === "row:*" || field === "sub_case:*"
}

function getMemberLabel(
  member: NonNullable<CaseDurationLookups["members"]>[number]
): string {
  const name = [member.first_name, member.last_name].filter(Boolean).join(" ")
  return name || member.email
}

/** The value picker for a change anchor's field. */
export function getChangeValuePicker(
  field: string,
  lookups: CaseDurationLookups = {}
): ChangeValuePicker {
  switch (field) {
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
  }
  if (isMembershipField(field)) {
    return { kind: "membership" }
  }
  if (field.startsWith("dropdown:")) {
    const definitionId = field.slice("dropdown:".length)
    const definition = lookups.dropdowns?.find((d) => d.id === definitionId)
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
  return { kind: "none" }
}

/** A readable label for a change anchor's field, such as "Tag: Phishing". */
export function getChangeFieldLabel(
  field: string,
  lookups: CaseDurationLookups = {}
): string {
  const fixed = FIXED_CHANGE_FIELDS.find((option) => option.value === field)
  if (fixed) {
    return fixed.label
  }
  const wildcard = WILDCARD_CHANGE_FIELDS.find(
    (option) => option.value === field
  )
  if (wildcard) {
    return wildcard.label
  }
  if (field.startsWith("task:*:")) {
    const attribute = field.slice("task:*:".length)
    const label =
      TASK_CHANGE_ATTRIBUTES.find((option) => option.value === attribute)
        ?.label ?? attribute
    return `Any task's ${label}`
  }
  if (field.startsWith("field:")) {
    const ref = field.slice("field:".length)
    const name = lookups.fields?.find((f) => f.id === ref)?.display_name
    return `Field: ${name ?? ref}`
  }
  if (field.startsWith("tag:")) {
    const id = field.slice("tag:".length)
    const name = lookups.tags?.find((tag) => tag.id === id)?.name
    return `Tag: ${name ?? id}`
  }
  if (field.startsWith("dropdown:")) {
    const id = field.slice("dropdown:".length)
    const name = lookups.dropdowns?.find((d) => d.id === id)?.name
    return `Dropdown: ${name ?? id}`
  }
  return field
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

/** Readable parts of a change anchor, for the definitions table. */
export interface ChangeAnchorSummary {
  field: string
  from: string | null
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
        ACTOR_TYPE_OPTIONS.find((option) => option.value === type)?.label ??
        type
    ),
    ...(anchor.actor?.via ?? []).map((via) => VIA_SUMMARY_LABELS[via]),
    ...(anchor.actor?.overrides_only ? ["overrides only"] : []),
  ]
  return {
    field: getChangeFieldLabel(anchor.field, lookups),
    from: formatValues(anchor.from_values),
    to: formatValues(anchor.to_values),
    actor: actorParts.length > 0 ? actorParts.join(", ") : null,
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

/**
 * Turn a legacy event filter value (a list, one string or `{ $in: [...] }`)
 * into a list of strings.
 */
export function normalizeFilterValues(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value.filter((item): item is string => typeof item === "string")
  }
  if (typeof value === "string") {
    return [value]
  }
  if (
    value &&
    typeof value === "object" &&
    Array.isArray((value as { $in?: unknown[] }).$in)
  ) {
    const inArray = (value as { $in: unknown[] }).$in
    return inArray.filter((item): item is string => typeof item === "string")
  }
  return []
}

/** A labelled group of fields in the change field picker. */
export interface ChangeFieldGroup {
  label: string
  options: Array<{ value: string; label: string; description?: string }>
}

/** The fields a change anchor can name, grouped for the field picker. */
export function buildChangeFieldGroups(
  lookups: CaseDurationLookups = {}
): ChangeFieldGroup[] {
  const groups: ChangeFieldGroup[] = [
    { label: "Case", options: FIXED_CHANGE_FIELDS },
    {
      label: "Custom fields",
      options: (lookups.fields ?? [])
        .filter((field) => !field.reserved)
        .map((field) => ({
          value: `field:${field.id}`,
          label: field.display_name,
          // Custom fields can share a display name; the ref tells them apart.
          description: field.id,
        })),
    },
    {
      label: "Tags",
      options: (lookups.tags ?? []).map((tag) => ({
        value: `tag:${tag.id}`,
        label: tag.name,
      })),
    },
    {
      label: "Dropdowns",
      options: (lookups.dropdowns ?? []).map((dropdown) => ({
        value: `dropdown:${dropdown.id}`,
        label: dropdown.name,
      })),
    },
    {
      label: "Tasks",
      options: TASK_CHANGE_ATTRIBUTES.map((attribute) => ({
        value: `task:*:${attribute.value}`,
        label: `Any task's ${attribute.label}`,
      })),
    },
    { label: "Other", options: WILDCARD_CHANGE_FIELDS },
  ]
  return groups.filter((group) => group.options.length > 0)
}
