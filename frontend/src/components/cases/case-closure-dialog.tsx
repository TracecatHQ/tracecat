"use client"

import { closeBrackets } from "@codemirror/autocomplete"
import { history } from "@codemirror/commands"
import { json } from "@codemirror/lang-json"
import { bracketMatching } from "@codemirror/language"
import { linter, lintGutter } from "@codemirror/lint"
import { EditorView } from "@codemirror/view"
import CodeMirror from "@uiw/react-codemirror"
import { AlertTriangle } from "lucide-react"
import { useTheme } from "next-themes"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import type {
  CaseClosureProperty,
  CaseDropdownDefinitionRead,
  CaseDropdownValueRead,
  CaseFieldReadMinimal,
  CaseVerdict,
} from "@/client"
import { CaseDescriptionEditor } from "@/components/cases/case-description-editor"
import { VerdictSelect } from "@/components/cases/case-panel-selectors"
import { tracecatSyntaxHighlighting } from "@/components/editor/codemirror/syntax-highlight"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { CheckIndicator } from "@/components/ui/check-indicator"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  nonDismissableDialogProps,
} from "@/components/ui/dialog"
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
import { Textarea } from "@/components/ui/textarea"
import {
  isValidSqlIntegerInput,
  isValidSqlNumericInput,
} from "@/lib/sql-value-validation"

/**
 * Text inputs grow with their content and can be dragged taller, from one
 * input row up to the 400px cap the chat composer uses, so long values such
 * as closing notes stay visible without scrolling sideways.
 */
const CLOSURE_TEXT_FIELD_CLASS =
  "max-h-[400px] min-h-9 resize-y [field-sizing:content]"

interface CaseClosureDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  targetStatus: "closed" | "resolved"
  requiredProperties?: CaseClosureProperty[]
  requiredFields: CaseFieldReadMinimal[]
  requiredDropdowns: CaseDropdownDefinitionRead[]
  /** Pre-fill values from a single case. Omit for bulk mode. */
  currentFieldValues?: Record<string, unknown>
  currentDropdownValues?: CaseDropdownValueRead[]
  currentVerdict?: CaseVerdict | null
  /** Bulk mode: shows override warning, no pre-fill. */
  isBulk?: boolean
  selectedCount?: number
  onSubmit: (data: {
    verdict?: CaseVerdict
    fields: Record<string, unknown>
    dropdown_values: Array<{ definition_id: string; option_id: string }>
  }) => Promise<void>
}

/**
 * Dialog shown when a case (or cases) are being closed/resolved and
 * required-on-closure values are not yet filled in.
 */
