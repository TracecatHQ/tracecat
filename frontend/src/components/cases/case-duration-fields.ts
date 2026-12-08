import type {
  CaseDropdownDefinitionRead,
  CaseFieldRead,
  CaseTagRead,
  WorkspaceMember,
} from "@/client"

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

/**
 * Task attributes that task creation writes change lines for, so "Ignore
 * values set at creation" applies to `task:*:<attribute>` fields on them.
 * Mirrors `TASK_CREATED_LINE_ATTRIBUTES` in `tracecat/cases/constants.py`.
 */
export const CREATION_VALUE_TASK_ATTRIBUTES: readonly TaskChangeAttribute[] = [
  "title",
  "description",
  "priority",
  "assignee",
  "response_action_id",
  "default_trigger_values",
]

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
 * Whether creating a case or a task writes change lines for a field, so an
 * anchor on it can ignore the values the case or task was created with.
 * Mirrors `has_creation_lines` in `tracecat/cases/change_fields.py`.
 */
export function fieldHasCreationValues(field: string): boolean {
  const parsed = parseChangeField(field)
  switch (parsed.kind) {
    case "fixed":
      return CREATION_VALUE_FIXED_FIELDS.includes(parsed.name)
    case "custom":
      return true
    case "task":
      return CREATION_VALUE_TASK_ATTRIBUTES.includes(parsed.attribute)
    case "tag":
    case "dropdown":
    case "wildcard":
    case "unknown":
      return false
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

/** Whether changes to any item of this kind are added (true) or removed (false). */
export function isMembershipItem(item: ChangeWildcardItem): boolean {
  switch (item) {
    case "row":
    case "sub_case":
      return true
    // Attachment lines hold the attachment's value, not true or false.
    case "attachment":
      return false
  }
}

/** Workspace data used to name tags, custom fields, dropdowns and members. */
export interface CaseDurationLookups {
  /** Change anchors name tags by ID; legacy tag event filters by ref. */
  tags?: Array<Pick<CaseTagRead, "id" | "ref" | "name">>
  fields?: Array<Pick<CaseFieldRead, "id" | "display_name" | "reserved">>
  dropdowns?: Array<Pick<CaseDropdownDefinitionRead, "id" | "name" | "options">>
  members?: Array<
    Pick<WorkspaceMember, "user_id" | "email" | "first_name" | "last_name">
  >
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
