"use client"

import { LayersIcon, type LucideIcon, Table2 } from "lucide-react"
import type { ComponentType } from "react"
import {
  $ResourceAccess,
  type ResourceAccess,
  type ResourceKind,
} from "@/client"
import { CasePickerDialog } from "@/components/cases/case-sub-cases"
import {
  CommandDialog,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import { DialogDescription } from "@/components/ui/dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useListTables } from "@/lib/hooks"

/** A table or case chosen in a resource picker. */
export type PickedResource = {
  id: string
  /** Table name or case short ID. */
  name: string
}

/** Props shared by the table and case pickers. */
export type ResourcePickerProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspaceId: string
  /** Already bound resources, left out of the picker. */
  isBound: (resource: PickedResource) => boolean
  onPick: (resources: PickedResource[]) => void
}

/** UI labels for each access level. */
export const ACCESS_LABELS: Record<ResourceAccess, string> = {
  read: "Read",
  write: "Read & write",
}

function TablePicker({
  open,
  onOpenChange,
  workspaceId,
  isBound,
  onPick,
}: ResourcePickerProps) {
  const { tables, tablesIsLoading, tablesError } = useListTables(
    { workspaceId },
    { enabled: open }
  )
  const available = (tables ?? []).filter(
    (table) => !isBound({ id: table.id, name: table.name })
  )
  let status = <CommandEmpty>No tables found.</CommandEmpty>
  if (tablesError) {
    status = (
      <p className="py-6 text-center text-sm text-destructive">
        Failed to load tables.
      </p>
    )
  } else if (tablesIsLoading) {
    status = (
      <p className="py-6 text-center text-sm text-muted-foreground">
        Loading tables...
      </p>
    )
  }
  return (
    <CommandDialog open={open} onOpenChange={onOpenChange}>
      <DialogDescription className="sr-only">
        Choose a table the agent can use.
      </DialogDescription>
      <CommandInput placeholder="Search tables..." />
      <CommandList>
        {status}
        <CommandGroup heading="Tables">
          {available.map((table) => (
            <CommandItem
              key={table.id}
              value={`${table.name} ${table.id}`}
              onSelect={() => {
                onPick([{ id: table.id, name: table.name }])
                onOpenChange(false)
              }}
            >
              <span className="font-mono text-xs">{table.name}</span>
            </CommandItem>
          ))}
        </CommandGroup>
      </CommandList>
    </CommandDialog>
  )
}

function CasePicker({
  open,
  onOpenChange,
  workspaceId,
  isBound,
  onPick,
}: ResourcePickerProps) {
  return (
    <CasePickerDialog
      open={open}
      onOpenChange={onOpenChange}
      workspaceId={workspaceId}
      title="Add cases"
      placeholder="Add cases the agent gets tools fixed to..."
      hierarchy="all"
      multiple
      isCandidate={(item) => !isBound({ id: item.id, name: item.short_id })}
      confirmLabel={(items) =>
        items.length > 0 ? `Add ${items.length}` : "Add"
      }
      onConfirm={async (items) => {
        onPick(items.map((item) => ({ id: item.id, name: item.short_id })))
        return { close: true }
      }}
    />
  )
}

/** Title, icon and picker for each resource kind. */
export const RESOURCE_KIND_UI: Record<
  ResourceKind,
  {
    title: string
    addLabel: string
    icon: LucideIcon
    Picker: ComponentType<ResourcePickerProps>
    /** Tools a binding generates at each access, as the server counts them. */
    toolCounts: Record<ResourceAccess, number>
  }
> = {
  table: {
    title: "Tables",
    addLabel: "Add table",
    icon: Table2,
    Picker: TablePicker,
    toolCounts: { read: 2, write: 4 },
  },
  case: {
    title: "Cases",
    addLabel: "Add case",
    icon: LayersIcon,
    Picker: CasePicker,
    toolCounts: { read: 2, write: 4 },
  },
}

/** A binding as the tool count needs it. */
export type CountedResourceBinding = {
  kind: ResourceKind
  resourceId: string
  access: ResourceAccess
}

/**
 * Tools the bindings add toward the preset's tool limit; a resource bound
 * more than once counts once, at its widest access.
 */
export function resourceToolCount(bindings: CountedResourceBinding[]): number {
  const widest = new Map<string, CountedResourceBinding>()
  for (const binding of bindings) {
    const key = `${binding.kind}:${binding.resourceId}`
    if (!widest.has(key) || binding.access === "write") widest.set(key, binding)
  }
  let count = 0
  for (const binding of widest.values())
    count += RESOURCE_KIND_UI[binding.kind].toolCounts[binding.access]
  return count
}

/** Read or Read & write select for one bound resource. */
export function ResourceAccessSelect({
  value,
  label,
  disabled,
  onChange,
}: {
  value: ResourceAccess
  /** Resource name, for the accessible label. */
  label: string
  disabled?: boolean
  onChange: (access: ResourceAccess) => void
}) {
  return (
    <Select
      value={value}
      onValueChange={(selected) => {
        const access = $ResourceAccess.enum.find(
          (option) => option === selected
        )
        if (access) onChange(access)
      }}
      disabled={disabled}
    >
      <SelectTrigger
        className="h-6 w-auto shrink-0 gap-1 border-0 bg-muted/60 px-2 text-[11px] shadow-none hover:bg-muted"
        aria-label={`Access to ${label}`}
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {$ResourceAccess.enum.map((access) => (
          <SelectItem key={access} value={access}>
            {ACCESS_LABELS[access]}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
