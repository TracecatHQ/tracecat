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
import { useState } from "react"
import type {
  ApiError,
  DefendTactic,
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
  DEFEND_TACTIC_ICONS,
  DEFEND_TACTICS,
} from "@/components/response-actions/defend-techniques"
import { ResponseActionAgentDialog } from "@/components/response-actions/response-action-agent-dialog"
import {
  ResponseActionCallDialog,
  type ResponseActionCallKind,
} from "@/components/response-actions/response-action-call-dialog"
import { ResponseActionDetailsDialog } from "@/components/response-actions/response-action-details-dialog"
import { ResponseActionIconDialog } from "@/components/response-actions/response-action-icon-dialog"
import { ResponseActionInputsDialog } from "@/components/response-actions/response-action-inputs-dialog"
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
import { useDebounce } from "@/hooks/use-debounce"
import {
  useResponseActionMutations,
  useResponseActions,
} from "@/hooks/use-response-actions"
import { useWorkspaceId } from "@/providers/workspace-id"

type KindFilter = "all" | "workflow" | "action" | "agent"
type TacticFilter = "all" | DefendTactic
type RevertibleFilter = "all" | "true" | "false"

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
  const [editingIcon, setEditingIcon] = useState<ResponseActionRead | null>(
    null
  )
  const [editingDetails, setEditingDetails] =
    useState<ResponseActionRead | null>(null)
  const [editingCall, setEditingCall] = useState<{
    responseAction: ResponseActionRead
    kind: ResponseActionCallKind
  } | null>(null)
  const [editingInputs, setEditingInputs] = useState<ResponseActionRead | null>(
    null
  )
  const [editingAgent, setEditingAgent] = useState<ResponseActionRead | null>(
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
    defendTactic: tacticFilter === "all" ? undefined : tacticFilter,
    revertible:
      revertibleFilter === "all" ? undefined : revertibleFilter === "true",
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
        { value: "agent", label: "Agents", icon: MousePointerClickIcon },
      ],
      widthClassName: "w-[150px]",
    },
    {
      key: "defend-tactic",
      value: tacticFilter,
      onValueChange: (value) => setTacticFilter(value as TacticFilter),
      placeholder: "D3FEND tactic",
      allValue: "all",
      options: [
        { value: "all", label: "All tactics", icon: ShieldIcon },
        ...DEFEND_TACTICS.map((tactic) => ({
          value: tactic,
          label: tactic,
          icon: DEFEND_TACTIC_ICONS[tactic],
        })),
      ],
      widthClassName: "w-[150px]",
    },
    {
      key: "revertible",
      value: revertibleFilter,
      onValueChange: (value) => setRevertibleFilter(value as RevertibleFilter),
      placeholder: "Revertible",
      allValue: "all",
      options: [
        { value: "all", label: "All", icon: Undo2Icon },
        { value: "true", label: "Revertible", icon: CheckIcon },
        { value: "false", label: "Not revertible", icon: XIcon },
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

  if (isLoading) {
    return <CenteredSpinner />
  }
  if (error) {
    return <AlertNotification level="error" message={error.message} />
  }

  const hasFilters =
    debouncedSearch.trim() !== "" ||
    kindFilter !== "all" ||
    tacticFilter !== "all" ||
    revertibleFilter !== "all"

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
      {responseActions.length === 0 ? (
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
      ) : (
        <div className="flex min-h-0 flex-1 flex-col">
          <ResponseActionsTable
            responseActions={responseActions}
            workspaceId={workspaceId}
            canManage={canManage}
            sort={sort}
            onSortChange={setSort}
            onDelete={setPendingDelete}
            onEditInputs={setEditingInputs}
            onEditAgent={setEditingAgent}
            onEditCall={(responseAction, kind) =>
              setEditingCall({ responseAction, kind })
            }
            onEditIcon={setEditingIcon}
            onEditDetails={setEditingDetails}
            hasNextPage={hasNextPage}
            isFetchingNextPage={isFetchingNextPage}
            onLoadMore={() => void fetchNextPage()}
          />
        </div>
      )}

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
      {editingCall ? (
        <ResponseActionCallDialog
          key={`${editingCall.responseAction.id}:${editingCall.kind}`}
          responseAction={editingCall.responseAction}
          kind={editingCall.kind}
          onClose={() => setEditingCall(null)}
        />
      ) : null}
      {editingAgent ? (
        <ResponseActionAgentDialog
          key={editingAgent.id}
          responseAction={editingAgent}
          onClose={() => setEditingAgent(null)}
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
