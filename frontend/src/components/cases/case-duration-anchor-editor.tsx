"use client"

import type { LucideIcon } from "lucide-react"
import { useMemo } from "react"
import { useFormContext, useWatch } from "react-hook-form"
import {
  ACTOR_TYPE_OPTIONS,
  ACTOR_VIA_OPTIONS,
  type CaseDurationAnchorKind,
  type CaseDurationFormValues,
  type ChangeValueOption,
  decodeChangeValue,
  encodeChangeValue,
  formatAnchorValue,
  getChangeValuePicker,
  getOfferedEventTypes,
  isBuilderEventType,
  MEMBERSHIP_OPTIONS,
  summarizeChangeAnchor,
} from "@/components/cases/case-duration-anchors"
import {
  buildChangeFieldGroups,
  type CaseDurationLookups,
  fieldHasCreationValues,
  getChangeFieldLabel,
} from "@/components/cases/case-duration-fields"
import {
  CASE_DURATION_SELECTION_OPTIONS,
  getCaseEventOption,
} from "@/components/cases/case-duration-options"
import {
  CaseFilterMultiSelect,
  type CaseFilterOption,
} from "@/components/cases/multiselect-case-filters"
import { Checkbox } from "@/components/ui/checkbox"
import {
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { ToggleTabs } from "@/components/ui/toggle-tabs"

const KIND_OPTIONS = [
  { value: "change" as const, content: "Field change" },
  { value: "event" as const, content: "Event" },
]

const ANY_MEMBERSHIP = "any"

/** Props for {@link CaseDurationAnchorEditor}. */
export interface CaseDurationAnchorEditorProps {
  side: "start" | "end"
  title: string
  icon: LucideIcon
  lookups: CaseDurationLookups
  /**
   * Whether field changes can be stored yet. Until then, the field change
   * mode is hidden and the event picker also lists the value changes that
   * need no filters.
   */
  changeAnchors: boolean
}

/**
 * Edits one anchor of the duration form: a field change (field, from and to
 * values, actor filter) or an event occurrence, and which match to use.
 *
 * Must be rendered inside a react-hook-form `Form` for
 * {@link CaseDurationFormValues}.
 */
export function CaseDurationAnchorEditor({
  side,
  title,
  icon: Icon,
  lookups,
  changeAnchors,
}: CaseDurationAnchorEditorProps) {
  const form = useFormContext<CaseDurationFormValues>()
  const kind = useWatch({ control: form.control, name: `${side}.kind` })
  // A stored field change keeps its toggle, so it can be switched to an event.
  const showKindToggle = changeAnchors || kind === "change"

  return (
    <section
      aria-label={title}
      className="space-y-4 rounded-md border bg-muted/20 p-4"
    >
      <div className="flex items-center justify-between gap-2">
        <h4 className="flex items-center gap-2 text-sm font-medium">
          <Icon className="size-3.5 text-muted-foreground" />
          <span>{title}</span>
        </h4>
        {showKindToggle && (
          <ToggleTabs<CaseDurationAnchorKind>
            size="sm"
            options={KIND_OPTIONS}
            value={kind}
            onValueChange={(next) =>
              form.setValue(`${side}.kind`, next, { shouldValidate: false })
            }
          />
        )}
      </div>
      {kind === "change" ? (
        <ChangeAnchorFields side={side} lookups={lookups} />
      ) : (
        <EventAnchorFields side={side} changeAnchors={changeAnchors} />
      )}
      <FormField
        control={form.control}
        name={`${side}.selection`}
        render={({ field }) => (
          <FormItem>
            <FormLabel className="text-xs">Occurrence</FormLabel>
            <Select value={field.value} onValueChange={field.onChange}>
              <FormControl>
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
              </FormControl>
              <SelectContent>
                {CASE_DURATION_SELECTION_OPTIONS.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <FormMessage />
          </FormItem>
        )}
      />
    </section>
  )
}

function EventAnchorFields({
  side,
  changeAnchors,
}: {
  side: "start" | "end"
  changeAnchors: boolean
}) {
  const form = useFormContext<CaseDurationFormValues>()
  const eventType = useWatch({
    control: form.control,
    name: `${side}.eventType`,
  })
  const offeredEventTypes = getOfferedEventTypes(changeAnchors)
  // A stored anchor's type that the picker doesn't list, legacy or not.
  const isUnlisted = !offeredEventTypes.includes(eventType)
  const isLegacy = isUnlisted && !isBuilderEventType(eventType)

  return (
    <FormField
      control={form.control}
      name={`${side}.eventType`}
      render={({ field }) => (
        <FormItem>
          <FormLabel className="text-xs">Event</FormLabel>
          <Select
            value={field.value}
            onValueChange={(value) => {
              form.setValue(`${side}.legacyFilters`, undefined)
              field.onChange(value)
            }}
          >
            <FormControl>
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
            </FormControl>
            <SelectContent>
              {isUnlisted && (
                <SelectItem value={eventType}>
                  {isLegacy
                    ? `${getCaseEventOption(eventType).label} (legacy)`
                    : getCaseEventOption(eventType).label}
                </SelectItem>
              )}
              {offeredEventTypes.map((value) => {
                const option = getCaseEventOption(value)
                return (
                  <SelectItem key={value} value={value}>
                    <span className="flex items-center gap-2">
                      <option.icon className="size-3.5 text-muted-foreground" />
                      <span>{option.label}</span>
                    </span>
                  </SelectItem>
                )
              })}
            </SelectContent>
          </Select>
          {isLegacy && (
            <p className="text-xs text-muted-foreground">
              This event type is kept as is. Pick a field change or another
              event to replace it.
            </p>
          )}
          <FormMessage />
        </FormItem>
      )}
    />
  )
}

function ChangeAnchorFields({
  side,
  lookups,
}: {
  side: "start" | "end"
  lookups: CaseDurationLookups
}) {
  const form = useFormContext<CaseDurationFormValues>()
  const fieldKey = useWatch({ control: form.control, name: `${side}.field` })
  const fieldGroups = useMemo(() => buildChangeFieldGroups(lookups), [lookups])
  const isKnownField = fieldGroups.some((group) =>
    group.options.some((option) => option.value === fieldKey)
  )
  const picker = useMemo(
    () => getChangeValuePicker(fieldKey, lookups),
    [fieldKey, lookups]
  )

  return (
    <>
      <FormField
        control={form.control}
        name={`${side}.field`}
        render={({ field }) => (
          <FormItem>
            <FormLabel className="text-xs">Field</FormLabel>
            <Select
              value={field.value}
              onValueChange={(value) => {
                form.setValue(`${side}.fromValues`, [])
                form.setValue(`${side}.toValues`, [])
                if (!fieldHasCreationValues(value)) {
                  form.setValue(`${side}.ignoreCreation`, false)
                }
                field.onChange(value)
              }}
            >
              <FormControl>
                <SelectTrigger>
                  <SelectValue placeholder="Select field" />
                </SelectTrigger>
              </FormControl>
              <SelectContent>
                {fieldKey && !isKnownField && (
                  <SelectItem value={fieldKey}>
                    {getChangeFieldLabel(fieldKey, lookups)}
                  </SelectItem>
                )}
                {fieldGroups.map((group) => (
                  <SelectGroup key={group.label}>
                    <SelectLabel>{group.label}</SelectLabel>
                    {group.options.map((option) => (
                      <SelectItem key={option.value} value={option.value}>
                        <span className="flex items-center gap-2">
                          <span>{option.label}</span>
                          {option.description && (
                            <span className="text-muted-foreground">
                              {option.description}
                            </span>
                          )}
                        </span>
                      </SelectItem>
                    ))}
                  </SelectGroup>
                ))}
              </SelectContent>
            </Select>
            <FormMessage />
          </FormItem>
        )}
      />

      {fieldKey && picker.kind === "options" && (
        <div className="grid gap-4 sm:grid-cols-2">
          <ChangeValuesField
            side={side}
            name="fromValues"
            label="From"
            fieldKey={fieldKey}
            options={picker.options}
            lookups={lookups}
          />
          <ChangeValuesField
            side={side}
            name="toValues"
            label="To"
            fieldKey={fieldKey}
            options={picker.options}
            lookups={lookups}
          />
        </div>
      )}
      {fieldKey && picker.kind === "membership" && (
        <FormField
          control={form.control}
          name={`${side}.toValues`}
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">Change</FormLabel>
              <Select
                value={
                  field.value.length === 1 &&
                  typeof field.value[0] === "boolean"
                    ? encodeChangeValue(field.value[0])
                    : ANY_MEMBERSHIP
                }
                onValueChange={(value) => {
                  field.onChange(
                    value === ANY_MEMBERSHIP ? [] : [decodeChangeValue(value)]
                  )
                  // The editor shows only the direction; a from-value stored
                  // through the API would contradict the new one.
                  form.setValue(`${side}.fromValues`, [])
                }}
              >
                <FormControl>
                  <SelectTrigger>
                    <SelectValue />
                  </SelectTrigger>
                </FormControl>
                <SelectContent>
                  <SelectItem value={ANY_MEMBERSHIP}>
                    Added or removed
                  </SelectItem>
                  {MEMBERSHIP_OPTIONS.map((option) => (
                    <SelectItem
                      key={encodeChangeValue(option.value)}
                      value={encodeChangeValue(option.value)}
                    >
                      {option.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <FormMessage />
            </FormItem>
          )}
        />
      )}
      {fieldKey && picker.kind === "none" && (
        <NoPickerNote side={side} fieldKey={fieldKey} lookups={lookups} />
      )}

      <div className="space-y-2">
        <p className="text-xs font-medium">Changed by</p>
        <div className="grid gap-4 sm:grid-cols-2">
          <FormField
            control={form.control}
            name={`${side}.actorTypes`}
            render={({ field }) => (
              <FormItem>
                <FormControl>
                  <CaseFilterMultiSelect
                    placeholder="Any actor"
                    value={field.value}
                    options={ACTOR_TYPE_OPTIONS}
                    onChange={field.onChange}
                  />
                </FormControl>
              </FormItem>
            )}
          />
          <FormField
            control={form.control}
            name={`${side}.actorVia`}
            render={({ field }) => (
              <FormItem>
                <FormControl>
                  <CaseFilterMultiSelect
                    placeholder="Any way"
                    value={field.value}
                    options={ACTOR_VIA_OPTIONS}
                    onChange={field.onChange}
                  />
                </FormControl>
              </FormItem>
            )}
          />
        </div>
        <CheckboxField
          side={side}
          name="overridesOnly"
          label="Only a person overriding an agent's or workflow's value"
        />
      </div>
      {fieldHasCreationValues(fieldKey) && (
        <CheckboxField
          side={side}
          name="ignoreCreation"
          label="Ignore values set at creation"
        />
      )}
    </>
  )
}

function ChangeValuesField({
  side,
  name,
  label,
  fieldKey,
  options,
  lookups,
}: {
  side: "start" | "end"
  name: "fromValues" | "toValues"
  label: string
  fieldKey: string
  options: ChangeValueOption[]
  lookups: CaseDurationLookups
}) {
  const form = useFormContext<CaseDurationFormValues>()
  return (
    <FormField
      control={form.control}
      name={`${side}.${name}`}
      render={({ field }) => {
        const selected = field.value.map(encodeChangeValue)
        const choices: CaseFilterOption[] = options.map((option) => ({
          value: encodeChangeValue(option.value),
          label: option.label,
        }))
        // Keep values the lists no longer offer, such as a removed member.
        for (const value of field.value) {
          const token = encodeChangeValue(value)
          if (!choices.some((choice) => choice.value === token)) {
            choices.push({
              value: token,
              label: formatAnchorValue(fieldKey, value, lookups),
            })
          }
        }
        return (
          <FormItem>
            <FormLabel className="text-xs">{label}</FormLabel>
            <FormControl>
              <CaseFilterMultiSelect
                placeholder="Any value"
                value={selected}
                options={choices}
                onChange={(next) =>
                  field.onChange(next.map((token) => decodeChangeValue(token)))
                }
              />
            </FormControl>
            <FormMessage />
          </FormItem>
        )
      }}
    />
  )
}

function NoPickerNote({
  side,
  fieldKey,
  lookups,
}: {
  side: "start" | "end"
  fieldKey: string
  lookups: CaseDurationLookups
}) {
  const form = useFormContext<CaseDurationFormValues>()
  const fromValues = useWatch({
    control: form.control,
    name: `${side}.fromValues`,
  })
  const toValues = useWatch({ control: form.control, name: `${side}.toValues` })
  const { attachmentChange, from, to } = summarizeChangeAnchor(
    {
      kind: "change",
      field: fieldKey,
      from_values: fromValues,
      to_values: toValues,
    },
    lookups
  )

  let text: string
  if (attachmentChange) {
    text = `Matches attachments being ${attachmentChange}.`
  } else if (from === null && to === null) {
    text = "Matches any change to this field."
  } else {
    text = `Matches changes from ${from ?? "any value"} to ${to ?? "any value"}.`
  }
  return <p className="text-xs text-muted-foreground">{text}</p>
}

function CheckboxField({
  side,
  name,
  label,
}: {
  side: "start" | "end"
  name: "overridesOnly" | "ignoreCreation"
  label: string
}) {
  const form = useFormContext<CaseDurationFormValues>()
  return (
    <FormField
      control={form.control}
      name={`${side}.${name}`}
      render={({ field }) => (
        <FormItem className="flex flex-row items-center gap-2 space-y-0">
          <FormControl>
            <Checkbox
              checked={field.value}
              onCheckedChange={(checked) => field.onChange(checked === true)}
            />
          </FormControl>
          <FormLabel className="text-xs font-normal">{label}</FormLabel>
        </FormItem>
      )}
    />
  )
}
