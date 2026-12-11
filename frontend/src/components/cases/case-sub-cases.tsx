"use client"

import { Command as CommandPrimitive } from "cmdk"
import {
  Check,
  CornerDownRight,
  ListTree,
  Plus,
  SearchIcon,
  X,
} from "lucide-react"
import Link from "next/link"
import { useLayoutEffect, useState } from "react"
import type { CaseParentRead, CaseRead, CaseReadMinimal } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CaseBadge } from "@/components/cases/case-badge"
import {
  getCategoryTextClass,
  PRIORITIES,
  STATUSES,
} from "@/components/cases/case-categories"
import {
  CasePanelEmptyAction,
  CasePanelEmptyNote,
} from "@/components/cases/case-panel-empty-action"
import { CasePropertiesCard } from "@/components/cases/case-related-cases-list"
import {
  CASE_PANEL_ACTION_ROW_CLASS,
  CASE_PANEL_BOX_CLASS,
} from "@/components/cases/case-task-fields"
import { Spinner } from "@/components/loading/spinner"
import { Button } from "@/components/ui/button"
import { CheckIndicator } from "@/components/ui/check-indicator"
import {
  Command,
  CommandEmpty,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import { Dialog, DialogContent } from "@/components/ui/dialog"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { Input } from "@/components/ui/input"
import { Kbd } from "@/components/ui/kbd"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useToast } from "@/components/ui/use-toast"
import {
  type CaseHierarchyFilter,
  useCaseSearchInfinite,
} from "@/hooks/use-case-search-infinite"
import { useDebounce } from "@/hooks/use-debounce"
import { runChunkedCaseBatch } from "@/lib/cases/batch"
import { invalidateCaseListAndDetails } from "@/lib/cases/invalidation"
import { caseHref } from "@/lib/cases/urls"
import { useBatchChangeCaseParent } from "@/lib/hooks"
import { useQueryClient } from "@/lib/query"
import { isMac } from "@/lib/tiptap-utils"
import { cn } from "@/lib/utils"

const SUB_CASES_PAGE_SIZE = 25
const PICKER_PAGE_SIZE = 20
const LOAD_MORE_VALUE = "__load_more__"

/** "Sub-case of CASE-0001" link shown above a sub-case's title. */
export function CaseParentBreadcrumb({
  parent,
  workspaceId,
}: {
  parent: CaseParentRead
  workspaceId: string
}) {
  return (
    <Link
      href={caseHref(workspaceId, parent.id)}
      className="mb-1 flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
    >
      <CornerDownRight className="size-3 shrink-0" />
      <span className="shrink-0">Sub-case of</span>
      <span className="shrink-0 font-medium">{parent.short_id}</span>
      <span className="truncate">{parent.summary}</span>
    </Link>
  )
}

function CaseSummaryRow({
  caseItem,
  workspaceId,
  trailing,
}: {
  caseItem: CaseReadMinimal
  workspaceId: string
  trailing?: React.ReactNode
}) {
  const status = STATUSES[caseItem.status]
  const priority = PRIORITIES[caseItem.priority]
  return (
    <HoverCard openDelay={300} closeDelay={100}>
      <HoverCardTrigger asChild>
        <div className="group flex h-9 items-center gap-2 rounded-md px-2 hover:bg-muted/50">
          <Link
            href={caseHref(workspaceId, caseItem.id)}
            className="flex min-w-0 flex-1 items-center gap-2"
          >
            <span className="shrink-0 text-xs font-medium text-muted-foreground">
              {caseItem.short_id}
            </span>
            <span className="truncate text-sm">{caseItem.summary}</span>
          </Link>
          {status && (
            <CaseBadge
              value={caseItem.status}
              label={status.label}
              icon={status.icon}
              color={status.color}
              className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
            />
          )}
          {priority && (
            <CaseBadge
              value={caseItem.priority}
              label={priority.label}
              icon={priority.icon}
              color={priority.color}
              className="h-5 shrink-0 px-1.5 py-0 text-[10px]"
            />
          )}
          {trailing}
        </div>
      </HoverCardTrigger>
      <HoverCardContent
        side="right"
        align="start"
        sideOffset={8}
        collisionPadding={8}
        className="max-h-[min(80vh,40rem)] w-96 overflow-y-auto p-0"
      >
        <CasePropertiesCard caseData={caseItem} workspaceId={workspaceId} />
      </HoverCardContent>
    </HoverCard>
  )
}

