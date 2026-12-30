"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { ChevronDownIcon, ChevronRightIcon, XIcon } from "lucide-react"
import { useEffect, useMemo, useState } from "react"
import { type UseFormReturn, useForm } from "react-hook-form"
import { parse, stringify } from "yaml"
import { z } from "zod"
import type { ScheduleCreate } from "@/client"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import { Button } from "@/components/ui/button"
import { Calendar } from "@/components/ui/calendar"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { type ToggleTabOption, ToggleTabs } from "@/components/ui/toggle-tabs"
import {
  type Duration,
  durationSchema,
  durationToISOString,
  parseISODuration,
} from "@/lib/time"
import { cn } from "@/lib/utils"

/*
 * The schedule settings form, shared by the workflow page's schedule dialogs
 * and the Triggers tab's schedule create/edit dialogs. Callers wrap the fields
 * in `<Form {...form}>` and their own `<form>`.
 */

const ISO_8601_DURATION_REGEX =
  /^P(?!$)(\d+(?:\.\d+)?Y)?(\d+(?:\.\d+)?M)?(\d+(?:\.\d+)?W)?(\d+(?:\.\d+)?D)?(T(\d+(?:\.\d+)?H)?(\d+(?:\.\d+)?M)?(\d+(?:\.\d+)?S)?)?$/

const BASIC_CRON_REGEX = /^(\S+\s+){4,5}\S+$/

const DURATION_FIELDS = [
  { name: "duration.years", label: "Years" },
  { name: "duration.months", label: "Months" },
  { name: "duration.weeks", label: "Weeks" },
  { name: "duration.days", label: "Days" },
  { name: "duration.hours", label: "Hours" },
  { name: "duration.minutes", label: "Minutes" },
  { name: "duration.seconds", label: "Seconds" },
] as const

const EMPTY_DURATION: Duration = {
  years: 0,
  months: 0,
  weeks: 0,
  days: 0,
  hours: 0,
  minutes: 0,
  seconds: 0,
}

const durationNumber = z.coerce.number().int().nonnegative().catch(0)

const rawDurationSchema = z.object({
  years: durationNumber,
  months: durationNumber,
  weeks: durationNumber,
  days: durationNumber,
  hours: durationNumber,
  minutes: durationNumber,
  seconds: durationNumber,
})

/**
 * Parse a YAML or JSON string into schedule trigger inputs.
 *
 * Returns `null` for an empty document, and throws when the document is not a
 * mapping of input names to values.
 */
export function parseScheduleInputs(
  source: string | undefined
): Record<string, unknown> | null {
  if (!source || source.trim() === "") {
    return null
  }
  const parsed: unknown = parse(source)
  if (parsed === null || parsed === undefined) {
    return null
  }
  if (typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(
      "Inputs must be a YAML or JSON mapping of input names to values."
    )
  }
  const record: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(parsed)) {
    record[key] = value
  }
  return record
}

/** Format saved schedule inputs as YAML for display or editing. */
export function formatScheduleInputs(
  inputs: Record<string, unknown> | null | undefined
): string {
  if (!inputs || Object.keys(inputs).length === 0) {
    return ""
  }
  return stringify(inputs).trimEnd()
}

/** Build a YAML template from a workflow's `expects` definition. */
export function buildExpectedInputsTemplate(
  expectedInputs: Record<string, unknown> | null | undefined
): string {
  if (!expectedInputs) {
    return ""
  }
  const entries = Object.entries(expectedInputs)
  if (entries.length === 0) {
    return ""
  }
  const template: Record<string, unknown> = {}
  for (const [key, spec] of entries) {
    if (spec && typeof spec === "object" && !Array.isArray(spec)) {
      if ("default" in spec && spec.default !== undefined) {
        template[key] = spec.default
        continue
      }
      if ("type" in spec && typeof spec.type === "string") {
        const normalized = spec.type.toLowerCase().split("|")[0].trim()
        if (normalized === "bool" || normalized === "boolean") {
          template[key] = false
          continue
        }
        if (
          normalized === "int" ||
          normalized === "float" ||
          normalized === "number"
        ) {
          template[key] = 0
          continue
        }
        if (normalized.startsWith("list") || normalized === "array") {
          template[key] = []
          continue
        }
        if (normalized.startsWith("dict") || normalized === "object") {
          template[key] = {}
          continue
        }
      }
    }
    template[key] = ""
  }
  return stringify(template).trimEnd()
}

/** Initial values for editing an existing schedule or schedule trigger. */
export interface ScheduleInitialValues {
  cron?: string | null
  every?: string | null
  offset?: string | null
  start_at?: string | null
  end_at?: string | null
  timeout?: number | null
  inputs?: Record<string, unknown> | null
}

