"use client"

import { type FormEvent, type ReactNode, useId, useMemo, useState } from "react"
import type {
  KnowledgeEntryRead,
  KnowledgeKind,
  KnowledgeLevel,
  KnowledgeSignal,
} from "@/client"
import {
  closeCompletionOnEscape,
  KnowledgeEntitiesEditor,
} from "@/components/cases/knowledge-entities-editor"
import { KnowledgeWarnings } from "@/components/cases/knowledge-entry-drawer"
import { KnowledgeEntryIcon } from "@/components/cases/knowledge-entry-icon"
import { KnowledgeSignalLabel } from "@/components/cases/knowledge-signal"
import { EDITOR_SURFACE_STYLE } from "@/components/editor/codemirror/common"
import {
  type CustomIconDraft,
  CustomIconPicker,
  customIconDraft,
  resolveCustomIconDraft,
} from "@/components/form/custom-icon-picker"
import { DefendTechniquePicker } from "@/components/response-actions/defend-techniques"
import { MultiTagCommandInput } from "@/components/tags-input"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  isCodeEditorPanelEscape,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import { useMitreCatalog } from "@/hooks/use-case-triage"
import { useKnowledgeMutations } from "@/hooks/use-knowledge"
import { useDefendCatalog } from "@/hooks/use-response-actions"
import {
  endOfDateInput,
  KNOWLEDGE_KIND_LABELS,
  KNOWLEDGE_LEVEL_LABELS,
  type KnowledgeSaveErrors,
  knowledgeSaveErrors,
  toDateInput,
} from "@/lib/knowledge"
import {
  formatEntities,
  parseEntities,
  type RefusedEntity,
} from "@/lib/knowledge-entities"
import { isKeyOf } from "@/lib/triage"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const SLUG_PATTERN = /^[a-z0-9][a-z0-9_-]{0,127}$/
const MAX_BODY_CHARS = 10_000
const NO_LEVEL = "none"
const NO_ERRORS: KnowledgeSaveErrors = { fields: {}, entities: {}, form: null }

const SIGNAL_OPTIONS: Record<KnowledgeSignal, ReactNode> = {
  expected: <KnowledgeSignalLabel signal="expected" />,
  concerning: <KnowledgeSignalLabel signal="concerning" />,
}

const KIND_HINTS: Record<KnowledgeKind, string> = {
  fact: "Something true of this environment, such as a range or an account.",
  pattern: "A recurring behavior and how to tell it apart.",
}

interface EntryDraft {
  slug: string
  title: string
  body: string
  kind: KnowledgeKind
  signal: KnowledgeSignal
  /** JSON Lines as typed, so a half-finished edit survives. */
  entities: string
  alternatives: string
  attack: string[]
  d3fend: string[]
  cve: string[]
  logSource: string
  level: KnowledgeLevel | null
  validUntil: string
  reference: string
  icon: CustomIconDraft
}

function draftFrom(entry: KnowledgeEntryRead | null): EntryDraft {
  return {
    slug: entry?.slug ?? "",
    title: entry?.title ?? "",
    body: entry?.body ?? "",
    kind: entry?.kind ?? "fact",
    signal: entry?.signal ?? "expected",
    entities: formatEntities(entry?.entities ?? []),
    alternatives: (entry?.alternatives ?? []).join("\n"),
    attack: entry?.classification?.attack ?? [],
    d3fend: entry?.classification?.d3fend ?? [],
    cve: entry?.classification?.cve ?? [],
    logSource: entry?.log_source ?? "",
    level: entry?.level ?? null,
    validUntil: toDateInput(entry?.valid_until ?? null),
    reference: entry?.reference ?? "",
    icon: customIconDraft(entry?.icon, entry?.icon_color),
  }
}

function slugify(title: string): string {
  return title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 128)
}

function upperCased(values: string[]): string[] {
  return [...new Set(values.map((value) => value.trim().toUpperCase()))]
}

/** Props for {@link KnowledgeEntryDialog}. */
export interface KnowledgeEntryDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** The custom entry to edit. Omit to create a new one. */
  entry?: KnowledgeEntryRead | null
}

/** Creates or edits a custom knowledge entry. */
export function KnowledgeEntryDialog({
  open,
  onOpenChange,
  entry = null,
}: KnowledgeEntryDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        size="xl"
        className="max-w-4xl"
        onEscapeKeyDown={(event) => {
          if (
            isCodeEditorPanelEscape(event) ||
            closeCompletionOnEscape(event)
          ) {
            event.preventDefault()
          }
        }}
      >
        {open ? (
          <KnowledgeEntryForm
            key={entry?.id ?? "new"}
            initialEntry={entry}
            onDone={() => onOpenChange(false)}
          />
        ) : null}
      </DialogContent>
    </Dialog>
  )
}