/**
 * The case page's Sub-cases panel. A top-level case lists its sub-cases in a
 * searchable, cursor-paginated, scrollable section; a sub-case links back to
 * its parent instead, since sub-cases are one level deep.
 */
export function CaseSubCasesPanel({
  caseData,
  workspaceId,
}: {
  caseData: CaseRead
  workspaceId: string
}) {
  const canUpdate = useScopeCheck("case:update") === true
  const queryClient = useQueryClient()
  const { toast } = useToast()
  const [search, setSearch] = useState("")
  const [debouncedSearch] = useDebounce(search.trim(), 300)
  const [addDialogOpen, setAddDialogOpen] = useState(false)
  const [removingId, setRemovingId] = useState<string | null>(null)

  const {
    items: subCases,
    isLoading,
    error,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useCaseSearchInfinite({
    workspaceId,
    parentId: caseData.id,
    searchTerm: debouncedSearch,
    pageSize: SUB_CASES_PAGE_SIZE,
    enabled: !caseData.parent,
  })
  const { batchChangeCaseParent } = useBatchChangeCaseParent({ workspaceId })

  const handleRemove = async (subCase: CaseReadMinimal) => {
    setRemovingId(subCase.id)
    const result = await runChunkedCaseBatch([subCase.id], (chunk) =>
      batchChangeCaseParent({ caseIds: chunk, parentId: null })
    )
    if (result.error) {
      console.error("Failed to remove sub-case:", result.error)
      toast({ variant: "destructive", title: "Failed to remove sub-case" })
    } else if (result.failed > 0) {
      toast({
        variant: "destructive",
        title: "Failed to remove sub-case",
        description: result.errors[0],
      })
    } else {
      toast({ title: `Removed ${subCase.short_id} from this case` })
    }
    setRemovingId(null)
    await invalidateCaseListAndDetails(queryClient)
  }

  if (caseData.parent) {
    return (
      <div className={CASE_PANEL_BOX_CLASS}>
        <div className="flex flex-col gap-1 px-2 py-1 text-sm">
          <CaseParentBreadcrumb
            parent={caseData.parent}
            workspaceId={workspaceId}
          />
          <p className="text-xs text-muted-foreground">
            Sub-cases are one level deep, so this case can't have its own
            sub-cases.
          </p>
        </div>
      </div>
    )
  }

  // With nothing to search, the panel is just its action, boxed like every
  // other case panel's empty state.
  const isEmpty =
    !isLoading &&
    !error &&
    subCases.length === 0 &&
    search.trim() === "" &&
    debouncedSearch === ""

  return (
    <>
      {isEmpty && canUpdate && (
        <CasePanelEmptyAction
          icon={<Plus className="size-4" />}
          onClick={() => setAddDialogOpen(true)}
        >
          Add sub-cases
        </CasePanelEmptyAction>
      )}
      {isEmpty && !canUpdate && (
        <CasePanelEmptyNote>No sub-cases</CasePanelEmptyNote>
      )}
      <div
        hidden={isEmpty}
        className={cn(
          CASE_PANEL_BOX_CLASS,
          "flex flex-col gap-1",
          isEmpty && "hidden"
        )}
      >
        <div className="flex items-center gap-2 px-2">
          <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search sub-cases..."
            aria-label="Search sub-cases"
            className="h-8 border-none bg-transparent p-0 text-sm shadow-none focus-visible:ring-0"
          />
          {canUpdate && (
            <Button
              variant="ghost"
              size="sm"
              className="h-6 shrink-0 px-2 text-xs"
              onClick={() => setAddDialogOpen(true)}
            >
              <Plus className="mr-1 size-3.5" />
              Add sub-cases
            </Button>
          )}
        </div>
        <div className="max-h-96 overflow-y-auto">
          {isLoading &&
            [...Array(3)].map((_, index) => (
              <Skeleton key={index} className="mx-2 my-1 h-7 rounded-md" />
            ))}
          {error && (
            <p className="px-2 py-2 text-sm text-muted-foreground">
              Failed to load sub-cases
            </p>
          )}
          {!isLoading && !error && subCases.length === 0 && debouncedSearch && (
            <p className="px-2 py-2 text-sm text-muted-foreground">
              No sub-cases match your search
            </p>
          )}
          {subCases.map((subCase) => (
            <CaseSummaryRow
              key={subCase.id}
              caseItem={subCase}
              workspaceId={workspaceId}
              trailing={
                canUpdate ? (
                  <button
                    type="button"
                    onClick={() => handleRemove(subCase)}
                    disabled={removingId !== null}
                    className="-ml-2 flex h-6 w-0 shrink-0 items-center justify-center overflow-hidden rounded-md text-muted-foreground opacity-0 transition-all hover:bg-muted hover:text-foreground focus-visible:ml-0 focus-visible:w-6 focus-visible:opacity-100 group-hover:ml-0 group-hover:w-6 group-hover:opacity-100 disabled:opacity-50"
                    aria-label={`Remove ${subCase.short_id} from this case`}
                    title="Remove from this case"
                  >
                    {removingId === subCase.id ? (
                      <Spinner className="size-3" />
                    ) : (
                      <X className="size-3.5" />
                    )}
                  </button>
                ) : null
              }
            />
          ))}
          {hasNextPage && (
            <button
              type="button"
              onClick={() => fetchNextPage()}
              disabled={isFetchingNextPage}
              className={cn(
                CASE_PANEL_ACTION_ROW_CLASS,
                "flex w-full items-center justify-center gap-2 text-xs text-muted-foreground hover:bg-muted/50 hover:text-foreground"
              )}
            >
              {isFetchingNextPage && <Spinner className="size-3" />}
              Load more
            </button>
          )}
        </div>
      </div>
      <AddSubCasesDialog
        open={addDialogOpen}
        onOpenChange={setAddDialogOpen}
        parent={caseData}
        workspaceId={workspaceId}
      />
    </>
  )
}

/** Outcome of a {@link CasePickerDialog} confirmation. */
export interface CasePickerConfirmResult {
  close: boolean
  /** Cases already handled; they leave the selection when the dialog stays open. */
  succeededIds?: ReadonlySet<string>
}

/**
 * Searchable, paginated case picker in a command palette layout. Arrow keys
 * move the highlight and Enter marks the highlighted case; picks one case, or
 * several with `multiple`. `onConfirm` decides whether the dialog closes.
 */
export function CasePickerDialog({
  open,
  onOpenChange,
  workspaceId,
  title,
  placeholder,
  markLabel,
  hierarchy,
  multiple = false,
  isCandidate,
  isDisabled,
  confirmLabel,
  onConfirm,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspaceId: string
  /** Screen-reader title of the dialog. */
  title: string
  /** Search input placeholder, which doubles as the visible heading. */
  placeholder: string
  /** Footer hint for what Enter does to the highlighted case. */
  markLabel?: string
  /** Which cases the search returns. */
  hierarchy: CaseHierarchyFilter
  multiple?: boolean
  isCandidate?: (item: CaseReadMinimal) => boolean
  isDisabled?: (item: CaseReadMinimal) => boolean
  confirmLabel: (selected: CaseReadMinimal[]) => string
  onConfirm: (selected: CaseReadMinimal[]) => Promise<CasePickerConfirmResult>
}) {
  const [selected, setSelected] = useState<Map<string, CaseReadMinimal>>(
    new Map()
  )
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [search, setSearch] = useState("")
  const [debouncedSearch] = useDebounce(search.trim(), 300)
  const picker = useCaseSearchInfinite({
    workspaceId,
    searchTerm: debouncedSearch,
    hierarchy,
    pageSize: PICKER_PAGE_SIZE,
    enabled: open,
  })
  const candidates = isCandidate
    ? picker.items.filter(isCandidate)
    : picker.items
  const selectedItems = [...selected.values()]
  const canConfirm = selected.size > 0 && !isSubmitting
  const [highlighted, setHighlighted] = useState("")
  const highlightIsVisible =
    candidates.some((item) => item.id === highlighted) ||
    (highlighted === LOAD_MORE_VALUE && picker.hasNextPage)
  // New search results replace the rows, so fall back to the first enabled one.
  const firstEnabled = candidates.find((item) => !isDisabled?.(item))
  const activeValue = highlightIsVisible
    ? highlighted
    : (firstEnabled?.id ?? "")
  const [commandEl, setCommandEl] = useState<HTMLDivElement | null>(null)

  // cmdk only updates aria-activedescendant on its own selection changes, so
  // keep it in sync with the fallback highlight.
  useLayoutEffect(() => {
    const input = commandEl?.querySelector("[cmdk-input]")
    if (!commandEl || !input) {
      return
    }
    const row = Array.from(commandEl.querySelectorAll("[cmdk-item]")).find(
      (el) => el.getAttribute("data-value") === activeValue
    )
    if (row?.id) {
      input.setAttribute("aria-activedescendant", row.id)
    } else {
      input.removeAttribute("aria-activedescendant")
    }
  })

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      setSelected(new Map())
      setSearch("")
    }
    onOpenChange(next)
  }

  const toggle = (item: CaseReadMinimal) => {
    setSelected((prev) => {
      const next = new Map(multiple ? prev : [])
      if (prev.has(item.id)) {
        next.delete(item.id)
      } else {
        next.set(item.id, item)
      }
      return next
    })
  }

  const handleConfirm = async () => {
    if (!canConfirm) {
      return
    }
    setIsSubmitting(true)
    try {
      const { close, succeededIds } = await onConfirm(selectedItems)
      if (close) {
        handleOpenChange(false)
      } else if (succeededIds) {
        setSelected(
          (prev) => new Map([...prev].filter(([id]) => !succeededIds.has(id)))
        )
      }
    } finally {
      setIsSubmitting(false)
    }
  }

  const handleKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault()
      void handleConfirm()
    }
  }

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        size="md"
        title={title}
        aria-describedby={undefined}
        className="max-w-2xl"
      >
        <Command
          ref={setCommandEl}
          shouldFilter={false}
          loop
          value={activeValue}
          onValueChange={setHighlighted}
          onKeyDown={handleKeyDown}
          className="min-h-0 flex-1 rounded-none bg-background"
        >
          <CommandPrimitive.Input
            value={search}
            onValueChange={setSearch}
            onKeyDown={(event) => {
              // Keep Home/End for the caret instead of jumping the highlight.
              if (event.key === "Home" || event.key === "End") {
                event.stopPropagation()
              }
            }}
            placeholder={placeholder}
            aria-label="Search cases"
            autoFocus
            className="h-12 shrink-0 border-b bg-transparent pl-4 pr-12 text-sm outline-none placeholder:text-muted-foreground"
          />
          <CommandList className="max-h-none min-h-0 flex-1 p-1.5">
            {picker.isLoading ? (
              <div className="flex justify-center p-4">
                <Spinner className="size-4" />
              </div>
            ) : (
              <CommandEmpty className="py-6 text-center text-sm text-muted-foreground">
                No cases found
              </CommandEmpty>
            )}
            {candidates.map((item) => (
              <CasePickerRow
                key={item.id}
                item={item}
                checked={selected.has(item.id)}
                disabled={isDisabled?.(item) ?? false}
                multiple={multiple}
                onSelect={() => toggle(item)}
              />
            ))}
            {picker.hasNextPage && (
              <CommandItem
                value={LOAD_MORE_VALUE}
                onSelect={() => picker.fetchNextPage()}
                disabled={picker.isFetchingNextPage}
                className="h-9 justify-center gap-2 px-3 text-xs text-muted-foreground"
              >
                {picker.isFetchingNextPage && <Spinner className="size-3" />}
                Load more
              </CommandItem>
            )}
          </CommandList>
        </Command>
        <div className="flex h-12 shrink-0 items-center gap-3 border-t px-4 text-xs text-muted-foreground">
          <span className="hidden items-center gap-1.5 sm:flex">
            <Kbd>↑↓</Kbd>
            Navigate
          </span>
          <span className="flex items-center gap-1.5">
            <Kbd>↵</Kbd>
            {markLabel ?? (multiple ? "Mark" : "Select")}
          </span>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                size="sm"
                className="ml-auto"
                onClick={handleConfirm}
                disabled={!canConfirm}
              >
                {isSubmitting && <Spinner className="mr-2 size-3" />}
                {confirmLabel(selectedItems)}
              </Button>
            </TooltipTrigger>
            <TooltipContent>{isMac() ? "⌘↵" : "Ctrl+↵"}</TooltipContent>
          </Tooltip>
        </div>
      </DialogContent>
    </Dialog>
  )
}

