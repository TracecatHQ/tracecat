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

const FIXED_CHANGE_FIELD_NAMES = [
  "status",
  "priority",
  "severity",
  "verdict",
  "assignee",
  "summary",
  "description",
  "payload",
  "parent",
] as const

/**
 * A fixed case field a change anchor can name. Mirrors `FIXED_CHANGE_FIELDS`
 * in `tracecat/cases/constants.py`.
 */
export type FixedChangeFieldName = (typeof FIXED_CHANGE_FIELD_NAMES)[number]

const FIXED_CHANGE_FIELD_LABELS: Record<FixedChangeFieldName, string> = {
  status: "Status",
  priority: "Priority",
  severity: "Severity",
  verdict: "Verdict",
  assignee: "Assignee",
  summary: "Summary",
  description: "Description",
  payload: "Payload",
  parent: "Parent case",
}

/** Labels of the fixed case fields a change anchor can name. */
export const FIXED_CHANGE_FIELDS: Array<{
  value: FixedChangeFieldName
  label: string
}> = FIXED_CHANGE_FIELD_NAMES.map((name) => ({
  value: name,
  label: FIXED_CHANGE_FIELD_LABELS[name],
}))

/**
 * Fixed fields that case creation writes change lines for, so "Ignore values
 * set at creation" applies to them. Custom fields (`field:<ref>`) get creation
 * lines too. Mirrors `CREATED_LINE_FIXED_FIELDS` in
 * `tracecat/cases/constants.py`; the API rejects `ignore_creation` on any
 * other field.
 */
export const CREATION_VALUE_FIXED_FIELDS: readonly FixedChangeFieldName[] = [
  "priority",
  "severity",
  "verdict",
  "assignee",
  "summary",
  "description",
]

const TASK_CHANGE_ATTRIBUTE_NAMES = [
  "status",
  "priority",
  "assignee",
  "workflow",
  "title",
  "description",
  "response_action_id",
  "default_trigger_values",
] as const

/** A task attribute a `task:*:<attribute>` field can name. */
export type TaskChangeAttribute = (typeof TASK_CHANGE_ATTRIBUTE_NAMES)[number]

const TASK_CHANGE_ATTRIBUTE_LABELS: Record<TaskChangeAttribute, string> = {
  status: "status",
  priority: "priority",
  assignee: "assignee",
  workflow: "workflow",
  title: "title",
  description: "description",
  response_action_id: "response action",
  default_trigger_values: "default trigger values",
}

/** Task attributes a `task:*:<attribute>` field can name, with labels. */
export const TASK_CHANGE_ATTRIBUTES: Array<{
  value: TaskChangeAttribute
  label: string
}> = TASK_CHANGE_ATTRIBUTE_NAMES.map((name) => ({
  value: name,
  label: TASK_CHANGE_ATTRIBUTE_LABELS[name],
}))

const WILDCARD_CHANGE_ITEMS = ["attachment", "row", "sub_case"] as const

/** The kind of item an `<item>:*` field matches any of. */
export type ChangeWildcardItem = (typeof WILDCARD_CHANGE_ITEMS)[number]

const WILDCARD_CHANGE_LABELS: Record<ChangeWildcardItem, string> = {
  attachment: "Any attachment",
  row: "Any linked row",
  sub_case: "Any sub-case",
}

/**
 * A change anchor's field key, parsed. See {@link parseChangeField} for the
 * key grammar.
 */
export type ParsedChangeField =
  | { kind: "fixed"; name: FixedChangeFieldName }
  | { kind: "custom"; ref: string }
  | { kind: "tag"; id: string }
  | { kind: "dropdown"; id: string }
  | { kind: "task"; attribute: TaskChangeAttribute }
  | { kind: "wildcard"; item: ChangeWildcardItem }
  | { kind: "unknown"; raw: string }

/** A parsed field key the builder can write back as a string. */
export type KnownChangeField = Exclude<ParsedChangeField, { kind: "unknown" }>

function isOneOf<T extends string>(
  values: readonly T[],
  value: string
): value is T {
  return (values as readonly string[]).includes(value)
}

/** The part of `field` after `prefix`, or null if it has no such prefix. */
function stripPrefix(field: string, prefix: string): string | null {
  if (!field.startsWith(prefix) || field.length === prefix.length) {
    return null
  }
  return field.slice(prefix.length)
}

/**
 * Parse a change anchor's field key. The grammar mirrors `is_change_field` in
 * `tracecat/cases/durations/schemas.py`:
 *
 * - `status`, `priority`, ...: a fixed case field
 * - `field:<ref>`: a custom field
 * - `tag:<tag_id>`: a tag (values true when added, false when removed)
 * - `dropdown:<definition_id>`: a dropdown (values are option IDs)
 * - `task:*:<attribute>`: an attribute of any task
 * - `attachment:*`, `row:*`, `sub_case:*`: any attachment, linked row or
 *   sub-case
 *
 * Anything else, including an empty string, is `unknown`.
 */