function initialDuration(every: string | null | undefined): Duration {
  if (!every) {
    return { ...EMPTY_DURATION }
  }
  try {
    const parsed = parseISODuration(every)
    return {
      ...parsed,
      days: parsed.days + parsed.weeks * 7,
      weeks: 0,
    }
  } catch {
    return { ...EMPTY_DURATION }
  }
}

/** Zod schema validating schedule settings and optional YAML/JSON inputs. */
export const scheduleInputsSchema = z
  .object({
    mode: z.enum(["interval", "cron"]).default("interval"),
    duration: rawDurationSchema,
    cronExpression: z.string().optional(),
    inputsYaml: z.string().optional(),
    timeout: z.number().min(0, "Timeout must be 0 or greater").optional(),
    offset: z.string().optional(),
    startAt: z.string().optional(),
    endAt: z.string().optional(),
  })
  .superRefine((values, ctx) => {
    if (values.mode === "interval") {
      try {
        // Validates at least one component and positive numbers
        durationSchema.parse(values.duration)
      } catch (error) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["duration.seconds"],
          message:
            error instanceof Error
              ? error.message
              : "Please provide a valid interval duration.",
        })
      }

      if (values.offset && values.offset.trim() !== "") {
        if (!ISO_8601_DURATION_REGEX.test(values.offset)) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            path: ["offset"],
            message:
              "Must be a valid ISO 8601 duration string (e.g., PT1H, P1D, PT30M)",
          })
        }
      }
    } else {
      const cron = values.cronExpression?.trim()
      if (!cron) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["cronExpression"],
          message: "Cron expression is required for cron schedules.",
        })
      } else if (!BASIC_CRON_REGEX.test(cron)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["cronExpression"],
          message: "Enter a valid cron expression with 5 or 6 fields.",
        })
      }

      if (values.offset) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["offset"],
          message: "Offset is only supported for interval schedules.",
        })
      }
    }

    if (values.inputsYaml && values.inputsYaml.trim() !== "") {
      try {
        parseScheduleInputs(values.inputsYaml)
      } catch (error) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["inputsYaml"],
          message:
            error instanceof Error
              ? error.message
              : "Enter valid YAML or JSON inputs.",
        })
      }
    }

    const startAt = values.startAt?.trim()
    const endAt = values.endAt?.trim()

    const parseDate = (value: string) => {
      const parsed = Date.parse(value)
      return Number.isNaN(parsed) ? null : parsed
    }

    if (startAt) {
      if (parseDate(startAt) === null) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["startAt"],
          message: "Enter a valid start date and time.",
        })
      }
    }

    if (endAt) {
      if (parseDate(endAt) === null) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["endAt"],
          message: "Enter a valid end date and time.",
        })
      }
    }

    if (startAt && endAt) {
      const start = parseDate(startAt)
      const end = parseDate(endAt)
      if (start !== null && end !== null && start > end) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["endAt"],
          message: "End time must be after the start time.",
        })
      }
    }
  })

/** Form values for {@link ScheduleFormFields}. */
export type ScheduleInputs = z.infer<typeof scheduleInputsSchema>

/** The schedule settings a create or update request carries. */
export type ScheduleSettings = Pick<
  ScheduleCreate,
  "every" | "offset" | "cron" | "timeout" | "start_at" | "end_at" | "inputs"
>

/** A form over the schedule settings, starting blank or from an existing schedule. */
export function useScheduleForm(
  initial?: ScheduleInitialValues
): UseFormReturn<ScheduleInputs> {
  const form = useForm<ScheduleInputs>({
    resolver: zodResolver(scheduleInputsSchema),
    defaultValues: {
      mode: initial?.cron ? "cron" : "interval",
      duration: initialDuration(initial?.every),
      cronExpression: initial?.cron ?? "",
      inputsYaml: formatScheduleInputs(initial?.inputs),
      timeout:
        typeof initial?.timeout === "number" && initial.timeout > 0
          ? initial.timeout
          : undefined,
      offset: initial?.offset ?? "",
      startAt: initial?.start_at ?? "",
      endAt: initial?.end_at ?? "",
    },
  })
  const mode = form.watch("mode")

  useEffect(() => {
    if (mode === "cron") {
      form.setValue("offset", "")
      form.clearErrors(["offset"])
    } else {
      form.clearErrors(["cronExpression"])
    }
  }, [form, mode])

  return form
}

