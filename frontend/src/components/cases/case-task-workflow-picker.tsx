"use client"

import { Check, CircleSlash, Workflow } from "lucide-react"
import {
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
  useState,
} from "react"
import type { ResponseActionRead } from "@/client"
import { ResponseActionIcon } from "@/components/response-actions/response-action-icon"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from "@/components/ui/command"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { cn } from "@/lib/utils"

/** Props for {@link CaseTaskWorkflowCommand}. */
export interface CaseTaskWorkflowCommandProps {
  /** The workspace's response actions: the only things a task may run. */
  responseActions: readonly ResponseActionRead[]
  /** The task's response action ID; `null` selects "No action". */
  value: string | null
  onSelect: (responseActionId: string | null) => void
  /**
   * Handles Escape inside the palette. Leave unset to let Escape reach the
   * surrounding menu, which closes itself.
   */
  onEscape?: () => void
}

/**
 * The response action palette: a search input over "No action" and the
 * workspace's response actions (workflows and registry actions), with the alias
 * or action name beside the title and a trailing check on the current one. Hosted by {@link CaseTaskWorkflowPicker} in the composer
 * and inline in the task row's "Set workflow" submenu.
 */
export function CaseTaskWorkflowCommand({
  responseActions,
  value,
  onSelect,
  onEscape,
}: CaseTaskWorkflowCommandProps) {
  function handleKeyDown(event: ReactKeyboardEvent<HTMLDivElement>) {
    if (event.key === "Escape") {
      if (onEscape) {
        event.preventDefault()
        event.stopPropagation()
        onEscape()
      }
      return
    }
    // Keep typing in the palette: a parent menu's typeahead would otherwise
    // move focus off the search input, and a parent composer would see Enter.
    event.stopPropagation()
  }

  const workflowItems = responseActions.filter(
    (item) => item.kind === "workflow"
  )
  const actionItems = responseActions.filter((item) => item.kind === "action")

  const agentItems = responseActions.filter((item) => item.kind === "agent")

  function renderItem(item: ResponseActionRead) {
    let hint = item.action_name
    if (item.kind === "workflow") {
      hint = item.workflow_alias
    } else if (item.kind === "agent") {
      hint = item.agent
    }
    return (
      <WorkflowCommandItem
        key={item.id}
        // Title and alias or action name are what the user searches; the ID
        // keeps identical titles unique for cmdk.
        value={[item.title, hint, item.id].filter(Boolean).join(" ")}
        selected={value === item.id}
        onSelect={() => onSelect(item.id)}
        icon={
          <ResponseActionIcon
            responseAction={item}
            className="size-4 rounded-sm p-px"
            iconClassName="size-3.5"
            fallback={
              <Workflow className="size-3.5 shrink-0 text-muted-foreground" />
            }
          />
        }
        label={item.title}
        alias={hint}
      />
    )
  }

  return (
    <Command aria-label="Set action" onKeyDown={handleKeyDown}>
      <CommandInput
        autoFocus
        placeholder="Search response actions…"
        className="text-xs"
      />
      <CommandList className="max-h-[min(300px,calc(var(--radix-popper-available-height,100vh)-3rem))]">
        <CommandEmpty className="py-4 text-center text-xs text-muted-foreground">
          No response actions found.
        </CommandEmpty>
        <CommandGroup>
          <WorkflowCommandItem
            value="No action"
            selected={value === null}
            onSelect={() => onSelect(null)}
            icon={
              <CircleSlash className="size-3.5 shrink-0 text-muted-foreground/70" />
            }
            label="No action"
          />
        </CommandGroup>
        {workflowItems.length > 0 && (
          <>
            <CommandSeparator />
            <CommandGroup heading="Workflows">
              {workflowItems.map(renderItem)}
            </CommandGroup>
          </>
        )}
        {actionItems.length > 0 && (
          <>
            <CommandSeparator />
            <CommandGroup heading="Actions">
              {actionItems.map(renderItem)}
            </CommandGroup>
          </>
        )}
        {agentItems.length > 0 && (
          <>
            <CommandSeparator />
            <CommandGroup heading="Agents">
              {agentItems.map(renderItem)}
            </CommandGroup>
          </>
        )}
        {responseActions.length === 0 && (
          <p className="px-3 pb-3 pt-1 text-[11px] text-muted-foreground">
            Add workflows, actions or agents under Response actions to run them
            from a task.
          </p>
        )}
      </CommandList>
    </Command>
  )
}

function WorkflowCommandItem({
  value,
  selected,
  onSelect,
  icon,
  label,
  alias,
}: {
  value: string
  selected: boolean
  onSelect: () => void
  icon: ReactNode
  label: string
  alias?: string | null
}) {
  return (
    <CommandItem value={value} onSelect={onSelect} className="gap-2 text-xs">
      {icon}
      <span className="min-w-0 flex-1 truncate" title={label}>
        {label}
      </span>
      {alias && (
        <span className="max-w-24 shrink-0 truncate font-mono text-[10px] text-muted-foreground">
          {alias}
        </span>
      )}
      <Check
        className={cn(
          "size-3.5 shrink-0",
          selected ? "opacity-100" : "opacity-0"
        )}
      />
      {/* cmdk owns `aria-selected` for highlight, so current state rides on
          the accessible name instead. */}
      {selected && <span className="sr-only">{", current"}</span>}
    </CommandItem>
  )
}

/** Props for {@link CaseTaskWorkflowPicker}. */
export interface CaseTaskWorkflowPickerProps
  extends Omit<CaseTaskWorkflowCommandProps, "onEscape"> {
  /** The trigger element. */
  children: ReactNode
}

/** {@link CaseTaskWorkflowCommand} in a popover opened by `children`. */
export function CaseTaskWorkflowPicker({
  responseActions,
  value,
  onSelect,
  children,
}: CaseTaskWorkflowPickerProps) {
  const [open, setOpen] = useState(false)

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>{children}</PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-72 p-0"
        onClick={(e) => e.stopPropagation()}
      >
        <CaseTaskWorkflowCommand
          responseActions={responseActions}
          value={value}
          onSelect={(responseActionId) => {
            setOpen(false)
            onSelect(responseActionId)
          }}
          onEscape={() => setOpen(false)}
        />
      </PopoverContent>
    </Popover>
  )
}