function AddSubCasesDialog({
  open,
  onOpenChange,
  parent,
  workspaceId,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  parent: CaseRead
  workspaceId: string
}) {
  const queryClient = useQueryClient()
  const { toast } = useToast()
  const { batchChangeCaseParent } = useBatchChangeCaseParent({ workspaceId })

  const handleConfirm = async (
    selected: CaseReadMinimal[]
  ): Promise<CasePickerConfirmResult> => {
    const result = await runChunkedCaseBatch(
      selected.map((item) => item.id),
      (chunk) => batchChangeCaseParent({ caseIds: chunk, parentId: parent.id })
    )
    await invalidateCaseListAndDetails(queryClient)
    const added = result.succeededIds.size
    if (result.error) {
      console.error("Failed to add sub-cases:", result.error)
      toast({ variant: "destructive", title: "Failed to add sub-cases" })
      return { close: false, succeededIds: result.succeededIds }
    }
    if (result.failed > 0) {
      toast({
        variant: "warning",
        title: `${added} added, ${result.failed} failed`,
        description: result.errors[0],
      })
      return { close: false, succeededIds: result.succeededIds }
    }
    toast({ title: `Added ${added} sub-case${added === 1 ? "" : "s"}` })
    return { close: true }
  }

  return (
    <CasePickerDialog
      open={open}
      onOpenChange={onOpenChange}
      workspaceId={workspaceId}
      title={`Add sub-cases to ${parent.short_id}`}
      placeholder={`Add sub-cases to ${parent.short_id}...`}
      markLabel="Mark as sub-case"
      // Sub-cases of other parents can be moved here.
      hierarchy="all"
      multiple
      isCandidate={(item) =>
        item.id !== parent.id && item.parent?.id !== parent.id
      }
      isDisabled={(item) => item.num_sub_cases > 0}
      confirmLabel={(items) =>
        items.length > 0 ? `Add ${items.length}` : "Add"
      }
      onConfirm={handleConfirm}
    />
  )
}

