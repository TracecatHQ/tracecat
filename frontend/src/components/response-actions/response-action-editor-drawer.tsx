"use client"

import {
  ChevronRightIcon,
  MousePointerClickIcon,
  PlusIcon,
  WorkflowIcon,
} from "lucide-react"
import { type ReactNode, useEffect, useState } from "react"
import type { ResponseActionCallRead, ResponseActionRead } from "@/client"
import { getIcon } from "@/components/icons"
import { ManagedResourceStatus } from "@/components/managed/managed-resource-status"
import { ResponseActionAgentDialog } from "@/components/response-actions/response-action-agent-dialog"
import {
  ResponseActionCallDialog,
  type ResponseActionCallKind,
} from "@/components/response-actions/response-action-call-dialog"
import { ResponseActionDetailsDialog } from "@/components/response-actions/response-action-details-dialog"
import { ResponseActionIcon } from "@/components/response-actions/response-action-icon"
import { ResponseActionIconDialog } from "@/components/response-actions/response-action-icon-dialog"
import { ResponseActionInputsDialog } from "@/components/response-actions/response-action-inputs-dialog"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { cn } from "@/lib/utils"

type Editing = "details" | "icon" | "run" | ResponseActionCallKind

/** The parts of a run, check or revert target the drawer shows. */
type Target = Pick<
  ResponseActionCallRead,
  "workflow_id" | "action_name" | "agent" | "agent_name" | "prompt" | "args"
> & {
  /** Name shown for a workflow target. */
  workflowName?: string | null
}

const ROW_CLASS =
  "group flex w-full items-center gap-3 rounded-md border px-3 py-2 text-left outline-none transition-colors hover:bg-muted/50 focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"

function inputsSummary(args: Target["args"]): string {
  const count = args ? Object.keys(args).length : 0
  if (count === 0) return "No inputs"
  return count === 1 ? "1 input" : `${count} inputs`
}

function TargetRow({
  target,
  label,
  onClick,
}: {
  target: Target
  /** Accessible name of the row, such as "Edit check". */
  label: string
  onClick?: () => void
}) {
  let name = target.workflowName ?? "Workflow"
  let detail = inputsSummary(target.args)
  let icon = <WorkflowIcon className="size-4 text-muted-foreground" />
  const isAction = target.action_name != null
  if (isAction) {
    name = target.action_name ?? ""
    icon = getIcon(name, { className: "size-4 shrink-0 rounded-sm" })
  } else if (target.agent != null) {
    name = target.agent_name ?? target.agent
    detail = target.prompt ?? "No prompt"
    icon = <MousePointerClickIcon className="size-4 text-muted-foreground" />
  }
  const content = (
    <>
      <span className="flex size-7 shrink-0 items-center justify-center rounded-md border">
        {icon}
      </span>
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className={cn("truncate text-xs", isAction && "font-mono")}>
          {name}
        </span>
        <span className="line-clamp-2 break-words text-[11px] text-muted-foreground">
          {detail}
        </span>
      </span>
    </>
  )
  if (!onClick) {
    return (
      <div className={cn(ROW_CLASS, "hover:bg-transparent")}>{content}</div>
    )
  }
  return (
    <button
      type="button"
      aria-label={label}
      onClick={onClick}
      className={ROW_CLASS}
    >
      {content}
      <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground transition-colors group-hover:text-foreground" />
    </button>
  )
}

function Section({
  title,
  description,
  children,
}: {
  title: string
  description: string
  children: ReactNode
}) {
  return (
    <section className="flex flex-col gap-2">
      <div className="flex flex-col gap-0.5">
        <h3 className="text-xs font-medium">{title}</h3>
        <p className="text-xs text-muted-foreground">{description}</p>
      </div>
      {children}
    </section>
  )
}

function CallSection({
  kind,
  call,
  canManage,
  onEdit,
}: {
  kind: ResponseActionCallKind
  call: ResponseActionCallRead | null | undefined
  canManage: boolean
  onEdit: () => void
}) {
  const isCheck = kind === "check"
  let body: ReactNode
  if (call) {
    body = (
      <TargetRow
        target={{
          ...call,
          workflowName: call.workflow_title ?? call.workflow_alias,
        }}
        label={`Edit ${kind}`}
        onClick={canManage ? onEdit : undefined}
      />
    )
  } else if (canManage) {
    body = (
      <button
        type="button"
        onClick={onEdit}
        className="flex w-fit items-center gap-1.5 rounded-sm text-xs text-muted-foreground outline-none transition-colors hover:text-foreground focus-visible:ring-1 focus-visible:ring-ring"
      >
        <PlusIcon className="size-3.5" />
        {isCheck ? "Add check" : "Add revert"}
      </button>
    )
  } else {
    body = <p className="text-xs text-muted-foreground">None</p>
  }
  return (
    <Section
      title={isCheck ? "Check" : "Revert"}
      description={
        isCheck
          ? "Runs on request before the run, such as looking the target up."
          : "Undoes a finished run."
      }
    >
      {body}
    </Section>
  )
}