export function parseChangeField(field: string): ParsedChangeField {
  if (isOneOf(FIXED_CHANGE_FIELD_NAMES, field)) {
    return { kind: "fixed", name: field }
  }
  const item = field.endsWith(":*") ? field.slice(0, -":*".length) : null
  if (item !== null && isOneOf(WILDCARD_CHANGE_ITEMS, item)) {
    return { kind: "wildcard", item }
  }
  const attribute = stripPrefix(field, "task:*:")
  if (attribute !== null && isOneOf(TASK_CHANGE_ATTRIBUTE_NAMES, attribute)) {
    return { kind: "task", attribute }
  }
  const ref = stripPrefix(field, "field:")
  if (ref !== null) {
    return { kind: "custom", ref }
  }
  const tagId = stripPrefix(field, "tag:")
  if (tagId !== null) {
    return { kind: "tag", id: tagId }
  }
  const dropdownId = stripPrefix(field, "dropdown:")
  if (dropdownId !== null) {
    return { kind: "dropdown", id: dropdownId }
  }
  return { kind: "unknown", raw: field }
}

/** The field key for a parsed field; the inverse of {@link parseChangeField}. */
export function formatChangeField(field: KnownChangeField): string {
  switch (field.kind) {
    case "fixed":
      return field.name
    case "custom":
      return `field:${field.ref}`
    case "tag":
      return `tag:${field.id}`
    case "dropdown":
      return `dropdown:${field.id}`
    case "task":
      return `task:*:${field.attribute}`
    case "wildcard":
      return `${field.item}:*`
  }
}

/** Fields that match any attachment, linked table row or sub-case. */
export const WILDCARD_CHANGE_FIELDS: Array<{ value: string; label: string }> =
  WILDCARD_CHANGE_ITEMS.map((item) => ({
    value: formatChangeField({ kind: "wildcard", item }),
    label: WILDCARD_CHANGE_LABELS[item],
  }))

/**
 * Whether case creation writes change lines for a field, so an anchor on it
 * can ignore the values a case was created with. Mirrors
 * `field_has_creation_lines` in `tracecat/cases/durations/schemas.py`.
 */
export function fieldHasCreationValues(field: string): boolean {
  const parsed = parseChangeField(field)
  switch (parsed.kind) {
    case "fixed":
      return CREATION_VALUE_FIXED_FIELDS.includes(parsed.name)
    case "custom":
      return true
    case "tag":
    case "dropdown":
    case "task":
    case "wildcard":
    case "unknown":
      return false
  }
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

/** Whether a change field is a tag, linked row or sub-case (added/removed). */
export function isMembershipField(field: string): boolean {
  const parsed = parseChangeField(field)
  switch (parsed.kind) {
    case "tag":
      return true
    case "wildcard":
      return isMembershipItem(parsed.item)
    case "fixed":
    case "custom":
    case "dropdown":
    case "task":
    case "unknown":
      return false
  }
}

function isMembershipItem(item: ChangeWildcardItem): boolean {
  switch (item) {
    case "row":
    case "sub_case":
      return true
    // Attachment lines hold the attachment's value, not true or false.
    case "attachment":
      return false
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

/** A readable label for a change anchor's field, such as "Tag: Phishing". */
export function getChangeFieldLabel(
  field: string,
  lookups: CaseDurationLookups = {}
): string {
  const parsed = parseChangeField(field)
  switch (parsed.kind) {
    case "fixed":
      return FIXED_CHANGE_FIELD_LABELS[parsed.name]
    case "wildcard":
      return WILDCARD_CHANGE_LABELS[parsed.item]
    case "task":
      return `Any task's ${TASK_CHANGE_ATTRIBUTE_LABELS[parsed.attribute]}`
    case "custom": {
      const name = lookups.fields?.find(
        (f) => f.id === parsed.ref
      )?.display_name
      return `Field: ${name ?? parsed.ref}`
    }
    case "tag": {
      const name = lookups.tags?.find((tag) => tag.id === parsed.id)?.name
      return `Tag: ${name ?? parsed.id}`
    }
    case "dropdown": {
      const name = lookups.dropdowns?.find((d) => d.id === parsed.id)?.name
      return `Dropdown: ${name ?? parsed.id}`
    }
    case "unknown":
      return parsed.raw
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

/** Readable parts of a change anchor, for the definitions table. */
export interface ChangeAnchorSummary {
  field: string
  /** What the anchor matches, such as "Status changed" or "Attachment added". */
  title: string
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
      from: null,
      to: null,
      actor,
      ignoreCreation: anchor.ignore_creation ?? false,
    }
  }
  return {
    field,
    title: `${field} changed`,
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
          value: formatChangeField({ kind: "custom", ref: field.id }),
          label: field.display_name,
          // Custom fields can share a display name; the ref tells them apart.
          description: field.id,
        })),
    },
    {
      label: "Tags",
      options: (lookups.tags ?? []).map((tag) => ({
        value: formatChangeField({ kind: "tag", id: tag.id }),
        label: tag.name,
      })),
    },
    {
      label: "Dropdowns",
      options: (lookups.dropdowns ?? []).map((dropdown) => ({
        value: formatChangeField({ kind: "dropdown", id: dropdown.id }),
        label: dropdown.name,
      })),
    },
    {
      label: "Tasks",
      options: TASK_CHANGE_ATTRIBUTES.map((attribute) => ({
        value: formatChangeField({
          kind: "task",
          attribute: attribute.value,
        }),
        label: `Any task's ${attribute.label}`,
      })),
    },
    { label: "Other", options: WILDCARD_CHANGE_FIELDS },
  ]
  return groups.filter((group) => group.options.length > 0)
}