/** Turn validated form values into the API's schedule settings. */
export function scheduleInputsToSettings(
  values: ScheduleInputs,
  options?: { clearUnset?: boolean }
): ScheduleSettings {
  const {
    mode,
    duration,
    cronExpression,
    inputsYaml,
    timeout,
    offset,
    startAt,
    endAt,
  } = values
  const clearUnset = options?.clearUnset === true
  const settings: ScheduleSettings = {}

  const sanitizedTimeout =
    typeof timeout === "number" && !Number.isNaN(timeout) ? timeout : undefined
  if (sanitizedTimeout !== undefined) {
    settings.timeout = sanitizedTimeout
  } else if (clearUnset) {
    settings.timeout = 0
  }

  if (mode === "interval") {
    const parsedDuration = durationSchema.parse(duration)
    settings.every = durationToISOString(parsedDuration)
    if (clearUnset) {
      settings.cron = null
    }
    if (offset && offset.trim() !== "") {
      settings.offset = offset
    } else if (clearUnset) {
      settings.offset = null
    }
  } else {
    const cron = cronExpression?.trim()
    if (cron) {
      settings.cron = cron
    }
    if (clearUnset) {
      settings.every = null
      settings.offset = null
    }
  }

  const parsedInputs = parseScheduleInputs(inputsYaml)
  if (parsedInputs !== null) {
    settings.inputs = parsedInputs
  } else if (clearUnset) {
    settings.inputs = null
  }

  const convertDateTime = (value?: string) => {
    const trimmed = value?.trim()
    if (!trimmed) return undefined
    const parsed = Date.parse(trimmed)
    return Number.isNaN(parsed) ? undefined : new Date(parsed).toISOString()
  }

  const startAtIso = convertDateTime(startAt)
  if (startAtIso) {
    settings.start_at = startAtIso
  } else if (clearUnset) {
    settings.start_at = null
  }

  const endAtIso = convertDateTime(endAt)
  if (endAtIso) {
    settings.end_at = endAtIso
  } else if (clearUnset) {
    settings.end_at = null
  }

  return settings
}

const INTERVAL_UNITS = [
  { value: "seconds", label: "Seconds" },
  { value: "minutes", label: "Minutes" },
  { value: "hours", label: "Hours" },
  { value: "days", label: "Days" },
  { value: "weeks", label: "Weeks" },
  { value: "months", label: "Months" },
  { value: "years", label: "Years" },
] as const

type IntervalUnit = (typeof INTERVAL_UNITS)[number]["value"]

const CUSTOM_INTERVAL = "custom"

const SCHEDULE_MODE_OPTIONS: ToggleTabOption<ScheduleInputs["mode"]>[] = [
  { value: "interval", content: "Interval" },
  { value: "cron", content: "Cron" },
]

/**
 * The single unit an interval is expressed in, or `custom` when it mixes
 * units (such as 1 hour 30 minutes) and needs the per-unit fields.
 */
function intervalUnitOf(
  duration: ScheduleInputs["duration"]
): IntervalUnit | typeof CUSTOM_INTERVAL {
  const used = INTERVAL_UNITS.filter(
    ({ value }) => Number(duration?.[value] ?? 0) > 0
  )
  if (used.length > 1) return CUSTOM_INTERVAL
  return used[0]?.value ?? "minutes"
}

