"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import {
  CaseSensitiveIcon,
  ClockPlusIcon,
  ListChecksIcon,
  PencilLineIcon,
  ShapesIcon,
  ShieldIcon,
  SquareFunctionIcon,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type {
  ApiError,
  D3FENDTactic,
  ResponseActionRead,
  ResponseActionSortBy,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CatalogHeader,
  type CatalogHeaderSelectFilter,
} from "@/components/catalog/catalog-header"
import {
  type ListSortFieldOption,
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  D3FEND_TACTICS,
  D3fendTechniqueBadges,
} from "@/components/response-actions/d3fend-techniques"
import { ResponseActionDetailsDialog } from "@/components/response-actions/response-action-details-dialog"
import { ResponseActionIcon } from "@/components/response-actions/response-action-icon"
import { ResponseActionIconDialog } from "@/components/response-actions/response-action-icon-dialog"
import { ResponseActionInputsDialog } from "@/components/response-actions/response-action-inputs-dialog"
import { ResponseActionTypeBadge } from "@/components/response-actions/response-action-type-badge"
import { RowTimestamps } from "@/components/timestamps"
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
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import {
  Item,
  ItemActions,
  ItemContent,
  ItemDescription,
  ItemMedia,
  ItemTitle,
} from "@/components/ui/item"
import { toast } from "@/components/ui/use-toast"
import { useDebounce } from "@/hooks/use-debounce"
import {
  useResponseActionMutations,
  useResponseActions,
} from "@/hooks/use-response-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

type KindFilter = "all" | "workflow" | "action"
type TacticFilter = "all" | D3FENDTactic

const RESPONSE_ACTION_SORT_OPTIONS: Array<
  ListSortFieldOption<ResponseActionSortBy>
> = [
  { value: "name", label: "Name", icon: CaseSensitiveIcon },
  { value: "created_at", label: "Created", icon: ClockPlusIcon },
  { value: "updated_at", label: "Updated", icon: PencilLineIcon },
]

const badgeClassName = "h-5 px-2 text-[10px] font-normal"