function FormField({
  label,
  htmlFor,
  hint,
  error,
  className,
  children,
}: {
  label: string
  htmlFor?: string
  hint?: string
  error?: string
  className?: string
  children: ReactNode
}) {
  return (
    <div className={cn("flex min-w-0 flex-col gap-1.5", className)}>
      <Label htmlFor={htmlFor} className="text-xs">
        {label}
      </Label>
      {children}
      {error ? (
        <p role="alert" className="text-xs text-red-600 dark:text-red-400">
          {error}
        </p>
      ) : null}
      {!error && hint ? (
        <p className="text-xs text-muted-foreground">{hint}</p>
      ) : null}
    </div>
  )
}

function KnowledgeEntryForm({
  initialEntry,
  onDone,
}: {
  initialEntry: KnowledgeEntryRead | null
  onDone: () => void
}) {
  const workspaceId = useWorkspaceId()
  const formId = useId()
  const { createEntry, updateEntry, isCreating, isUpdating } =
    useKnowledgeMutations(workspaceId)
  const { mitreCatalog } = useMitreCatalog(workspaceId)
  const { catalog: defendCatalog } = useDefendCatalog(workspaceId)
  // Set once created, so saving again after a warning edits the same entry.
  const [entry, setEntry] = useState(initialEntry)
  const [draft, setDraft] = useState<EntryDraft>(() => draftFrom(initialEntry))
  const [slugEdited, setSlugEdited] = useState(false)
  const [iconOpen, setIconOpen] = useState(false)
  const [errors, setErrors] = useState<KnowledgeSaveErrors>(NO_ERRORS)
  const [warnings, setWarnings] = useState<readonly string[]>([])
  const [refused, setRefused] = useState<readonly RefusedEntity[]>([])
  // Set by a save the entities stopped, until they are fixed.
  const [entitiesBlocked, setEntitiesBlocked] = useState(false)
  const { entities, problems } = useMemo(
    () => parseEntities(draft.entities, refused),
    [draft.entities, refused]
  )
  const isPending = isCreating || isUpdating
  const {
    icon,
    iconColor,
    invalid: iconInvalid,
  } = resolveCustomIconDraft(draft.icon)

  function set<K extends keyof EntryDraft>(key: K, value: EntryDraft[K]) {
    setDraft((current) => ({ ...current, [key]: value }))
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setWarnings([])
    const title = draft.title.trim()
    const slug = draft.slug.trim()
    if (!title) {
      setErrors({ ...NO_ERRORS, fields: { title: "Enter a title." } })
      return
    }
    if (!entry && !SLUG_PATTERN.test(slug)) {
      setErrors({
        ...NO_ERRORS,
        fields: {
          slug: "Use lowercase letters, numbers, underscores and dashes.",
        },
      })
      return
    }
    setErrors(NO_ERRORS)
    setEntitiesBlocked(entities === null)
    if (entities === null) {
      return
    }
    const savedValidUntil = entry?.valid_until ?? null
    const fields = {
      title,
      body: draft.body.trim(),
      kind: draft.kind,
      signal: draft.signal,
      entities,
      alternatives: draft.alternatives
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean),
      classification: {
        attack: upperCased(draft.attack),
        d3fend: draft.d3fend,
        cve: upperCased(draft.cve),
      },
      log_source: draft.logSource.trim() || null,
      level: draft.level,
      // An untouched date keeps the time it was saved with.
      valid_until:
        draft.validUntil === toDateInput(savedValidUntil)
          ? savedValidUntil
          : endOfDateInput(draft.validUntil),
      reference: draft.reference.trim() || null,
      icon,
      icon_color: iconColor,
    }
    try {
      const saved = entry
        ? await updateEntry({ entryId: entry.id, requestBody: fields })
        : await createEntry({ ...fields, slug })
      if (saved.warnings && saved.warnings.length > 0) {
        setEntry(saved)
        setWarnings(saved.warnings)
        return
      }
      toast({
        title: entry ? "Knowledge entry updated" : "Knowledge entry created",
        description: title,
      })
      onDone()
    } catch (error) {
      const next = knowledgeSaveErrors(error)
      setErrors(next)
      setRefused(
        entities.flatMap((entity, index) => {
          const message = next.entities[index]
          return message ? [{ ...entity, message }] : []
        })
      )
      setEntitiesBlocked(Object.keys(next.entities).length > 0)
    }
  }

  const { fields: fieldErrors } = errors
  return (
    <>
      <DialogHeader>
        <DialogTitle>
          {entry ? "Edit knowledge entry" : "Create knowledge entry"}
        </DialogTitle>
        <DialogDescription>
          Guidance for triage. The agent checks it against each case and never
          cites it as evidence.
        </DialogDescription>
      </DialogHeader>
      <DialogBody>
        <form
          id={formId}
          className="flex flex-col gap-4"
          onSubmit={handleSubmit}
        >
          <div className="flex items-start gap-3">
            <button
              type="button"
              aria-label="Change icon"
              aria-expanded={iconOpen}
              onClick={() => setIconOpen((open) => !open)}
              className="mt-[22px] shrink-0 rounded hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <KnowledgeEntryIcon
                entry={{
                  kind: draft.kind,
                  signal: draft.signal,
                  icon,
                  icon_color: iconColor,
                }}
                className="size-8"
              />
            </button>
            <FormField
              label="Title"
              htmlFor={`${formId}-title`}
              error={fieldErrors.title}
              className="flex-1"
            >
              <Input
                id={`${formId}-title`}
                value={draft.title}
                maxLength={255}
                className="h-8 text-xs"
                onChange={(event) => {
                  const title = event.target.value
                  setDraft((current) => ({
                    ...current,
                    title,
                    slug: entry || slugEdited ? current.slug : slugify(title),
                  }))
                }}
              />
            </FormField>
            <FormField
              label="Slug"
              htmlFor={`${formId}-slug`}
              error={fieldErrors.slug}
              className="flex-1"
            >
              <Input
                id={`${formId}-slug`}
                value={draft.slug}
                maxLength={128}
                disabled={entry !== null}
                className="h-8 font-mono text-xs"
                onChange={(event) => {
                  setSlugEdited(true)
                  set("slug", event.target.value)
                }}
              />
            </FormField>
          </div>
          {iconOpen ? (
            <div className="flex flex-col gap-2 border-b pb-4">
              <CustomIconPicker
                draft={draft.icon}
                onDraftChange={(next) => set("icon", next)}
              />
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="h-7 w-fit"
                disabled={!icon}
                onClick={() => set("icon", customIconDraft(null, null))}
              >
                Use default icon
              </Button>
            </div>
          ) : null}
          {fieldErrors.icon || fieldErrors.icon_color ? (
            <p role="alert" className="text-xs text-red-600 dark:text-red-400">
              {fieldErrors.icon ?? fieldErrors.icon_color}
            </p>
          ) : null}
          <div className="grid grid-cols-3 gap-3">
            <FormField label="Kind" error={fieldErrors.kind}>
              <LabelSelect
                label="Kind"
                value={draft.kind}
                labels={KNOWLEDGE_KIND_LABELS}
                onChange={(kind) => set("kind", kind)}
              />
            </FormField>
            <FormField label="A match is" error={fieldErrors.signal}>
              <LabelSelect
                label="Signal"
                value={draft.signal}
                labels={SIGNAL_OPTIONS}
                onChange={(signal) => set("signal", signal)}
              />
            </FormField>
            <FormField label="Level" error={fieldErrors.level}>
              <LabelSelect
                label="Level"
                value={draft.level ?? NO_LEVEL}
                labels={{ [NO_LEVEL]: "Not set", ...KNOWLEDGE_LEVEL_LABELS }}
                onChange={(level) =>
                  set(
                    "level",
                    isKeyOf(KNOWLEDGE_LEVEL_LABELS, level) ? level : null
                  )
                }
              />
            </FormField>
            <p className="col-span-3 -mt-1.5 text-xs text-muted-foreground">
              {KIND_HINTS[draft.kind]}
            </p>
          </div>
          <FormField
            label="Entities"
            hint="One per line. Type { to add one. Values match exactly, except subnets and * wildcards in names and cloud resources."
            error={fieldErrors.entities}
          >
            <KnowledgeEntitiesEditor
              value={draft.entities}
              onChange={(value) => set("entities", value)}
              problems={problems}
            />
          </FormField>
          <FormField
            label="Body"
            htmlFor={`${formId}-body`}
            hint="Markdown. What is true, and how to check it in a case."
            error={fieldErrors.body}
          >
            <Textarea
              id={`${formId}-body`}
              value={draft.body}
              rows={12}
              maxLength={MAX_BODY_CHARS}
              placeholder={"## Description\n\n## Guidance"}
              className={cn("text-xs leading-5", EDITOR_SURFACE_STYLE)}
              onChange={(event) => set("body", event.target.value)}
            />
          </FormField>
          <FormField
            label="Alternatives to rule out"
            htmlFor={`${formId}-alternatives`}
            hint="One per line."
            error={fieldErrors.alternatives}
          >
            <Textarea
              id={`${formId}-alternatives`}
              value={draft.alternatives}
              rows={3}
              className="text-xs"
              onChange={(event) => set("alternatives", event.target.value)}
            />
          </FormField>
          <FormField
            label="ATT&CK techniques"
            htmlFor={`${formId}-attack`}
            hint="Pick a technique, or type a sub-technique such as T1059.001."
            error={fieldErrors.attack}
          >
            <MultiTagCommandInput
              inputId={`${formId}-attack`}
              value={draft.attack}
              onChange={(value) => set("attack", value)}
              suggestions={(mitreCatalog?.techniques ?? []).map((item) => ({
                id: item.id,
                value: item.id,
                label: `${item.id} ${item.name}`,
                tagLabel: item.id,
              }))}
              searchKeys={["label"]}
              placeholder="Add technique..."
              allowCustomTags
            />
          </FormField>
          <FormField label="D3FEND techniques" error={fieldErrors.d3fend}>
            <DefendTechniquePicker
              value={draft.d3fend}
              onChange={(value) => set("d3fend", value)}
              techniques={defendCatalog?.techniques ?? []}
            />
          </FormField>
          <FormField
            label="CVEs"
            htmlFor={`${formId}-cve`}
            error={fieldErrors.cve}
          >
            <MultiTagCommandInput
              inputId={`${formId}-cve`}
              value={draft.cve}
              onChange={(value) => set("cve", value)}
              searchKeys={["label"]}
              placeholder="CVE-2024-12345, then Enter"
              allowCustomTags
              disableSuggestions
            />
          </FormField>
          <div className="grid grid-cols-2 gap-3">
            <FormField
              label="Log source"
              htmlFor={`${formId}-log-source`}
              error={fieldErrors.log_source}
            >
              <Input
                id={`${formId}-log-source`}
                value={draft.logSource}
                maxLength={255}
                placeholder="windows / process_creation"
                className="h-8 text-xs"
                onChange={(event) => set("logSource", event.target.value)}
              />
            </FormField>
            <FormField
              label="Valid until"
              htmlFor={`${formId}-valid-until`}
              hint="Cases after this day no longer see it."
              error={fieldErrors.valid_until}
            >
              <Input
                id={`${formId}-valid-until`}
                type="date"
                value={draft.validUntil}
                className="h-8 text-xs"
                onChange={(event) => set("validUntil", event.target.value)}
              />
            </FormField>
          </div>
          <FormField
            label="Reference"
            htmlFor={`${formId}-reference`}
            error={fieldErrors.reference}
          >
            <Input
              id={`${formId}-reference`}
              value={draft.reference}
              maxLength={2048}
              placeholder="https://"
              className="h-8 text-xs"
              onChange={(event) => set("reference", event.target.value)}
            />
          </FormField>
        </form>
      </DialogBody>
      <SaveNotice
        errors={errors}
        hasEntityErrors={entitiesBlocked && problems.length > 0}
        warnings={warnings}
      />
      <DialogFooter>
        {warnings.length > 0 ? (
          <Button type="button" size="sm" variant="outline" onClick={onDone}>
            Keep as is
          </Button>
        ) : null}
        <Button
          type="submit"
          form={formId}
          size="sm"
          disabled={isPending || iconInvalid}
        >
          {entry ? "Save" : "Create"}
        </Button>
      </DialogFooter>
    </>
  )
}