function ScheduleDateTimeField({
  form,
  name,
  label,
}: {
  form: UseFormReturn<ScheduleInputs>
  name: "startAt" | "endAt"
  label: string
}) {
  const [pickerOpen, setPickerOpen] = useState(false)
  return (
    <FormField
      control={form.control}
      name={name}
      render={({ field }) => {
        const dateValue = field.value ? new Date(field.value) : undefined
        const timeValue = dateValue ? dateValue.toTimeString().slice(0, 8) : ""

        const handleDateChange = (date: Date | undefined) => {
          setPickerOpen(false)
          if (!date) {
            field.onChange("")
            return
          }
          const [hours, minutes, seconds] = (timeValue || "00:00:00").split(":")
          date.setHours(
            Number.parseInt(hours, 10),
            Number.parseInt(minutes, 10),
            Number.parseInt(seconds, 10)
          )
          field.onChange(date.toISOString())
        }

        const handleTimeChange = (e: React.ChangeEvent<HTMLInputElement>) => {
          const next = dateValue ? new Date(dateValue) : new Date()
          const [hours, minutes, seconds] = e.target.value.split(":")
          next.setHours(
            Number.parseInt(hours || "0", 10),
            Number.parseInt(minutes || "0", 10),
            Number.parseInt(seconds || "0", 10)
          )
          field.onChange(next.toISOString())
        }

        return (
          <FormItem>
            <FormLabel className="text-xs text-foreground/80">
              {label}
            </FormLabel>
            <FormControl>
              <div className="flex items-center gap-1">
                <Popover open={pickerOpen} onOpenChange={setPickerOpen}>
                  <PopoverTrigger asChild>
                    <Button
                      type="button"
                      variant="outline"
                      className="h-8 min-w-0 flex-1 justify-between px-2 text-xs font-normal"
                    >
                      <span
                        className={cn(
                          "truncate",
                          !dateValue && "text-muted-foreground"
                        )}
                      >
                        {dateValue
                          ? dateValue.toLocaleDateString()
                          : "Any date"}
                      </span>
                      <ChevronDownIcon className="size-3.5 shrink-0" />
                    </Button>
                  </PopoverTrigger>
                  <PopoverContent
                    className="w-auto overflow-hidden p-0"
                    align="start"
                    portal={true}
                  >
                    <Calendar
                      mode="single"
                      selected={dateValue}
                      captionLayout="dropdown"
                      onSelect={handleDateChange}
                    />
                  </PopoverContent>
                </Popover>
                <Input
                  type="time"
                  step="1"
                  aria-label={`${label} time`}
                  value={timeValue}
                  onChange={handleTimeChange}
                  className="h-8 w-auto bg-background px-2 text-xs appearance-none [&::-webkit-calendar-picker-indicator]:hidden [&::-webkit-calendar-picker-indicator]:appearance-none"
                />
                {field.value ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="size-7 shrink-0 text-muted-foreground"
                    aria-label={`Clear ${label.toLowerCase()}`}
                    onClick={() => field.onChange("")}
                  >
                    <XIcon className="size-3.5" />
                  </Button>
                ) : null}
              </div>
            </FormControl>
            <FormMessage />
          </FormItem>
        )
      }}
    />
  )
}

/**
 * Schedule fields: when it runs, the workflow inputs each run receives, and
 * the optional timeout, offset, start and end under "Advanced".
 */
