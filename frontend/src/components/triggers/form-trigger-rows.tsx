"use client"

import {
  ClipboardListIcon,
  ExternalLinkIcon,
  LockKeyholeIcon,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import { useId, useMemo, useState } from "react"
import type { FormReadMinimal } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { TriggerStatusLabel } from "@/components/triggers/trigger-status"
import { Badge } from "@/components/ui/badge"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useForms } from "@/hooks/use-forms"
import { useFormsAccess } from "@/hooks/use-forms-access"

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
 * Read-only forms in the trigger list. Each links to the
 * form's page, where it is edited and switched on or off, and carries a lock
 * whose tooltip says so.
 */
export function FormTriggerRows({
  workspaceId,
  forms,
}: {
  workspaceId: string
  forms: FormReadMinimal[]
}) {
  // One copy of the note describes every row, so screen readers don't hear
  // it in each row's name.
  const noteId = useId()
  if (forms.length === 0) {
    return null
  }
  return (
    <>
      <li id={noteId} hidden>
        {READ_ONLY_NOTE}
      </li>
      {forms.map((form) => (
        <FormTriggerRow
          key={form.id}
          workspaceId={workspaceId}
          form={form}
          noteId={noteId}
        />
      ))}
    </>
  )
}

function FormTriggerRow({
  workspaceId,
  form,
  noteId,
}: {
  workspaceId: string
  form: FormReadMinimal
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
  const href = `/workspaces/${workspaceId}/forms/${form.id}`
  return (
    <RowMenuTarget>
      <li className="flex items-center gap-3 border-b border-border/50 px-3 py-1.5 text-xs transition-colors hover:bg-muted/50">
        <Link
          href={href}
          className="flex min-w-0 flex-1 items-center gap-3 focus-visible:underline"
          aria-describedby={noteId}
          onFocus={openOnFocus}
          onBlur={() => setNoteOpen(false)}
        >
          <span className="flex size-7 shrink-0 items-center justify-center">
            <ClipboardListIcon className="size-4 text-muted-foreground" />
          </span>
          <span className="min-w-0 flex-1">
            <span className="flex items-center gap-1 font-medium">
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
            <span className="block truncate text-[11px] text-muted-foreground">
              Form submissions
            </span>
          </span>
          <Badge
            variant="outline"
            className="h-5 min-w-0 max-w-[40%] gap-1 px-2 text-[10px] font-normal"
            title={form.workflow_title ?? undefined}
          >
            <WorkflowIcon className="size-3 shrink-0" />
            <span className="truncate">{form.workflow_title}</span>
          </Badge>
          <Badge
            variant="secondary"
            className="h-5 shrink-0 px-2 text-[10px] font-normal"
          >
            Form
          </Badge>
          <Badge variant="secondary" className="h-5 shrink-0 px-2 font-normal">
            <TriggerStatusLabel status={form.status} />
          </Badge>
        </Link>
        <RowMenu>
          <RowMenuButton
            className="shrink-0"
            label={`Open menu for ${form.title}`}
          />
          <RowMenuContent align="end">
            <RowMenuItem asChild className="text-xs">
              <Link href={href}>
                <ExternalLinkIcon className="mr-2 size-3" />
                Open form
              </Link>
            </RowMenuItem>
          </RowMenuContent>
        </RowMenu>
      </li>
    </RowMenuTarget>
  )
}