/**
 * What came of the last save, above the footer so it stays visible while the
 * field at fault is scrolled away.
 */
function SaveNotice({
  errors,
  hasEntityErrors,
  warnings,
}: {
  errors: KnowledgeSaveErrors
  hasEntityErrors: boolean
  warnings: readonly string[]
}) {
  const hasFieldErrors =
    Object.keys(errors.fields).length > 0 || hasEntityErrors
  const message =
    errors.form ?? (hasFieldErrors ? "Fix the marked fields to save." : null)
  if (warnings.length > 0) {
    return (
      <div className="flex shrink-0 flex-col gap-1.5 border-t px-4 py-3">
        <p className="text-xs font-medium">Saved, with a warning</p>
        <KnowledgeWarnings warnings={warnings} />
      </div>
    )
  }
  return message ? (
    <p
      role="alert"
      className="shrink-0 border-t px-4 py-2 text-xs text-red-600 dark:text-red-400"
    >
      {message}
    </p>
  ) : null
}

function LabelSelect<T extends string>({
  label,
  value,
  labels,
  onChange,
}: {
  label: string
  value: T
  labels: Record<T, ReactNode>
  onChange: (value: T) => void
}) {
  return (
    <Select
      value={value}
      onValueChange={(next) => {
        if (isKeyOf(labels, next)) {
          onChange(next)
        }
      }}
    >
      <SelectTrigger aria-label={label} className="h-8 text-xs">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {Object.keys(labels).map((key) =>
          isKeyOf(labels, key) ? (
            <SelectItem key={key} value={key}>
              {labels[key]}
            </SelectItem>
          ) : null
        )}
      </SelectContent>
    </Select>
  )
}
