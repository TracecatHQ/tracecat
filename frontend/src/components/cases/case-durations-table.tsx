"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import type { LucideIcon } from "lucide-react"
import { GitCompare, Info } from "lucide-react"
import { useMemo, useState } from "react"
import type {
  CaseDurationAnchor_Output,
  CaseDurationAnchorSelection,
  CaseDurationChangeAnchor_Output,
  CaseDurationDefinitionRead,
  CaseDurationDefinitionUpdate,
  CaseDurationEventAnchor,
} from "@/client"
import {
  isChangeAnchor,
  summarizeChangeAnchor,
} from "@/components/cases/case-duration-anchors"
import type { CaseDurationLookups } from "@/components/cases/case-duration-fields"
import {
  CASE_EVENT_FILTER_OPTIONS,
  getCaseEventOption,
  isCaseDropdownEventType,
  isCaseEventFilterType,
  isCaseFieldEventType,
  isCaseTagEventType,
} from "@/components/cases/case-duration-options"
import { UpdateCaseDurationDialog } from "@/components/cases/update-case-duration-dialog"
import {
  DataTable,
  DataTableColumnHeader,
  type DataTableToolbarProps,
} from "@/components/data-table"
import { ManagedResourceStatus } from "@/components/managed/managed-resource-status"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useCaseDurationLookups } from "@/hooks/use-case-duration-lookups"
import { useManagedResources } from "@/hooks/use-managed-resources"
import { useWorkspaceId } from "@/providers/workspace-id"

interface CaseDurationsTableProps {
  durations: CaseDurationDefinitionRead[]
  onDeleteDuration: (durationId: string) => Promise<void>
  isDeleting?: boolean
  onUpdateDuration: (
    durationId: string,
    payload: CaseDurationDefinitionUpdate
  ) => Promise<void>
  isUpdating?: boolean
  updatingDurationId?: string | null
}

const SELECTION_LABELS: Record<CaseDurationAnchorSelection, string> = {
  first: "First seen",
  last: "Last seen",
}

const defaultToolbarProps: DataTableToolbarProps<CaseDurationDefinitionRead> = {
  filterProps: {
    placeholder: "Filter durations...",
    column: "name",
  },
}

function getAnchorFilterValues(anchor: CaseDurationEventAnchor): unknown {
  if (isCaseEventFilterType(anchor.event_type)) {
    return anchor.filters?.new_values
  }
  if (isCaseTagEventType(anchor.event_type)) {
    return anchor.filters?.tag_refs
  }
  if (isCaseFieldEventType(anchor.event_type)) {
    return anchor.filters?.field_ids
  }
  if (isCaseDropdownEventType(anchor.event_type)) {
    return anchor.filters?.dropdown_option_ids
  }
  return undefined
}

/**
 * Turn a legacy event filter value (a list, one string or `{ $in: [...] }`)
 * into a list of strings.
 */
function normalizeFilterValues(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value.filter((item): item is string => typeof item === "string")
  }
  if (typeof value === "string") {
    return [value]
  }
  if (
    value &&
    typeof value === "object" &&
    Array.isArray((value as { $in?: unknown[] }).$in)
  ) {
    const inArray = (value as { $in: unknown[] }).$in
    return inArray.filter((item): item is string => typeof item === "string")
  }
  return []
}

/** One anchor's icon, title, detail badges and which match it uses. */
function AnchorSummary({
  icon: Icon,
  title,
  details,
  selection,
}: {
  icon: LucideIcon
  title: string
  details: string[]
  selection: CaseDurationAnchorSelection
}) {
  return (
    <div className="flex flex-col gap-2 text-xs text-foreground">
      <div className="flex items-center gap-2 whitespace-nowrap">
        <Icon className="h-4 w-4 flex-none text-muted-foreground" aria-hidden />
        <span className="font-medium">{title}</span>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {details.map((detail, index) => (
          <Badge
            key={`${detail}-${index}`}
            variant="secondary"
            className="px-2 py-0.5 whitespace-nowrap"
          >
            {detail}
          </Badge>
        ))}
        <Badge
          variant="outline"
          className="border-dashed px-2 py-0.5 whitespace-nowrap"
        >
          {SELECTION_LABELS[selection]}
        </Badge>
      </div>
    </div>
  )
}

