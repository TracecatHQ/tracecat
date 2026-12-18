"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { ChevronDownIcon, XIcon } from "lucide-react"
import { useEffect, useMemo, useState } from "react"
import { type UseFormReturn, useForm } from "react-hook-form"
import { parse, stringify } from "yaml"
import { z } from "zod"
import type { ScheduleCreate } from "@/client"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import { Button } from "@/components/ui/button"
import { Calendar } from "@/components/ui/calendar"
import {
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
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
import {
  type Duration,
  durationSchema,
  durationToISOString,
  parseISODuration,
} from "@/lib/time"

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
    timeout: z.number().optional(),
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

/** Schedule type, interval or cron, workflow inputs, timeout, offset, start and end fields. */
export function ScheduleFormFields({
  form,
  expectedInputs,
}: {
  form: UseFormReturn<ScheduleInputs>
  expectedInputs?: Record<string, unknown> | null
}) {
  const [startDatePickerOpen, setStartDatePickerOpen] = useState(false)
  const [endDatePickerOpen, setEndDatePickerOpen] = useState(false)
  const mode = form.watch("mode")
  const inputsYaml = form.watch("inputsYaml")

  const expectedTemplate = useMemo(
    () => buildExpectedInputsTemplate(expectedInputs),
    [expectedInputs]
  )

  return (
    <div className="space-y-4">
      <FormField
        control={form.control}
        name="mode"
        render={({ field }) => (
          <FormItem>
            <FormLabel className="text-xs text-foreground/80">
              Schedule type
            </FormLabel>
            <FormDescription className="text-xs">
              Choose between interval-based or cron-based scheduling.
            </FormDescription>
            <FormControl>
              <Select value={field.value} onValueChange={field.onChange}>
                <SelectTrigger className="h-8 text-xs">
                  <SelectValue placeholder="Select schedule type" />
                </SelectTrigger>
                <SelectContent className="text-xs">
                  <SelectItem value="interval">Interval</SelectItem>
                  <SelectItem value="cron">Cron</SelectItem>
                </SelectContent>
              </Select>
            </FormControl>
            <FormMessage />
          </FormItem>
        )}
      />

      {mode === "interval" && (
        <div className="grid grid-cols-2 gap-2">
          {DURATION_FIELDS.map(({ name, label }) => (
            <FormField
              key={name}
              control={form.control}
              name={name}
              render={({ field }) => (
                <FormItem>
                  <FormLabel className="text-xs text-foreground/80">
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
                  <FormMessage />
                </FormItem>
              )}
            />
          ))}
        </div>
      )}

      {mode === "cron" && (
        <FormField
          control={form.control}
          name="cronExpression"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs text-foreground/80">
                Cron expression
              </FormLabel>
              <FormDescription className="text-xs">
                Standard 5 or 6 field cron format, e.g.{" "}
                <code className="font-mono">0 0 * * *</code>.
              </FormDescription>
              <FormControl>
                <Input
                  type="text"
                  className="h-8 font-mono text-xs"
                  placeholder="0 0 * * *"
                  {...field}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
      )}

      <FormField
        control={form.control}
        name="inputsYaml"
        render={({ field }) => (
          <FormItem>
            <div className="flex items-center justify-between gap-2">
              <FormLabel className="text-xs text-foreground/80">
                Workflow inputs
              </FormLabel>
              {expectedTemplate && !inputsYaml?.trim() ? (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-6 px-2 text-[11px]"
                  onClick={() => {
                    field.onChange(expectedTemplate)
                    form.clearErrors("inputsYaml")
                  }}
                >
                  Prefill expected inputs
                </Button>
              ) : null}
            </div>
            <FormDescription className="text-xs">
              Optional YAML or JSON mapping passed as{" "}
              <code className="font-mono">TRIGGER</code> inputs on each run.
            </FormDescription>
            <FormControl>
              <CodeEditor
                value={field.value ?? ""}
                onChange={field.onChange}
                language="yaml"
                placeholder={expectedTemplate || "key: value"}
                className="[&_.cm-editor]:min-h-[140px]"
              />
            </FormControl>
            <FormMessage />
          </FormItem>
        )}
      />

      <FormField
        key="timeout"
        control={form.control}
        name="timeout"
        render={({ field }) => (
          <FormItem>
            <FormLabel className="text-xs text-foreground/80">
              Timeout
            </FormLabel>
            <FormDescription className="text-xs">
              Maximum time in seconds the workflow can run. Leave blank or 0 for
              no timeout.
            </FormDescription>
            <FormControl>
              <Input
                type="number"
                className="h-8 text-xs"
                placeholder="Timeout (seconds)"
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

      {mode === "interval" && (
        <FormField
          key="offset"
          control={form.control}
          name="offset"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs text-foreground/80">
                Offset
              </FormLabel>
              <FormDescription className="text-xs">
                Optional delay before the first execution in ISO 8601 duration
                format (e.g. PT1H, P1D, PT30M).
              </FormDescription>
              <FormControl>
                <Input
                  type="text"
                  className="h-8 text-xs"
                  placeholder="PT1H (optional)"
                  {...field}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
      )}

      <FormField
        key="startAt"
        control={form.control}
        name="startAt"
        render={({ field }) => {
          const dateValue = field.value ? new Date(field.value) : undefined
          const timeValue = field.value
            ? new Date(field.value).toTimeString().slice(0, 8)
            : ""

          const handleDateChange = (date: Date | undefined) => {
            if (!date) {
              field.onChange("")
              setStartDatePickerOpen(false)
              return
            }

            const currentTime = field.value
              ? new Date(field.value).toTimeString().slice(0, 8)
              : "00:00:00"
            const [hours, minutes, seconds] = currentTime.split(":")
            date.setHours(
              Number.parseInt(hours, 10),
              Number.parseInt(minutes, 10),
              Number.parseInt(seconds, 10)
            )
            field.onChange(date.toISOString())
            setStartDatePickerOpen(false)
          }

          const handleTimeChange = (e: React.ChangeEvent<HTMLInputElement>) => {
            const timeStr = e.target.value
            const currentDate = field.value ? new Date(field.value) : new Date()

            const [hours, minutes, seconds] = timeStr.split(":")
            currentDate.setHours(
              Number.parseInt(hours || "0", 10),
              Number.parseInt(minutes || "0", 10),
              Number.parseInt(seconds || "0", 10)
            )
            field.onChange(currentDate.toISOString())
          }

          return (
            <FormItem>
              <FormLabel className="text-xs text-foreground/80">
                Start after
              </FormLabel>
              <FormDescription className="text-xs">
                Optional earliest date and time to begin running this schedule.
              </FormDescription>
              <FormControl>
                <div className="flex items-center gap-2">
                  <Popover
                    open={startDatePickerOpen}
                    onOpenChange={setStartDatePickerOpen}
                  >
                    <PopoverTrigger asChild>
                      <Button
                        type="button"
                        variant="outline"
                        className="h-8 w-32 justify-between text-xs font-normal"
                      >
                        {dateValue
                          ? dateValue.toLocaleDateString()
                          : "Select date"}
                        <ChevronDownIcon className="size-3.5" />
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
                    value={timeValue}
                    onChange={handleTimeChange}
                    className="h-8 w-auto bg-background text-xs appearance-none [&::-webkit-calendar-picker-indicator]:hidden [&::-webkit-calendar-picker-indicator]:appearance-none"
                  />
                  {field.value ? (
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="size-7 text-muted-foreground"
                      aria-label="Clear start time"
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

      <FormField
        key="endAt"
        control={form.control}
        name="endAt"
        render={({ field }) => {
          const dateValue = field.value ? new Date(field.value) : undefined
          const timeValue = field.value
            ? new Date(field.value).toTimeString().slice(0, 8)
            : ""

          const handleDateChange = (date: Date | undefined) => {
            if (!date) {
              field.onChange("")
              setEndDatePickerOpen(false)
              return
            }

            const currentTime = field.value
              ? new Date(field.value).toTimeString().slice(0, 8)
              : "00:00:00"
            const [hours, minutes, seconds] = currentTime.split(":")
            date.setHours(
              Number.parseInt(hours, 10),
              Number.parseInt(minutes, 10),
              Number.parseInt(seconds, 10)
            )
            field.onChange(date.toISOString())
            setEndDatePickerOpen(false)
          }

          const handleTimeChange = (e: React.ChangeEvent<HTMLInputElement>) => {
            const timeStr = e.target.value
            const currentDate = field.value ? new Date(field.value) : new Date()

            const [hours, minutes, seconds] = timeStr.split(":")
            currentDate.setHours(
              Number.parseInt(hours || "0", 10),
              Number.parseInt(minutes || "0", 10),
              Number.parseInt(seconds || "0", 10)
            )
            field.onChange(currentDate.toISOString())
          }

          return (
            <FormItem>
              <FormLabel className="text-xs text-foreground/80">
                End by
              </FormLabel>
              <FormDescription className="text-xs">
                Optional latest date and time after which the schedule will stop
                running.
              </FormDescription>
              <FormControl>
                <div className="flex items-center gap-2">
                  <Popover
                    open={endDatePickerOpen}
                    onOpenChange={setEndDatePickerOpen}
                  >
                    <PopoverTrigger asChild>
                      <Button
                        type="button"
                        variant="outline"
                        className="h-8 w-32 justify-between text-xs font-normal"
                      >
                        {dateValue
                          ? dateValue.toLocaleDateString()
                          : "Select date"}
                        <ChevronDownIcon className="size-3.5" />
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
                    value={timeValue}
                    onChange={handleTimeChange}
                    className="h-8 w-auto bg-background text-xs appearance-none [&::-webkit-calendar-picker-indicator]:hidden [&::-webkit-calendar-picker-indicator]:appearance-none"
                  />
                  {field.value ? (
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="size-7 text-muted-foreground"
                      aria-label="Clear end time"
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
    </div>
  )
}
