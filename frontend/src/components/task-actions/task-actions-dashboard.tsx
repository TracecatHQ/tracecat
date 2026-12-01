"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import {
  CaseSensitiveIcon,
  ClockPlusIcon,
  ListChecksIcon,
  PencilLineIcon,
  ShapesIcon,
  SquareFunctionIcon,
  WorkflowIcon,
} from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type { ApiError, TaskActionRead, TaskActionSortBy } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CatalogHeader,
  type CatalogHeaderSelectFilter,
} from "@/components/catalog/catalog-header"
import { getIcon } from "@/components/icons"
import {
  type ListSortFieldOption,
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { TaskActionInputsDialog } from "@/components/task-actions/task-action-inputs-dialog"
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
  useTaskActionMutations,
  useTaskActions,
} from "@/hooks/use-task-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

type KindFilter = "all" | "workflow" | "action"

const TASK_ACTION_SORT_OPTIONS: Array<ListSortFieldOption<TaskActionSortBy>> = [
  { value: "name", label: "Name", icon: CaseSensitiveIcon },
  { value: "created_at", label: "Created", icon: ClockPlusIcon },
  { value: "updated_at", label: "Updated", icon: PencilLineIcon },
]

const ACTION_TYPE_LABELS: Record<string, string> = {
  udf: "Python UDF",
  template: "YAML template",
}

const badgeClassName = "h-5 px-2 text-[10px] font-normal"

