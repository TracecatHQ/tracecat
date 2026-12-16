"use client"

import {
  CaseSensitiveIcon,
  CheckIcon,
  ClockPlusIcon,
  ListChecksIcon,
  MousePointerClickIcon,
  PencilLineIcon,
  ShapesIcon,
  ShieldIcon,
  SquareFunctionIcon,
  Undo2Icon,
  WorkflowIcon,
  XIcon,
} from "lucide-react"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { type ReactNode, useState } from "react"
import type {
  ApiError,
  DefendTactic,
  ResponseActionKind,
  ResponseActionRead,
  ResponseActionSortBy,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import type { FilterOption } from "@/components/filters/filter-multi-select"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  type ListSortFieldOption,
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import {
  DEFEND_TACTIC_ICONS,
  DEFEND_TACTICS,
} from "@/components/response-actions/defend-techniques"
import { ResponseActionEditorDrawer } from "@/components/response-actions/response-action-editor-drawer"
import { ResponseActionsTable } from "@/components/response-actions/response-actions-table"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { toast } from "@/components/ui/use-toast"
import { ClearFiltersButton } from "@/components/views/saved-view-switcher"
import { useDebounce } from "@/hooks/use-debounce"
import {
  RESPONSE_ACTION_EDIT_PARAM,
  useAllResponseActions,
  useResponseActionMutations,
  useResponseActions,
} from "@/hooks/use-response-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

const FILTER_ICON_CLASS = "size-3.5 text-muted-foreground"

const KIND_OPTIONS: FilterOption<string>[] = [
  { value: "workflow", label: "Workflows", icon: WorkflowIcon },
  { value: "action", label: "Actions", icon: SquareFunctionIcon },
  { value: "agent", label: "Agents", icon: MousePointerClickIcon },
]
const TACTIC_OPTIONS: FilterOption<string>[] = DEFEND_TACTICS.map((tactic) => ({
  value: tactic,
  label: tactic,
  icon: DEFEND_TACTIC_ICONS[tactic],
}))
const REVERTIBLE_OPTIONS: FilterOption<string>[] = [
  { value: "true", label: "Revertible", icon: CheckIcon },
  { value: "false", label: "Not revertible", icon: XIcon },
]

/** The API takes one value per filter, so a picker keeps the newest choice. */
function newestChoice(next: string[], current: string): string {
  return next.find((value) => value !== current) ?? "all"
}

function noMode() {}

type KindFilter = "all" | ResponseActionKind
type TacticFilter = "all" | DefendTactic
type RevertibleFilter = "all" | "true" | "false"

const KIND_FILTER_VALUES: readonly KindFilter[] = [
  "all",
  "workflow",
  "action",
  "agent",
]
const REVERTIBLE_FILTER_VALUES: readonly RevertibleFilter[] = [
  "all",
  "true",
  "false",
]

function isKindFilter(value: string): value is KindFilter {
  return KIND_FILTER_VALUES.some((kind) => kind === value)
}

function isTacticFilter(value: string): value is TacticFilter {
  return value === "all" || DEFEND_TACTICS.some((tactic) => tactic === value)
}

function isRevertibleFilter(value: string): value is RevertibleFilter {
  return REVERTIBLE_FILTER_VALUES.some((option) => option === value)
}

const RESPONSE_ACTION_SORT_OPTIONS: Array<
  ListSortFieldOption<ResponseActionSortBy>
> = [
  { value: "name", label: "Name", icon: CaseSensitiveIcon },
  { value: "created_at", label: "Created", icon: ClockPlusIcon },
  { value: "updated_at", label: "Updated", icon: PencilLineIcon },
]

/** The response actions list: the workflows and actions tasks and comment commands may run. */
export function ResponseActionsDashboard() {
  const workspaceId = useWorkspaceId()
  const canManage = useScopeCheck("workflow:update") === true
  const [searchQuery, setSearchQuery] = useState("")
  const [debouncedSearch] = useDebounce(searchQuery, 300)
  const [kindFilter, setKindFilter] = useState<KindFilter>("all")
  const [tacticFilter, setTacticFilter] = useState<TacticFilter>("all")
  const [revertibleFilter, setRevertibleFilter] =
    useState<RevertibleFilter>("all")
  const [sort, setSort] = useState<ListSortValue<ResponseActionSortBy>>({
    field: "name",
    direction: "asc",
  })
  const [pendingDelete, setPendingDelete] = useState<ResponseActionRead | null>(
    null
  )
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const editingId = searchParams?.get(RESPONSE_ACTION_EDIT_PARAM) ?? null
  const { responseActions: allResponseActions } =
    useAllResponseActions(workspaceId)
  const editing =
    allResponseActions.find((item) => item.id === editingId) ?? null

  function setEditingId(id: string | null) {
    const params = new URLSearchParams(searchParams?.toString())
    if (id) {
      params.set(RESPONSE_ACTION_EDIT_PARAM, id)
    } else {
      params.delete(RESPONSE_ACTION_EDIT_PARAM)
    }
    const query = params.toString()
    router.replace(query ? `${pathname}?${query}` : (pathname ?? ""), {
      scroll: false,
    })
  }

  const {
    responseActions,
    isLoading,
    error,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useResponseActions(workspaceId, {
    search: debouncedSearch.trim(),
    kind: kindFilter === "all" ? undefined : kindFilter,
    defendTactic: tacticFilter === "all" ? undefined : tacticFilter,
    revertible:
      revertibleFilter === "all" ? undefined : revertibleFilter === "true",
    sortBy: sort.field,
    descending: sort.direction === "desc",
  })
  const { deleteResponseAction } = useResponseActionMutations(workspaceId)

  const kindValue = kindFilter === "all" ? [] : [kindFilter]
  const tacticValue = tacticFilter === "all" ? [] : [tacticFilter]
  const revertibleValue = revertibleFilter === "all" ? [] : [revertibleFilter]
  function setKind(next: string[]) {
    const value = newestChoice(next, kindFilter)
    if (isKindFilter(value)) {
      setKindFilter(value)
    }
  }
  function setTactic(next: string[]) {
    const value = newestChoice(next, tacticFilter)
    if (isTacticFilter(value)) {
      setTacticFilter(value)
    }
  }
  function setRevertible(next: string[]) {
    const value = newestChoice(next, revertibleFilter)
    if (isRevertibleFilter(value)) {
      setRevertibleFilter(value)
    }
  }
  function clearFilters() {
    setSearchQuery("")
    setKindFilter("all")
    setTacticFilter("all")
    setRevertibleFilter("all")
  }

  const filterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "kind",
      label: "Type",
      icon: <ShapesIcon className={FILTER_ICON_CLASS} />,
      options: KIND_OPTIONS,
      value: kindValue,
      onChange: setKind,
    },
    {
      kind: "multi",
      key: "defend-tactic",
      label: "D3FEND tactic",
      icon: <ShieldIcon className={FILTER_ICON_CLASS} />,
      options: TACTIC_OPTIONS,
      value: tacticValue,
      onChange: setTactic,
    },
    {
      kind: "multi",
      key: "revertible",
      label: "Revertible",
      icon: <Undo2Icon className={FILTER_ICON_CLASS} />,
      options: REVERTIBLE_OPTIONS,
      value: revertibleValue,
      onChange: setRevertible,
    },
  ]
  const hasFilterChips =
    kindValue.length > 0 || tacticValue.length > 0 || revertibleValue.length > 0

  function confirmDelete(responseAction: ResponseActionRead) {
    deleteResponseAction.mutate(responseAction.id, {
      onSuccess: () => {
        toast({
          title: "Response action removed",
          description: responseAction.title,
        })
      },
      onError: (deleteError: ApiError) => {
        let description = deleteError.message
        if (deleteError.status === 409) {
          description =
            "Case tasks still use it. Detach it from those tasks first."
        }
        toast({
          title: "Could not remove response action",
          description,
          variant: "destructive",
        })
      },
      onSettled: () => setPendingDelete(null),
    })
  }

  const hasFilters =
    searchQuery.trim() !== "" || debouncedSearch.trim() !== "" || hasFilterChips

  let countLabel = `${responseActions.length} response actions`
  if (hasNextPage) {
    countLabel = `Showing ${responseActions.length}`
  } else if (responseActions.length === 1) {
    countLabel = "1 response action"
  }

  let content: ReactNode
  if (isLoading) {
    content = <CenteredSpinner />
  } else if (error) {
    content = <AlertNotification level="error" message={error.message} />
  } else if (responseActions.length === 0) {
    content = (
      <div className="flex min-h-0 flex-1 p-6">
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <ListChecksIcon className="size-5 text-muted-foreground/60" />
            </EmptyMedia>
            <EmptyTitle>
              {hasFilters
                ? "No response actions found"
                : "No response actions yet"}
            </EmptyTitle>
            <EmptyDescription>
              {hasFilters
                ? "No response actions match your criteria."
                : "Add workflows or actions here to run them from case tasks and comment commands."}
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      </div>
    )
  } else {
    content = (
      <ResponseActionsTable
        responseActions={responseActions}
        workspaceId={workspaceId}
        canManage={canManage}
        sort={sort}
        onSortChange={setSort}
        onDelete={setPendingDelete}
        onEdit={(responseAction) => setEditingId(responseAction.id)}
        hasNextPage={hasNextPage}
        isFetchingNextPage={isFetchingNextPage}
        onLoadMore={() => void fetchNextPage()}
      />
    )
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PageToolbar
        actions={
          !isLoading && !error && responseActions.length > 0 ? (
            <span className="text-xs text-muted-foreground">{countLabel}</span>
          ) : null
        }
      >
        <ListHeaderSearch
          aria-label="Search response actions"
          placeholder="Search response actions..."
          value={searchQuery}
          onChange={(event) => setSearchQuery(event.target.value)}
        />
      </PageToolbar>
      <PageFilterBar
        className="flex-nowrap items-start"
        trailing={
          <>
            <ListSortSelect
              value={sort}
              onChange={setSort}
              options={RESPONSE_ACTION_SORT_OPTIONS}
            />
            {hasFilters && <ClearFiltersButton onClick={clearFilters} />}
          </>
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Response action filters</legend>
          {kindValue.length > 0 && (
            <CaseMultiFilterChip
              label="Type"
              icon={<ShapesIcon className={FILTER_ICON_CLASS} />}
              noun="types"
              options={KIND_OPTIONS}
              value={kindValue}
              onChange={setKind}
              mode="include"
              onModeChange={noMode}
              allowExclude={false}
            />
          )}
          {tacticValue.length > 0 && (
            <CaseMultiFilterChip
              label="D3FEND tactic"
              icon={<ShieldIcon className={FILTER_ICON_CLASS} />}
              noun="tactics"
              options={TACTIC_OPTIONS}
              value={tacticValue}
              onChange={setTactic}
              mode="include"
              onModeChange={noMode}
              allowExclude={false}
            />
          )}
          {revertibleValue.length > 0 && (
            <CaseMultiFilterChip
              label="Revertible"
              icon={<Undo2Icon className={FILTER_ICON_CLASS} />}
              noun="options"
              options={REVERTIBLE_OPTIONS}
              value={revertibleValue}
              onChange={setRevertible}
              mode="include"
              onModeChange={noMode}
              allowExclude={false}
            />
          )}
          <CaseAddFilterMenu
            properties={filterProperties}
            showLabel={!hasFilterChips}
          />
        </fieldset>
      </PageFilterBar>
      <div className="flex min-h-0 flex-1 flex-col">{content}</div>

      <ResponseActionEditorDrawer
        responseAction={editing}
        canManage={canManage}
        onClose={() => setEditingId(null)}
      />

      <AlertDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => {
          if (!open) setPendingDelete(null)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Remove response action</AlertDialogTitle>
            <AlertDialogDescription>
              {pendingDelete?.title} will no longer be available to case tasks
              and comment commands. The {pendingDelete?.kind ?? "action"} itself
              is not deleted.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={deleteResponseAction.isPending}
              onClick={(event) => {
                event.preventDefault()
                if (pendingDelete) confirmDelete(pendingDelete)
              }}
            >
              Remove
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