/** A change anchor: the field, its from and to values, and actor filter. */
function ChangeAnchorCell({
  anchor,
  lookups,
}: {
  anchor: CaseDurationChangeAnchor_Output
  lookups: CaseDurationLookups
}) {
  const summary = summarizeChangeAnchor(anchor, lookups)
  const details = [
    summary.from ? `From ${summary.from}` : null,
    summary.to ? `To ${summary.to}` : null,
    summary.actor ? `By ${summary.actor}` : null,
    summary.ignoreCreation ? "Ignores creation" : null,
  ].filter((detail): detail is string => detail !== null)
  return (
    <AnchorSummary
      icon={GitCompare}
      title={summary.title}
      details={details}
      selection={anchor.selection ?? "first"}
    />
  )
}

/** An event anchor: the event type and, for legacy types, its filters. */
function EventAnchorCell({
  anchor,
  lookups,
}: {
  anchor: CaseDurationEventAnchor
  lookups: CaseDurationLookups
}) {
  const { icon, label } = getCaseEventOption(anchor.event_type)
  const valueLabels: string[] = []

  const rawFilterValue = getAnchorFilterValues(anchor)
  if (rawFilterValue) {
    for (const value of normalizeFilterValues(rawFilterValue)) {
      if (isCaseEventFilterType(anchor.event_type)) {
        const option = CASE_EVENT_FILTER_OPTIONS[
          anchor.event_type
        ].options.find((filterOption) => filterOption.value === value)
        valueLabels.push(option?.label ?? value)
      } else if (isCaseTagEventType(anchor.event_type)) {
        valueLabels.push(
          lookups.tags?.find((tag) => tag.ref === value)?.name ?? value
        )
      } else if (isCaseFieldEventType(anchor.event_type)) {
        valueLabels.push(
          lookups.fields?.find((field) => field.id === value)?.display_name ??
            value
        )
      } else {
        valueLabels.push(value)
      }
    }
  }
  if (
    isCaseDropdownEventType(anchor.event_type) &&
    anchor.filters?.dropdown_definition_id
  ) {
    const definitionId = anchor.filters.dropdown_definition_id
    valueLabels.unshift(
      lookups.dropdowns?.find((d) => d.id === definitionId)?.name ??
        definitionId
    )
  }

  return (
    <AnchorSummary
      icon={icon}
      title={label}
      details={valueLabels}
      selection={anchor.selection ?? "first"}
    />
  )
}

/** One side of a duration definition in the table. */
function AnchorCell({
  anchor,
  lookups,
}: {
  anchor: CaseDurationAnchor_Output
  lookups: CaseDurationLookups
}) {
  if (isChangeAnchor(anchor)) {
    return <ChangeAnchorCell anchor={anchor} lookups={lookups} />
  }
  return <EventAnchorCell anchor={anchor} lookups={lookups} />
}