export function CaseClosureDialog({
  open,
  onOpenChange,
  targetStatus,
  requiredProperties,
  requiredFields,
  requiredDropdowns,
  currentFieldValues,
  currentDropdownValues,
  currentVerdict,
  isBulk = false,
  selectedCount,
  onSubmit,
}: CaseClosureDialogProps) {
  const requiresVerdict = requiredProperties?.includes("verdict") ?? false
  const [verdict, setVerdict] = useState<CaseVerdict | null>(null)
  const [fieldValues, setFieldValues] = useState<Record<string, unknown>>({})
  const [fieldErrors, setFieldErrors] = useState<Set<string>>(new Set())
  const [dropdownValues, setDropdownValues] = useState<
    Record<string, string | null>
  >({})
  const [isSubmitting, setIsSubmitting] = useState(false)
  const prevOpen = useRef(false)

  // Initialize values when dialog opens (false → true transition only)
  useEffect(() => {
    if (!open || prevOpen.current === open) {
      prevOpen.current = open
      return
    }
    prevOpen.current = open

    setFieldErrors(new Set())
    setVerdict(isBulk ? null : (currentVerdict ?? null))

    if (isBulk) {
      setFieldValues({})
      setDropdownValues({})
      return
    }

    // Single case mode: pre-fill from current values
    const initFields: Record<string, unknown> = {}
    for (const field of requiredFields) {
      const currentVal = currentFieldValues?.[field.id]
      initFields[field.id] = currentVal ?? null
    }
    setFieldValues(initFields)

    const initDropdowns: Record<string, string | null> = {}
    for (const dd of requiredDropdowns) {
      const current = currentDropdownValues?.find(
        (dv) => dv.definition_id === dd.id
      )
      initDropdowns[dd.id] = current?.option_id ?? null
    }
    setDropdownValues(initDropdowns)
  }, [
    open,
    isBulk,
    requiredFields,
    requiredDropdowns,
    currentFieldValues,
    currentDropdownValues,
    currentVerdict,
  ])

  const isValid = useMemo(() => {
    if (requiresVerdict && verdict === null) return false
    if (fieldErrors.size > 0) return false
    for (const field of requiredFields) {
      if (isFieldValueEmpty(fieldValues[field.id])) return false
    }
    for (const dd of requiredDropdowns) {
      if (!dropdownValues[dd.id]) return false
    }
    return true
  }, [
    requiresVerdict,
    verdict,
    fieldValues,
    fieldErrors,
    dropdownValues,
    requiredFields,
    requiredDropdowns,
  ])

  const handleSubmit = useCallback(async () => {
    if (!isValid) return
    setIsSubmitting(true)
    try {
      const ddVals = Object.entries(dropdownValues)
        .filter(([, optionId]) => optionId != null)
        .map(([definitionId, optionId]) => ({
          definition_id: definitionId,
          option_id: optionId as string,
        }))

      await onSubmit({
        ...(requiresVerdict && verdict !== null ? { verdict } : {}),
        fields: fieldValues,
        dropdown_values: ddVals,
      })
      onOpenChange(false)
    } finally {
      setIsSubmitting(false)
    }
  }, [
    isValid,
    requiresVerdict,
    verdict,
    fieldValues,
    dropdownValues,
    onSubmit,
    onOpenChange,
  ])

  const statusLabel = targetStatus === "closed" ? "Close" : "Resolve"

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        size="md"
        className="max-w-lg"
        {...nonDismissableDialogProps}
      >
        <DialogHeader>
          <DialogTitle>{statusLabel} case</DialogTitle>
          <DialogDescription>
            Fill in the required values before{" "}
            {targetStatus === "closed" ? "closing" : "resolving"}{" "}
            {isBulk ? `${selectedCount} cases` : "this case"}.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          {isBulk && (
            <Alert>
              <AlertTriangle className="size-4" />
              <AlertDescription>
                These values will replace existing values for all{" "}
                {selectedCount} selected{" "}
                {selectedCount === 1 ? "case" : "cases"}.
              </AlertDescription>
            </Alert>
          )}

          <div className="max-h-[60vh] space-y-4 overflow-y-auto pr-1">
            {requiresVerdict && (
              <VerdictSelect
                verdict={verdict}
                onValueChange={setVerdict}
                triggerClassName="w-full"
              />
            )}
            {requiredFields.map((field) => (
              <ClosureFieldInput
                key={field.id}
                field={field}
                value={fieldValues[field.id] ?? null}
                onChange={(val) =>
                  setFieldValues((prev) => ({ ...prev, [field.id]: val }))
                }
                onValidationChange={(hasError) =>
                  setFieldErrors((prev) => {
                    const next = new Set(prev)
                    if (hasError) next.add(field.id)
                    else next.delete(field.id)
                    return next
                  })
                }
              />
            ))}

            {requiredDropdowns.map((dd) => (
              <div key={dd.id} className="space-y-1.5">
                <Label className="text-sm">{dd.name}</Label>
                <Select
                  value={dropdownValues[dd.id] ?? ""}
                  onValueChange={(val) =>
                    setDropdownValues((prev) => ({ ...prev, [dd.id]: val }))
                  }
                >
                  <SelectTrigger className="w-full">
                    <SelectValue placeholder="Select an option..." />
                  </SelectTrigger>
                  <SelectContent>
                    {dd.options?.map((opt) => (
                      <SelectItem key={opt.id} value={opt.id}>
                        <span className="flex items-center gap-2">
                          {opt.color && (
                            <span
                              className="size-2.5 shrink-0 rounded-full"
                              style={{ backgroundColor: opt.color }}
                            />
                          )}
                          {opt.label}
                        </span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            ))}
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            variant="outline"
            disabled={!isValid || isSubmitting}
            onClick={handleSubmit}
          >
            {isSubmitting
              ? `${statusLabel === "Close" ? "Closing" : "Resolving"}...`
              : `${statusLabel} case`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// --- Field input dispatcher ---

interface ClosureFieldInputProps {
  field: CaseFieldReadMinimal
  value: unknown
  onChange: (value: unknown) => void
  onValidationChange?: (hasError: boolean) => void
}

function ClosureFieldInput({
  field,
  value,
  onChange,
  onValidationChange,
}: ClosureFieldInputProps) {
  // Resolve effective type from kind
  if (field.kind === "LONG_TEXT") {
    return (
      <LongTextField
        label={field.display_name}
        value={value}
        onChange={onChange}
      />
    )
  }
  if (field.kind === "URL") {
    return (
      <UrlField label={field.display_name} value={value} onChange={onChange} />
    )
  }

  switch (field.type) {
    case "TEXT":
      return (
        <div className="space-y-1.5">
          <Label className="text-sm">{field.display_name}</Label>
          <Textarea
            rows={1}
            value={typeof value === "string" ? value : ""}
            onChange={(e) => onChange(e.target.value)}
            placeholder={`Enter ${field.display_name}...`}
            className={CLOSURE_TEXT_FIELD_CLASS}
          />
        </div>
      )
    case "INTEGER":
    case "NUMERIC":
      return (
        <div className="space-y-1.5">
          <Label className="text-sm">{field.display_name}</Label>
          <Input
            type="text"
            inputMode={field.type === "INTEGER" ? "numeric" : "decimal"}
            value={value != null ? String(value) : ""}
            onChange={(e) => {
              const raw = e.target.value
              const trimmed = raw.trim()
              if (!trimmed) {
                onValidationChange?.(false)
                onChange(null)
                return
              }

              if (field.type === "INTEGER") {
                const isValid = isValidSqlIntegerInput(trimmed)
                onValidationChange?.(!isValid)
                onChange(trimmed)
                return
              }

              const isValid = isValidSqlNumericInput(trimmed)
              onValidationChange?.(!isValid)
              onChange(trimmed)
            }}
            placeholder={`Enter ${field.display_name}...`}
          />
        </div>
      )
    case "BOOLEAN":
      return (
        <div className="space-y-1.5">
          <Label className="text-sm">{field.display_name}</Label>
          <Select
            value={value != null ? String(value) : ""}
            onValueChange={(val) => onChange(val === "true")}
          >
            <SelectTrigger className="w-full">
              <SelectValue placeholder="Select..." />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="true">True</SelectItem>
              <SelectItem value="false">False</SelectItem>
            </SelectContent>
          </Select>
        </div>
      )
    case "DATE":
      return (
        <div className="space-y-1.5">
          <Label className="text-sm">{field.display_name}</Label>
          <Input
            type="text"
            placeholder="YYYY-MM-DD"
            value={value != null ? String(value) : ""}
            onChange={(e) => {
              const raw = e.target.value.trim()
              if (!raw) {
                onValidationChange?.(false)
                onChange(null)
                return
              }
              const valid = !Number.isNaN(new Date(raw).getTime())
              onValidationChange?.(!valid)
              onChange(raw)
            }}
          />
        </div>
      )
    case "TIMESTAMPTZ":
      return (
        <div className="space-y-1.5">
          <Label className="text-sm">{field.display_name}</Label>
          <Input
            type="text"
            placeholder="YYYY-MM-DDTHH:mm:ss.Z"
            value={value != null ? String(value) : ""}
            onChange={(e) => {
              const raw = e.target.value.trim()
              if (!raw) {
                onValidationChange?.(false)
                onChange(null)
                return
              }
              const valid = !Number.isNaN(new Date(raw).getTime())
              onValidationChange?.(!valid)
              onChange(raw)
            }}
          />
        </div>
      )
    case "SELECT":
      return <SelectField field={field} value={value} onChange={onChange} />
    case "MULTI_SELECT":
      return (
        <MultiSelectField field={field} value={value} onChange={onChange} />
      )
    case "JSONB":
      return (
        <JsonField
          label={field.display_name}
          value={value}
          onChange={onChange}
          onValidationChange={onValidationChange}
        />
      )
    default:
      return (
        <div className="space-y-1.5">
          <Label className="text-sm">{field.display_name}</Label>
          <Textarea
            rows={1}
            value={typeof value === "string" ? value : ""}
            onChange={(e) => onChange(e.target.value)}
            placeholder={`Enter ${field.display_name}...`}
            className={CLOSURE_TEXT_FIELD_CLASS}
          />
        </div>
      )
  }
}

// --- Per-type field components ---

function LongTextField({
  label,
  value,
  onChange,
}: {
  label: string
  value: unknown
  onChange: (v: unknown) => void
}) {
  return (
    <div className="space-y-1.5">
      <Label className="text-sm">{label}</Label>
      <div className="min-h-[100px] rounded-md border">
        <CaseDescriptionEditor
          className="case-description-editor--boxed"
          initialContent={typeof value === "string" ? value : ""}
          onChange={onChange}
        />
      </div>
    </div>
  )
}

function UrlField({
  label,
  value,
  onChange,
}: {
  label: string
  value: unknown
  onChange: (v: unknown) => void
}) {
  const urlVal =
    value && typeof value === "object" && "url" in value
      ? (value as { url: string; label: string })
      : { url: "", label: "" }
  return (
    <div className="space-y-1.5">
      <Label className="text-sm">{label}</Label>
      <div className="space-y-2">
        <Input
          value={urlVal.label}
          onChange={(e) => onChange({ ...urlVal, label: e.target.value })}
          placeholder="Display text"
        />
        <Input
          type="url"
          value={urlVal.url}
          onChange={(e) => onChange({ ...urlVal, url: e.target.value })}
          placeholder="https://example.com"
        />
      </div>
    </div>
  )
}

function SelectField({
  field,
  value,
  onChange,
}: {
  field: CaseFieldReadMinimal
  value: unknown
  onChange: (v: unknown) => void
}) {
  return (
    <div className="space-y-1.5">
      <Label className="text-sm">{field.display_name}</Label>
      <Select
        value={typeof value === "string" ? value : ""}
        onValueChange={onChange}
      >
        <SelectTrigger className="w-full">
          <SelectValue placeholder="Select..." />
        </SelectTrigger>
        <SelectContent>
          {field.options?.map((opt) => (
            <SelectItem key={opt} value={opt}>
              {opt}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  )
}

function MultiSelectField({
  field,
  value,
  onChange,
}: {
  field: CaseFieldReadMinimal
  value: unknown
  onChange: (v: unknown) => void
}) {
  const selected = Array.isArray(value) ? (value as string[]) : []
  const [popoverOpen, setPopoverOpen] = useState(false)

  function toggleOption(opt: string) {
    if (selected.includes(opt)) {
      onChange(selected.filter((s) => s !== opt))
    } else {
      onChange([...selected, opt])
    }
  }

  return (
    <div className="space-y-1.5">
      <Label className="text-sm">{field.display_name}</Label>
      <Popover open={popoverOpen} onOpenChange={setPopoverOpen}>
        <PopoverTrigger asChild>
          <Button
            variant="outline"
            className="w-full justify-start text-sm font-normal"
          >
            {selected.length > 0 ? (
              <span className="flex flex-wrap gap-1">
                {selected.map((s) => (
                  <Badge key={s} variant="secondary" className="text-xs">
                    {s}
                  </Badge>
                ))}
              </span>
            ) : (
              <span className="text-muted-foreground">Select...</span>
            )}
          </Button>
        </PopoverTrigger>
        <PopoverContent className="w-[200px] p-0" align="start" portal={true}>
          <Command>
            <CommandInput placeholder="Search..." />
            <CommandList>
              <CommandEmpty>No options.</CommandEmpty>
              <CommandGroup>
                {field.options?.map((opt) => (
                  <CommandItem
                    key={opt}
                    className="group"
                    onSelect={() => toggleOption(opt)}
                  >
                    <CheckIndicator checked={selected.includes(opt)} />
                    {opt}
                  </CommandItem>
                ))}
              </CommandGroup>
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
    </div>
  )
}

function jsonLinter(view: EditorView) {
  const content = view.state.doc.toString()
  if (!content.trim()) return []
  try {
    JSON.parse(content)
    return []
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Invalid JSON"
    const posMatch = msg.match(/position (\d+)/)
    const pos = posMatch ? Number.parseInt(posMatch[1], 10) : 0
    const from = Math.min(pos, content.length)
    const to = Math.min(from + 1, content.length)
    return [
      { from, to, severity: "error" as const, message: msg, source: "json" },
    ]
  }
}

function JsonField({
  label,
  value,
  onChange,
  onValidationChange,
}: {
  label: string
  value: unknown
  onChange: (v: unknown) => void
  onValidationChange?: (hasError: boolean) => void
}) {
  const { resolvedTheme } = useTheme()
  const codeMirrorTheme = resolvedTheme === "dark" ? "dark" : "light"
  const serialized =
    value === null || value === undefined ? "" : JSON.stringify(value, null, 2)
  const [draft, setDraft] = useState(serialized)
  const [error, setError] = useState<string | null>(null)
  const isLocalEdit = useRef(false)

  // Sync draft from external value changes only (e.g. dialog pre-fill)
  useEffect(() => {
    if (isLocalEdit.current) {
      isLocalEdit.current = false
      return
    }
    setDraft(serialized)
    setError(null)
  }, [serialized])

  const extensions = useMemo(
    () => [
      json(),
      tracecatSyntaxHighlighting,
      lintGutter(),
      linter(jsonLinter),
      history(),
      bracketMatching(),
      closeBrackets(),
      EditorView.theme({
        ".cm-content": { fontFamily: "monospace", fontSize: "13px" },
        ".cm-scroller": { maxHeight: "200px", overflow: "auto" },
      }),
    ],
    []
  )

  function handleChange(val: string) {
    isLocalEdit.current = true
    setDraft(val)
    const trimmed = val.trim()
    if (trimmed === "") {
      onChange(null)
      setError(null)
      onValidationChange?.(false)
      return
    }
    try {
      const parsed = JSON.parse(trimmed)
      onChange(parsed)
      setError(null)
      onValidationChange?.(false)
    } catch {
      setError("Invalid JSON")
      onValidationChange?.(true)
    }
  }

  return (
    <div className="space-y-1.5">
      <Label className="text-sm">{label}</Label>
      <CodeMirror
        value={draft}
        onChange={handleChange}
        height="150px"
        theme={codeMirrorTheme}
        extensions={extensions}
        basicSetup={{
          lineNumbers: true,
          foldGutter: true,
          highlightActiveLine: true,
          bracketMatching: false,
          closeBrackets: false,
          history: false,
          defaultKeymap: true,
          syntaxHighlighting: true,
          autocompletion: false,
        }}
        className="overflow-auto rounded-md border font-mono text-sm"
      />
      {error && <p className="text-xs text-destructive">{error}</p>}
    </div>
  )
}

// --- Helpers ---

function isFieldValueEmpty(value: unknown): boolean {
  if (value === null || value === undefined) return true
  if (typeof value === "string" && value.trim() === "") return true
  if (Array.isArray(value) && value.length === 0) return true
  if (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value) &&
    Object.keys(value).length === 0
  )
    return true
  // For URL fields: check both url and label
  if (
    typeof value === "object" &&
    value !== null &&
    "url" in value &&
    "label" in value
  ) {
    const urlObj = value as { url: string; label: string }
    if (!urlObj.url.trim() && !urlObj.label.trim()) return true
  }
  return false
}
