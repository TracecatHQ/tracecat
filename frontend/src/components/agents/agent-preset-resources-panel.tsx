"use client"

import { FolderKanban, type LucideIcon, Table2, X } from "lucide-react"
import { type ComponentType, useState } from "react"
import {
  $ResourceAccess,
  $ResourceKind,
  type ResourceAccess,
  type ResourceKind,
} from "@/client"
import {
  LogoTile,
  RAIL_LIST_ROW,
  RAIL_REMOVE_BUTTON,
  RailEmpty,
  RailSectionHeader,
} from "@/components/agents/agent-preset-rail-primitives"
import { CasePickerDialog } from "@/components/cases/case-sub-cases"
import { Button } from "@/components/ui/button"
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

export type ResourceBindingFormValue = {
  kind: ResourceKind
  resourceId: string
  access: ResourceAccess
  /** Table name or case short ID, shown in the rail. */
  name: string
}

type PickedResource = { id: string; name: string }

type ResourcePickerProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspaceId: string
  boundIds: ReadonlySet<string>
  onPick: (resources: PickedResource[]) => void
}

const ACCESS_LABELS: Record<ResourceAccess, string> = {
  read: "Read",
  write: "Read & write",
}

function TablePicker({
  open,
  onOpenChange,
  workspaceId,
  boundIds,
  onPick,
}: ResourcePickerProps) {
  const { tables } = useListTables({ workspaceId })
  const available = (tables ?? []).filter((table) => !boundIds.has(table.id))
  return (
    <CommandDialog open={open} onOpenChange={onOpenChange}>
      <DialogDescription className="sr-only">
        Choose a table the agent can use.
      </DialogDescription>
      <CommandInput placeholder="Search tables..." />
      <CommandList>
        <CommandEmpty>No tables found.</CommandEmpty>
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
  boundIds,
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
      isCandidate={(item) => !boundIds.has(item.id)}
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

const RESOURCE_KIND_UI: Record<
  ResourceKind,
  {
    title: string
    addLabel: string
    icon: LucideIcon
    Picker: ComponentType<ResourcePickerProps>
  }
> = {
  table: {
    title: "Tables",
    addLabel: "Add table",
    icon: Table2,
    Picker: TablePicker,
  },
  case: {
    title: "Cases",
    addLabel: "Add case",
    icon: FolderKanban,
    Picker: CasePicker,
  },
}

/** Tables and cases the agent gets pinned tools for. */
export function AgentPresetResourcesPanel({
  workspaceId,
  value,
  onChange,
  isSaving,
}: {
  workspaceId: string
  value: ResourceBindingFormValue[]
  onChange: (next: ResourceBindingFormValue[]) => void
  isSaving: boolean
}) {
  const [pickerKind, setPickerKind] = useState<ResourceKind | null>(null)
  const boundIds = new Set(value.map((binding) => binding.resourceId))

  function setAccess(resourceId: string, selected: string) {
    const access = $ResourceAccess.enum.find((option) => option === selected)
    if (!access) return
    onChange(
      value.map((binding) =>
        binding.resourceId === resourceId ? { ...binding, access } : binding
      )
    )
  }

  function remove(resourceId: string) {
    onChange(value.filter((binding) => binding.resourceId !== resourceId))
  }

  function renderRow(binding: ResourceBindingFormValue) {
    const label = binding.name || binding.resourceId
    const Icon = RESOURCE_KIND_UI[binding.kind].icon
    return (
      <div key={binding.resourceId} className={RAIL_LIST_ROW}>
        <LogoTile>
          <Icon />
        </LogoTile>
        <span
          className="min-w-0 flex-1 truncate font-mono text-[12.5px]"
          title={binding.resourceId}
        >
          {label}
        </span>
        <Select
          value={binding.access}
          onValueChange={(selected) => setAccess(binding.resourceId, selected)}
          disabled={isSaving}
        >
          <SelectTrigger
            className="h-7 w-[112px] shrink-0 text-xs"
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
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className={RAIL_REMOVE_BUTTON}
          onClick={() => remove(binding.resourceId)}
          disabled={isSaving}
          aria-label={`Remove ${label}`}
        >
          <X className="size-3" />
        </Button>
      </div>
    )
  }

  return (
    <div className="flex flex-col gap-6">
      <p className="px-2 text-[12.5px] text-muted-foreground">
        The agent gets tools fixed to each table and case. Read &amp; write also
        adds tools that change them.
      </p>
      {$ResourceKind.enum.map((kind) => {
        const ui = RESOURCE_KIND_UI[kind]
        const bound = value.filter((binding) => binding.kind === kind)
        return (
          <section key={kind}>
            <RailSectionHeader
              title={ui.title}
              count={bound.length}
              addLabel={ui.addLabel}
              onAdd={() => setPickerKind(kind)}
              addDisabled={isSaving}
            />
            {bound.length === 0 ? <RailEmpty /> : bound.map(renderRow)}
            <ui.Picker
              open={pickerKind === kind}
              onOpenChange={(open) => setPickerKind(open ? kind : null)}
              workspaceId={workspaceId}
              boundIds={boundIds}
              onPick={(picked) =>
                onChange([
                  ...value,
                  ...picked.map(
                    ({ id, name }): ResourceBindingFormValue => ({
                      kind,
                      resourceId: id,
                      access: "read",
                      name,
                    })
                  ),
                ])
              }
            />
          </section>
        )
      })}
    </div>
  )
}