/** Props for {@link ResponseActionEditorDrawer}. */
export interface ResponseActionEditorDrawerProps {
  /** The response action shown, or `null` while the drawer is closed. */
  responseAction: ResponseActionRead | null
  /** Whether the viewer may edit it; otherwise the drawer is read-only. */
  canManage: boolean
  onClose: () => void
}

/**
 * Drawer holding everything a response action is made of: its details, what it
 * runs, its check and its revert. Each row opens the editor for that part.
 */
export function ResponseActionEditorDrawer({
  responseAction,
  canManage,
  onClose,
}: ResponseActionEditorDrawerProps) {
  // The part being edited, tied to its response action so it does not carry
  // over when the drawer closes or shows another one.
  const [editor, setEditor] = useState<{ id: string; part: Editing } | null>(
    null
  )
  const editing =
    responseAction && editor?.id === responseAction.id ? editor.part : null
  function setEditing(part: Editing) {
    if (responseAction) setEditor({ id: responseAction.id, part })
  }
  function closeEditor() {
    setEditor(null)
  }
  const isOpen = responseAction !== null
  useEffect(() => {
    if (!isOpen) setEditor(null)
  }, [isOpen])

  return (
    <>
      <Sheet
        open={responseAction !== null}
        onOpenChange={(open) => {
          if (!open) onClose()
        }}
      >
        <SheetContent className="flex w-full flex-col gap-0 p-0 shadow-none sm:max-w-md">
          {responseAction ? (
            <>
              <SheetHeader className="flex-row items-center gap-3 space-y-0 border-b px-4 py-3 pr-12 text-left">
                <ResponseActionIcon
                  responseAction={responseAction}
                  className="size-7 shrink-0 rounded-md border"
                  iconClassName="size-4"
                  fallback={
                    <span className="flex size-7 shrink-0 items-center justify-center rounded-md border">
                      <WorkflowIcon className="size-4 text-muted-foreground" />
                    </span>
                  }
                />
                <div className="min-w-0">
                  <SheetTitle className="truncate text-sm font-medium">
                    {responseAction.title}
                  </SheetTitle>
                  <SheetDescription className="truncate font-mono text-[11px]">
                    {responseAction.ref}
                  </SheetDescription>
                </div>
                <ManagedResourceStatus
                  resourceType="response_action"
                  id={responseAction.id}
                  name={responseAction.title}
                  className="ml-auto shrink-0"
                />
              </SheetHeader>
              <ScrollArea className="min-h-0 flex-1 [&>[data-radix-scroll-area-viewport]>div]:!block">
                <div className="flex flex-col gap-6 p-4">
                  <Section
                    title="Details"
                    description={
                      responseAction.description ?? "No description."
                    }
                  >
                    {canManage ? (
                      <div className="flex items-center gap-4 text-xs text-muted-foreground">
                        <button
                          type="button"
                          onClick={() => setEditing("details")}
                          className="rounded-sm outline-none transition-colors hover:text-foreground focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          Edit details
                        </button>
                        {responseAction.kind === "workflow" ? (
                          <button
                            type="button"
                            onClick={() => setEditing("icon")}
                            className="rounded-sm outline-none transition-colors hover:text-foreground focus-visible:ring-1 focus-visible:ring-ring"
                          >
                            Edit icon
                          </button>
                        ) : null}
                      </div>
                    ) : null}
                  </Section>
                  <Section
                    title="Run"
                    description="What case tasks and comment commands start."
                  >
                    <TargetRow
                      target={{
                        ...responseAction,
                        workflowName:
                          responseAction.workflow_alias ?? responseAction.title,
                      }}
                      label={
                        responseAction.kind === "agent"
                          ? "Edit agent"
                          : "Edit inputs"
                      }
                      onClick={canManage ? () => setEditing("run") : undefined}
                    />
                  </Section>
                  <CallSection
                    kind="check"
                    call={responseAction.check}
                    canManage={canManage}
                    onEdit={() => setEditing("check")}
                  />
                  <CallSection
                    kind="revert"
                    call={responseAction.revert}
                    canManage={canManage}
                    onEdit={() => setEditing("revert")}
                  />
                </div>
              </ScrollArea>
            </>
          ) : null}
        </SheetContent>
      </Sheet>
      {responseAction && canManage ? (
        <EditorDialog
          key={`${responseAction.id}:${editing}`}
          responseAction={responseAction}
          editing={editing}
          onClose={closeEditor}
        />
      ) : null}
    </>
  )
}

function EditorDialog({
  responseAction,
  editing,
  onClose,
}: {
  responseAction: ResponseActionRead
  editing: Editing | null
  onClose: () => void
}) {
  const props = { responseAction, onClose }
  switch (editing) {
    case null:
      return null
    case "details":
      return <ResponseActionDetailsDialog {...props} />
    case "icon":
      return <ResponseActionIconDialog {...props} />
    case "run":
      if (responseAction.kind === "agent") {
        return <ResponseActionAgentDialog {...props} />
      }
      return <ResponseActionInputsDialog {...props} />
    default:
      return <ResponseActionCallDialog {...props} kind={editing} />
  }
}