export function ScheduleFormFields({
  form,
  expectedInputs,
  readOnly = false,
}: {
  form: UseFormReturn<ScheduleInputs>
  expectedInputs?: Record<string, unknown> | null
  readOnly?: boolean
}) {
  const mode = form.watch("mode")
  const inputsYaml = form.watch("inputsYaml")
  const duration = form.watch("duration")
  const [intervalUnit, setIntervalUnit] = useState(() =>
    intervalUnitOf(form.getValues("duration"))
  )
  const [advancedOpen, setAdvancedOpen] = useState(() => {
    const { timeout, offset, startAt, endAt } = form.getValues()
    return Boolean(timeout || offset || startAt || endAt)
  })
  const { errors } = form.formState
  const hasAdvancedError = Boolean(
    errors.timeout || errors.offset || errors.startAt || errors.endAt
  )

  useEffect(() => {
    if (hasAdvancedError) setAdvancedOpen(true)
  }, [hasAdvancedError])

  const expectedTemplate = useMemo(
    () => buildExpectedInputsTemplate(expectedInputs),
    [expectedInputs]
  )

  const setSingleUnitInterval = (unit: IntervalUnit, amount: number) => {
    form.setValue(
      "duration",
      { ...EMPTY_DURATION, [unit]: Math.max(0, Math.floor(amount) || 0) },
      { shouldDirty: true, shouldValidate: form.formState.isSubmitted }
    )
  }
  const intervalAmount =
    intervalUnit === CUSTOM_INTERVAL ? 0 : Number(duration?.[intervalUnit] ?? 0)

  return (
    <div className="space-y-5">
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs text-foreground/80">Runs</Label>
          <ToggleTabs
            size="sm"
            options={SCHEDULE_MODE_OPTIONS}
            value={mode}
            onValueChange={(value) =>
              form.setValue("mode", value, { shouldDirty: true })
            }
          />
        </div>

        {mode === "interval" && (
          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <span className="text-xs text-muted-foreground">Every</span>
              {intervalUnit !== CUSTOM_INTERVAL && (
                <Input
                  type="number"
                  min={0}
                  aria-label="Interval"
                  className="h-8 w-24 text-xs"
                  value={intervalAmount || ""}
                  placeholder="0"
                  onChange={(e) =>
                    setSingleUnitInterval(
                      intervalUnit,
                      Number.parseInt(e.target.value, 10)
                    )
                  }
                />
              )}
              <Select
                value={intervalUnit}
                onValueChange={(value) => {
                  const unit = INTERVAL_UNITS.find(
                    (candidate) => candidate.value === value
                  )?.value
                  if (!unit) {
                    setIntervalUnit(CUSTOM_INTERVAL)
                    return
                  }
                  setIntervalUnit(unit)
                  setSingleUnitInterval(
                    unit,
                    intervalUnit === CUSTOM_INTERVAL
                      ? Number(duration?.[unit] ?? 0)
                      : intervalAmount
                  )
                }}
              >
                <SelectTrigger
                  className="h-8 w-36 text-xs"
                  aria-label="Interval unit"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {INTERVAL_UNITS.map(({ value, label }) => (
                    <SelectItem key={value} value={value} className="text-xs">
                      {label}
                    </SelectItem>
                  ))}
                  <SelectItem value={CUSTOM_INTERVAL} className="text-xs">
                    Custom
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
            {intervalUnit === CUSTOM_INTERVAL && (
              <div className="grid grid-cols-3 gap-2">
                {DURATION_FIELDS.map(({ name, label }) => (
                  <FormField
                    key={name}
                    control={form.control}
                    name={name}
                    render={({ field }) => (
                      <FormItem className="space-y-1">
                        <FormLabel className="text-xs text-muted-foreground">
                          {label}
                        </FormLabel>
                        <FormControl>
                          <Input
                            type="number"
                            className="h-8 text-xs"
                            placeholder={label}
                            value={Math.max(0, Number(field.value || 0))}
                            {...form.register(name, {
                              valueAsNumber: true,
                            })}
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                ))}
              </div>
            )}
            {errors.duration?.seconds?.message ? (
              <p className="text-xs text-destructive">
                {errors.duration.seconds.message}
              </p>
            ) : null}
          </div>
        )}

        {mode === "cron" && (
          <FormField
            control={form.control}
            name="cronExpression"
            render={({ field }) => (
              <FormItem>
                <FormControl>
                  <Input
                    type="text"
                    aria-label="Cron expression"
                    className="h-8 font-mono text-xs"
                    placeholder="0 9 * * *"
                    {...field}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
        )}
      </div>

      <FormField
        control={form.control}
        name="inputsYaml"
        render={({ field }) => (
          <FormItem>
            <div className="flex items-center justify-between gap-2">
              <FormLabel className="text-xs text-foreground/80">
                Workflow inputs
              </FormLabel>
              {expectedTemplate && !readOnly && !inputsYaml?.trim() ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-6 px-2 text-xs text-muted-foreground"
                  onClick={() => {
                    field.onChange(expectedTemplate)
                    form.clearErrors("inputsYaml")
                  }}
                >
                  Prefill expected inputs
                </Button>
              ) : null}
            </div>
            <FormControl>
              <CodeEditor
                value={field.value ?? ""}
                onChange={field.onChange}
                language="yaml"
                readOnly={readOnly}
                placeholder={expectedTemplate || "key: value"}
                className="[&_.cm-editor]:min-h-[220px]"
              />
            </FormControl>
            <FormDescription className="text-xs">
              YAML or JSON passed to every run. Leave empty for no inputs.
            </FormDescription>
            <FormMessage />
          </FormItem>
        )}
      />

      <Collapsible open={advancedOpen} onOpenChange={setAdvancedOpen}>
        <CollapsibleTrigger className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground">
          <ChevronRightIcon
            className={cn(
              "size-3.5 transition-transform",
              advancedOpen && "rotate-90"
            )}
          />
          Advanced
        </CollapsibleTrigger>
        <CollapsibleContent>
          <div className="grid grid-cols-2 gap-x-3 gap-y-4 pt-3">
            <FormField
              control={form.control}
              name="timeout"
              render={({ field }) => (
                <FormItem>
                  <FormLabel className="text-xs text-foreground/80">
                    Timeout (seconds)
                  </FormLabel>
                  <FormControl>
                    <Input
                      type="number"
                      className="h-8 text-xs"
                      placeholder="No timeout"
                      value={field.value ?? ""}
                      onBlur={field.onBlur}
                      name={field.name}
                      ref={field.ref}
                      onChange={(e) =>
                        field.onChange(
                          e.target.value
                            ? Number.parseFloat(e.target.value)
                            : undefined
                        )
                      }
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />
            {mode === "interval" ? (
              <FormField
                control={form.control}
                name="offset"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel className="text-xs text-foreground/80">
                      Offset
                    </FormLabel>
                    <FormControl>
                      <Input
                        type="text"
                        className="h-8 text-xs"
                        placeholder="ISO 8601 duration, e.g. PT1H"
                        {...field}
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            ) : (
              <div />
            )}
            <ScheduleDateTimeField
              form={form}
              name="startAt"
              label="Start after"
            />
            <ScheduleDateTimeField form={form} name="endAt" label="End by" />
          </div>
        </CollapsibleContent>
      </Collapsible>
    </div>
  )
}