/** The task actions list: the workflows and actions tasks and comment commands may run. */
export function TaskActionsDashboard() {
  const workspaceId = useWorkspaceId()
  const canManage = useScopeCheck("workflow:update") === true
  const [searchQuery, setSearchQuery] = useState("")
  const [debouncedSearch] = useDebounce(searchQuery, 300)
  const [kindFilter, setKindFilter] = useState<KindFilter>("all")
  const [sort, setSort] = useState<ListSortValue<TaskActionSortBy>>({
    field: "name",
    direction: "asc",
  })
  const [pendingDelete, setPendingDelete] = useState<TaskActionRead | null>(
    null
  )
  const [editingInputs, setEditingInputs] = useState<TaskActionRead | null>(
    null
  )

  const {
    taskActions,
    isLoading,
    error,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useTaskActions(workspaceId, {
    search: debouncedSearch.trim(),
    kind: kindFilter === "all" ? undefined : kindFilter,
    sortBy: sort.field,
    descending: sort.direction === "desc",
  })
  const { deleteTaskAction } = useTaskActionMutations(workspaceId)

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
  ]

  function confirmDelete(taskAction: TaskActionRead) {
    deleteTaskAction.mutate(taskAction.id, {
      onSuccess: () => {
        toast({ title: "Task action removed", description: taskAction.title })
      },
      onError: (deleteError: ApiError) => {
        toast({
          title: "Could not remove task action",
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

  const hasFilters = debouncedSearch.trim() !== "" || kindFilter !== "all"

  return (
    <div className="flex h-full min-h-0 flex-col">
      <CatalogHeader
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        searchPlaceholder="Search task actions..."
        selectFilters={selectFilters}
        displayCount={taskActions.length}
        countLabel={hasNextPage ? "loaded" : "task actions"}
        actions={
          <ListSortSelect
            value={sort}
            onChange={setSort}
            options={TASK_ACTION_SORT_OPTIONS}
          />
        }
      />
      <div className="no-scrollbar min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
        {taskActions.length === 0 ? (
          <div className="flex h-full p-6">
            <Empty>
              <EmptyHeader>
                <EmptyMedia variant="icon">
                  <ListChecksIcon className="size-5 text-muted-foreground/60" />
                </EmptyMedia>
                <EmptyTitle>
                  {hasFilters ? "No task actions found" : "No task actions yet"}
                </EmptyTitle>
                <EmptyDescription>
                  {hasFilters
                    ? "No task actions match your criteria."
                    : "Add workflows or actions here to run them from case tasks and comment commands."}
                </EmptyDescription>
              </EmptyHeader>
            </Empty>
          </div>
        ) : (
          <div className="w-full pb-10">
            {taskActions.map((taskAction) => (
              <TaskActionRow
                key={taskAction.id}
                taskAction={taskAction}
                workspaceId={workspaceId}
                canManage={canManage}
                onDelete={setPendingDelete}
                onEditInputs={setEditingInputs}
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

      {editingInputs ? (
        <TaskActionInputsDialog
          key={editingInputs.id}
          taskAction={editingInputs}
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
            <AlertDialogTitle>Remove task action</AlertDialogTitle>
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
              disabled={deleteTaskAction.isPending}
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

function TaskActionRow({
  taskAction,
  workspaceId,
  canManage,
  onDelete,
  onEditInputs,
}: {
  taskAction: TaskActionRead
  workspaceId: string
  canManage: boolean
  onDelete: (taskAction: TaskActionRead) => void
  onEditInputs: (taskAction: TaskActionRead) => void
}) {
  const isWorkflow = taskAction.kind === "workflow"
  const subtitle = isWorkflow
    ? (taskAction.workflow_alias ?? taskAction.description)
    : taskAction.action_name
  const taskCount = taskAction.task_count ?? 0
  const inUse = taskCount > 0
  let typeLabel = "Workflow"
  if (!isWorkflow) {
    typeLabel = ACTION_TYPE_LABELS[taskAction.action_type ?? ""] ?? "Action"
  }

  return (
    <Item
      variant="default"
      size="sm"
      className="w-full flex-nowrap rounded-none border-0 border-b border-border/50 px-3 py-1.5 text-left transition-colors hover:bg-muted/50"
    >
      <ItemMedia className="translate-y-0 self-center">
        {isWorkflow ? (
          <span className="flex size-6 items-center justify-center rounded border">
            <WorkflowIcon className="size-3.5 text-muted-foreground" />
          </span>
        ) : (
          getIcon(taskAction.action_name ?? "", {
            className: "size-6 rounded border",
          })
        )}
      </ItemMedia>
      <ItemContent className="min-w-0 gap-0">
        <ItemTitle className="flex w-full min-w-0 items-center gap-2 text-xs">
          <span className="truncate">{taskAction.title}</span>
        </ItemTitle>
        {subtitle ? (
          <ItemDescription
            className={
              isWorkflow && !taskAction.workflow_alias
                ? "truncate text-[11px]"
                : "truncate font-mono text-[11px]"
            }
          >
            {subtitle}
          </ItemDescription>
        ) : null}
      </ItemContent>
      <ItemActions className="ml-auto flex shrink-0 items-center gap-1.5 pl-3">
        {isWorkflow && taskAction.workflow_published === false ? (
          <Badge variant="outline" className={badgeClassName}>
            Not published
          </Badge>
        ) : null}
        {!isWorkflow && taskAction.available === false ? (
          <Badge variant="outline" className={badgeClassName}>
            Unavailable
          </Badge>
        ) : null}
        <Badge variant="secondary" className={badgeClassName}>
          {typeLabel}
        </Badge>
        <Badge variant="secondary" className={badgeClassName}>
          {taskCount} {taskCount === 1 ? "task" : "tasks"}
        </Badge>
        <RowTimestamps
          createdAt={taskAction.created_at}
          updatedAt={taskAction.updated_at}
        />
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" className="size-8 p-0">
              <span className="sr-only">Open menu</span>
              <DotsHorizontalIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            {isWorkflow && taskAction.workflow_id ? (
              <DropdownMenuItem asChild>
                <Link
                  href={`/workspaces/${workspaceId}/workflows/${taskAction.workflow_id}`}
                >
                  Open workflow
                </Link>
              </DropdownMenuItem>
            ) : null}
            {canManage && !isWorkflow ? (
              <DropdownMenuItem onSelect={() => onEditInputs(taskAction)}>
                Edit action inputs
              </DropdownMenuItem>
            ) : null}
            {canManage ? (
              <DropdownMenuItem
                disabled={inUse}
                className="text-destructive focus:text-destructive"
                onSelect={() => onDelete(taskAction)}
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