/** The response actions list: the workflows and actions tasks and comment commands may run. */
export function ResponseActionsDashboard() {
  const workspaceId = useWorkspaceId()
  const canManage = useScopeCheck("workflow:update") === true
  const [searchQuery, setSearchQuery] = useState("")
  const [debouncedSearch] = useDebounce(searchQuery, 300)
  const [kindFilter, setKindFilter] = useState<KindFilter>("all")
  const [tacticFilter, setTacticFilter] = useState<TacticFilter>("all")
  const [sort, setSort] = useState<ListSortValue<ResponseActionSortBy>>({
    field: "name",
    direction: "asc",
  })
  const [pendingDelete, setPendingDelete] = useState<ResponseActionRead | null>(
    null
  )
  const [editingIcon, setEditingIcon] = useState<ResponseActionRead | null>(
    null
  )
  const [editingDetails, setEditingDetails] =
    useState<ResponseActionRead | null>(null)
  const [editingInputs, setEditingInputs] = useState<ResponseActionRead | null>(
    null
  )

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
    d3fendTactic: tacticFilter === "all" ? undefined : tacticFilter,
    sortBy: sort.field,
    descending: sort.direction === "desc",
  })
  const { deleteResponseAction } = useResponseActionMutations(workspaceId)

  const selectFilters: CatalogHeaderSelectFilter[] = [
    {
      key: "kind",
      value: kindFilter,
      onValueChange: (value) => setKindFilter(value as KindFilter),
      placeholder: "Type",
      allValue: "all",
      options: [
        { value: "all", label: "All types", icon: ShapesIcon },
        { value: "workflow", label: "Workflows", icon: WorkflowIcon },
        { value: "action", label: "Actions", icon: SquareFunctionIcon },
      ],
      widthClassName: "w-[150px]",
    },
    {
      key: "d3fend-tactic",
      value: tacticFilter,
      onValueChange: (value) => setTacticFilter(value as TacticFilter),
      placeholder: "D3FEND tactic",
      allValue: "all",
      options: [
        { value: "all", label: "All tactics", icon: ShieldIcon },
        ...D3FEND_TACTICS.map((tactic) => ({ value: tactic, label: tactic })),
      ],
      widthClassName: "w-[150px]",
    },
  ]

  function confirmDelete(responseAction: ResponseActionRead) {
    deleteResponseAction.mutate(responseAction.id, {
      onSuccess: () => {
        toast({
          title: "Response action removed",
          description: responseAction.title,
        })
      },
      onError: (deleteError: ApiError) => {
        toast({
          title: "Could not remove response action",
          description:
            deleteError.status === 409
              ? "Case tasks still use it. Detach it from those tasks first."
              : deleteError.message,
          variant: "destructive",
        })
      },
      onSettled: () => setPendingDelete(null),
    })
  }

  if (isLoading) {
    return <CenteredSpinner />
  }
  if (error) {
    return <AlertNotification level="error" message={error.message} />
  }

  const hasFilters =
    debouncedSearch.trim() !== "" ||
    kindFilter !== "all" ||
    tacticFilter !== "all"

  let countLabel = "response actions"
  if (hasNextPage) {
    countLabel = "loaded"
  } else if (responseActions.length === 1) {
    countLabel = "response action"
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <CatalogHeader
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        searchPlaceholder="Search response actions..."
        selectFilters={selectFilters}
        displayCount={responseActions.length}
        countLabel={countLabel}
        actions={
          <ListSortSelect
            value={sort}
            onChange={setSort}
            options={RESPONSE_ACTION_SORT_OPTIONS}
          />
        }
      />
      <div className="no-scrollbar min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
        {responseActions.length === 0 ? (
          <div className="flex h-full p-6">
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
        ) : (
          <div className="w-full pb-10">
            {responseActions.map((responseAction) => (
              <ResponseActionRow
                key={responseAction.id}
                responseAction={responseAction}
                workspaceId={workspaceId}
                canManage={canManage}
                onDelete={setPendingDelete}
                onEditInputs={setEditingInputs}
                onEditIcon={setEditingIcon}
                onEditDetails={setEditingDetails}
              />
            ))}
            {hasNextPage ? (
              <div className="flex justify-center py-3">
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 text-xs"
                  disabled={isFetchingNextPage}
                  onClick={() => void fetchNextPage()}
                >
                  {isFetchingNextPage ? "Loading..." : "Load more"}
                </Button>
              </div>
            ) : null}
          </div>
        )}
      </div>

      {editingIcon ? (
        <ResponseActionIconDialog
          key={editingIcon.id}
          responseAction={editingIcon}
          onClose={() => setEditingIcon(null)}
        />
      ) : null}
      {editingDetails ? (
        <ResponseActionDetailsDialog
          key={editingDetails.id}
          responseAction={editingDetails}
          onClose={() => setEditingDetails(null)}
        />
      ) : null}
      {editingInputs ? (
        <ResponseActionInputsDialog
          key={editingInputs.id}
          responseAction={editingInputs}
          onClose={() => setEditingInputs(null)}
        />
      ) : null}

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
              and comment commands. The{" "}
              {pendingDelete?.kind === "workflow" ? "workflow" : "action"}{" "}
              itself is not deleted.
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

function ResponseActionRow({
  responseAction,
  workspaceId,
  canManage,
  onDelete,
  onEditInputs,
  onEditIcon,
  onEditDetails,
}: {
  responseAction: ResponseActionRead
  workspaceId: string
  canManage: boolean
  onDelete: (responseAction: ResponseActionRead) => void
  onEditInputs: (responseAction: ResponseActionRead) => void
  onEditIcon: (responseAction: ResponseActionRead) => void
  onEditDetails: (responseAction: ResponseActionRead) => void
}) {
  const isWorkflow = responseAction.kind === "workflow"
  const subtitle = isWorkflow
    ? (responseAction.workflow_alias ?? responseAction.description)
    : responseAction.action_name
  const taskCount = responseAction.task_count ?? 0
  const inUse = taskCount > 0

  return (
    <Item
      variant="default"
      size="sm"
      className="w-full flex-nowrap rounded-none border-0 border-b border-border/50 px-3 py-1.5 text-left transition-colors hover:bg-muted/50"
    >
      <ItemMedia className="translate-y-0 self-center">
        <ResponseActionIcon
          responseAction={responseAction}
          className="size-6 rounded border"
          iconClassName="size-3.5"
          fallback={
            <span className="flex size-6 items-center justify-center rounded border">
              <WorkflowIcon className="size-3.5 text-muted-foreground" />
            </span>
          }
        />
      </ItemMedia>
      <ItemContent className="min-w-0 gap-0">
        <ItemTitle className="flex w-full min-w-0 items-center gap-2 text-xs">
          <span className="truncate">{responseAction.title}</span>
        </ItemTitle>
        {subtitle ? (
          <ItemDescription
            className={
              isWorkflow && !responseAction.workflow_alias
                ? "truncate text-[11px]"
                : "truncate font-mono text-[11px]"
            }
          >
            {subtitle}
          </ItemDescription>
        ) : null}
      </ItemContent>
      <ItemActions className="ml-auto flex shrink-0 items-center gap-1.5 pl-3">
        {isWorkflow && responseAction.workflow_published === false ? (
          <Badge variant="outline" className={badgeClassName}>
            Not published
          </Badge>
        ) : null}
        {!isWorkflow && responseAction.available === false ? (
          <Badge variant="outline" className={badgeClassName}>
            Unavailable
          </Badge>
        ) : null}
        <D3fendTechniqueBadges
          techniques={responseAction.d3fend_techniques ?? []}
        />
        <ResponseActionTypeBadge responseAction={responseAction} />
        <Badge variant="secondary" className={badgeClassName}>
          {taskCount} {taskCount === 1 ? "task" : "tasks"}
        </Badge>
        <RowTimestamps
          createdAt={responseAction.created_at}
          updatedAt={responseAction.updated_at}
        />
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" className="size-8 p-0">
              <span className="sr-only">Open menu</span>
              <DotsHorizontalIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            {isWorkflow && responseAction.workflow_id ? (
              <DropdownMenuItem asChild>
                <Link
                  href={`/workspaces/${workspaceId}/workflows/${responseAction.workflow_id}`}
                >
                  Open workflow
                </Link>
              </DropdownMenuItem>
            ) : null}
            {canManage ? (
              <DropdownMenuItem onSelect={() => onEditDetails(responseAction)}>
                Edit details
              </DropdownMenuItem>
            ) : null}
            {canManage && isWorkflow ? (
              <DropdownMenuItem onSelect={() => onEditIcon(responseAction)}>
                Edit icon
              </DropdownMenuItem>
            ) : null}
            {canManage ? (
              <DropdownMenuItem onSelect={() => onEditInputs(responseAction)}>
                Edit inputs
              </DropdownMenuItem>
            ) : null}
            {canManage ? (
              <DropdownMenuItem
                disabled={inUse}
                className="text-destructive focus:text-destructive"
                onSelect={() => onDelete(responseAction)}
              >
                {inUse ? "Remove (in use by tasks)" : "Remove"}
              </DropdownMenuItem>
            ) : null}
          </DropdownMenuContent>
        </DropdownMenu>
      </ItemActions>
    </Item>
  )
}