function CasePickerRow({
  item,
  checked,
  disabled,
  multiple,
  onSelect,
}: {
  item: CaseReadMinimal
  checked: boolean
  disabled: boolean
  multiple: boolean
  onSelect: () => void
}) {
  const status = STATUSES[item.status]
  const StatusIcon = status?.icon
  return (
    <CommandItem
      value={item.id}
      onSelect={onSelect}
      disabled={disabled}
      aria-checked={checked}
      title={disabled ? "Has its own sub-cases" : undefined}
      className="group h-10 gap-3 rounded-md px-3"
    >
      {multiple && <CheckIndicator checked={checked} disabled={disabled} />}
      {StatusIcon && (
        <StatusIcon
          className={cn("!size-3.5", getCategoryTextClass(status.color))}
          aria-label={status.label}
        />
      )}
      <span className="w-[4.5rem] shrink-0 text-xs font-medium tabular-nums text-muted-foreground">
        {item.short_id}
      </span>
      <span className="min-w-0 flex-1 truncate">{item.summary}</span>
      {item.parent && (
        <span className="flex shrink-0 items-center gap-1 text-xs text-muted-foreground">
          <CornerDownRight className="!size-3" />
          {item.parent.short_id}
        </span>
      )}
      {item.num_sub_cases > 0 && (
        <span className="flex shrink-0 items-center gap-1 text-xs text-muted-foreground">
          <ListTree className="!size-3" />
          {item.num_sub_cases}
        </span>
      )}
      {!multiple && checked && <Check className="!size-3.5 text-foreground" />}
    </CommandItem>
  )
}