export function CaseDurationsTable({
  durations,
  onDeleteDuration,
  isDeleting,
  onUpdateDuration,
  isUpdating,
  updatingDurationId,
}: CaseDurationsTableProps) {
  const [selectedDuration, setSelectedDuration] =
    useState<CaseDurationDefinitionRead | null>(null)
  const [editingDuration, setEditingDuration] =
    useState<CaseDurationDefinitionRead | null>(null)
  const [isUpdateDialogOpen, setIsUpdateDialogOpen] = useState(false)
  // Managed durations keep their definition.
  const { isManaged } = useManagedResources()

  const workspaceId = useWorkspaceId()
  const lookups = useCaseDurationLookups(workspaceId)

  const handleUpdateDialogChange = (open: boolean) => {
    setIsUpdateDialogOpen(open)
    if (!open) {
      setEditingDuration(null)
    }
  }

  const isDialogUpdating = useMemo(() => {
    if (!isUpdating) {
      return false
    }

    if (!editingDuration) {
      return isUpdating
    }

    if (!updatingDurationId) {
      return isUpdating
    }

    return editingDuration.id === updatingDurationId
  }, [isUpdating, editingDuration, updatingDurationId])

  return (
    <>
      <AlertDialog
        onOpenChange={(isOpen) => {
          if (!isOpen) {
            setSelectedDuration(null)
          }
        }}
      >
        <DataTable
          data={durations}
          columns={[
            {
              accessorKey: "name",
              header: ({ column }) => (
                <DataTableColumnHeader column={column} title="Name" />
              ),
              cell: ({ row }) => (
                <div className="flex items-center gap-2 text-xs font-medium text-foreground">
                  <span>
                    {row.getValue<CaseDurationDefinitionRead["name"]>("name")}
                  </span>
                  <ManagedResourceStatus
                    resourceType="case_duration"
                    id={row.original.id}
                    name={row.original.name}
                    showDetach
                  />
                  {row.original.description ? (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="size-5 p-0 text-muted-foreground"
                          aria-label="View duration description"
                        >
                          <Info className="size-3" aria-hidden />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-[240px] text-xs">
                        {row.original.description}
                      </TooltipContent>
                    </Tooltip>
                  ) : null}
                </div>
              ),
              enableSorting: true,
              enableHiding: false,
              meta: {
                headerStyle: { width: "18%" },
                cellStyle: { width: "18%" },
              },
            },
            {
              id: "start_anchor",
              header: () => <span className="text-xs font-semibold">From</span>,
              cell: ({ row }) => (
                <AnchorCell
                  anchor={row.original.start_anchor}
                  lookups={lookups}
                />
              ),
              enableSorting: false,
              enableHiding: false,
              meta: {
                headerStyle: { width: "41%" },
                cellStyle: { width: "41%", verticalAlign: "top" },
              },
            },
            {
              id: "end_anchor",
              header: () => <span className="text-xs font-semibold">To</span>,
              cell: ({ row }) => (
                <AnchorCell
                  anchor={row.original.end_anchor}
                  lookups={lookups}
                />
              ),
              enableSorting: false,
              enableHiding: false,
              meta: {
                headerStyle: { width: "41%" },
                cellStyle: { width: "41%", verticalAlign: "top" },
              },
            },
            {
              id: "actions",
              enableHiding: false,
              cell: ({ row }) => (
                <div className="flex justify-end">
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button variant="ghost" className="size-8 p-0">
                        <span className="sr-only">Open menu</span>
                        <DotsHorizontalIcon className="size-4" />
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                      <DropdownMenuItem
                        disabled={isManaged("case_duration", row.original.id)}
                        onClick={() => {
                          setEditingDuration(row.original)
                          setIsUpdateDialogOpen(true)
                        }}
                      >
                        Update duration
                      </DropdownMenuItem>
                      <DropdownMenuSeparator />
                      <AlertDialogTrigger
                        asChild
                        disabled={isManaged("case_duration", row.original.id)}
                      >
                        <DropdownMenuItem
                          className="text-rose-500 focus:text-rose-600"
                          disabled={isManaged("case_duration", row.original.id)}
                          onClick={() => setSelectedDuration(row.original)}
                        >
                          Delete
                        </DropdownMenuItem>
                      </AlertDialogTrigger>
                    </DropdownMenuContent>
                  </DropdownMenu>
                </div>
              ),
            },
          ]}
          toolbarProps={defaultToolbarProps}
        />
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete duration</AlertDialogTitle>
            <AlertDialogDescription>
              Are you sure you want to delete
              {selectedDuration ? (
                <span className="font-semibold">
                  {` ${selectedDuration.name}`}
                </span>
              ) : (
                " this duration"
              )}
              ? This action cannot be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={isDeleting}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={isDeleting}
              onClick={async () => {
                if (!selectedDuration) {
                  return
                }

                await onDeleteDuration(selectedDuration.id)
                setSelectedDuration(null)
              }}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <UpdateCaseDurationDialog
        open={isUpdateDialogOpen}
        onOpenChange={handleUpdateDialogChange}
        duration={editingDuration}
        onUpdateDuration={onUpdateDuration}
        isUpdating={isDialogUpdating}
      />
    </>
  )
}
