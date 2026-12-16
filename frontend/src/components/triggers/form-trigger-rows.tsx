"use client"

import { ClipboardListIcon, LockKeyholeIcon, WorkflowIcon } from "lucide-react"
import Link from "next/link"
import { useId, useMemo, useState } from "react"
import type { FormReadMinimal } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { TriggerStatusLabel } from "@/components/triggers/trigger-status"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useForms } from "@/hooks/use-forms"
import { useFormsAccess } from "@/hooks/use-forms-access"
import { cn } from "@/lib/utils"

const NO_FORMS: FormReadMinimal[] = []
const PLAN_UNKNOWN = new Error("Couldn't check the plan")
/** The event each open Radix tooltip closes on, from @radix-ui/react-tooltip. */
const RADIX_TOOLTIP_OPEN = "tooltip.open"
const READ_ONLY_NOTE =
  "Managed on the Forms page. An online form starts its workflow on each submission."

/**
 * The workspace's forms, for the Triggers tab. Forms are not triggers: they
 * come from the Forms list as it is, with its entitlement and scopes, and are
 * managed on the Forms page only.
 *
 * Only forms the caller can open on the Forms page are kept. Without
 * `form:update` or `form:submission:read` the list hides each form's
 * workflow and the Forms page won't open the form, so none are listed.
 */
export function useFormTriggers(workspaceId: string) {
  const canReadForms = useScopeCheck("form:read") === true
  const access = useFormsAccess()
  const { isLoading: planIsLoading } = useEntitlements()
  const enabled = canReadForms && access === "enabled"
  const { forms, formsIsLoading, formsError } = useForms(workspaceId, {
    enabled,
  })
  const listed = useMemo(
    // The list nulls both workflow fields together; a title may be "".
    () => forms.filter((form) => form.workflow_id != null),
    [forms]
  )
  // The plan check failed: whether forms exist is unknown, not "none".
  let error: unknown = null
  if (enabled) {
    error = formsError
  } else if (canReadForms && access === "loading" && !planIsLoading) {
    error = PLAN_UNKNOWN
  }
  return {
    forms: enabled ? listed : NO_FORMS,
    isLoading:
      (enabled && formsIsLoading) ||
      (canReadForms && access === "loading" && planIsLoading),
    error,
    /** The caller reads forms, but the plan doesn't include them. */
    locked: canReadForms && access === "locked",
  }
}

/** Says forms aren't listed because the plan doesn't include them. */
export function FormsLockedNote({ locked }: { locked: boolean }) {
  if (!locked) {
    return null
  }
  return (
    <p className="text-xs text-muted-foreground">
      Forms aren&apos;t listed because your plan doesn&apos;t include them.
    </p>
  )
}

/**
 * Read-only rows for forms, in the trigger list's columns. Each links to the
 * form's page, where it is edited and switched on or off, and carries a lock
 * whose tooltip says so.
 */
export function FormTriggerRows({
  workspaceId,
  forms,
  error,
  kindColumn = true,
}: {
  workspaceId: string
  forms: FormReadMinimal[]
  error: unknown
  /** Off on the Form tab, where the source column takes its width. */
  kindColumn?: boolean
}) {
  // One copy of the note describes every row, so screen readers don't hear
  // it in each row's name.
  const noteId = useId()
  if (forms.length === 0 && !error) {
    return null
  }
  return (
    <>
      <p id={noteId} hidden>
        {READ_ONLY_NOTE}
      </p>
      {forms.map((form) => (
        <FormTriggerRow
          key={form.id}
          workspaceId={workspaceId}
          form={form}
          kindColumn={kindColumn}
          noteId={noteId}
        />
      ))}
      {error ? (
        <p className="px-4 py-2 text-xs text-destructive">
          Couldn't load forms.
        </p>
      ) : null}
    </>
  )
}

function FormTriggerRow({
  workspaceId,
  form,
  kindColumn,
  noteId,
}: {
  workspaceId: string
  form: FormReadMinimal
  kindColumn: boolean
  /** The id of the hidden note that describes the row. */
  noteId: string
}) {
  // A focusable lock would nest a control in the link, so the tooltip also
  // opens while the row itself has keyboard focus.
  const [noteOpen, setNoteOpen] = useState(false)
  function openOnFocus() {
    // Radix closes other open tooltips on this event, but sends it only when
    // a tooltip opens itself, not when its `open` prop changes.
    document.dispatchEvent(new CustomEvent(RADIX_TOOLTIP_OPEN))
    setNoteOpen(true)
  }
  return (
    <Link
      href={`/workspaces/${workspaceId}/forms/${form.id}`}
      className="flex items-center gap-3 py-1 pl-3 pr-4 text-xs transition-colors hover:bg-muted/50"
      aria-describedby={noteId}
      onFocus={openOnFocus}
      onBlur={() => setNoteOpen(false)}
    >
      <span className="flex size-7 shrink-0 items-center justify-center">
        <ClipboardListIcon className="size-4 text-muted-foreground" />
      </span>
      <span className="flex w-[220px] shrink-0 items-center gap-1">
        <span className="truncate">{form.title}</span>
        <Tooltip open={noteOpen} onOpenChange={setNoteOpen}>
          <TooltipTrigger asChild>
            <span
              role="img"
              aria-label="Read-only"
              className="inline-flex shrink-0 text-muted-foreground"
            >
              <LockKeyholeIcon className="size-3" />
            </span>
          </TooltipTrigger>
          <TooltipContent
            className="max-w-xs"
            // The note is portaled out of the link, but React still bubbles
            // its clicks to it.
            onClick={(event) => event.stopPropagation()}
          >
            {READ_ONLY_NOTE}
          </TooltipContent>
        </Tooltip>
      </span>
      {kindColumn ? (
        <span className="w-[120px] shrink-0 truncate text-muted-foreground">
          Form
        </span>
      ) : null}
      <span
        className={cn(
          "shrink-0 truncate text-muted-foreground",
          kindColumn ? "w-[220px]" : "w-[300px]"
        )}
      >
        Form submissions
      </span>
      <span className="flex min-w-0 flex-1 items-center gap-1.5 overflow-hidden">
        <span
          className="inline-flex min-w-0 items-center gap-1 rounded border px-1.5 py-0.5"
          title={form.workflow_title ?? undefined}
        >
          <WorkflowIcon className="size-3 shrink-0" />
          <span className="truncate">{form.workflow_title}</span>
        </span>
      </span>
      <span className="w-16 shrink-0">
        <TriggerStatusLabel status={form.status} />
      </span>
    </Link>
  )
}
