"use client"
import { useMemo } from "react"
import {
  type ApiError,
  type InvitationCreate,
  invitationsCreateInvitation,
  type WorkspaceAssignee,
  type WorkspaceMember,
  type WorkspaceRead,
  type WorkspacesCreateWorkspaceMembershipData,
  type WorkspacesCreateWorkspaceMembershipResponse,
  workspacesCreateWorkspaceMembership,
  workspacesDeleteWorkspaceMembership,
  workspacesGetWorkspace,
  workspacesListWorkspaceAssignees,
  workspacesListWorkspaceMembers,
} from "@/client"
import { retryHandler } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

/* ── SELECTORS ─────────────────────────────────────────────────────────── */

export function useWorkspaceDetails({ enabled = true } = {}) {
  const workspaceId = useWorkspaceId()
  const {
    data: workspace,
    isLoading: workspaceLoading,
    error: workspaceError,
  } = useQuery({
    queryKey: ["workspace", workspaceId],
    queryFn: () => workspacesGetWorkspace({ workspaceId }),
    select: (d: WorkspaceRead | undefined) => d,
    enabled: enabled && !!workspaceId,
    retry: retryHandler,
    staleTime: 5 * 60 * 1000,
    refetchOnWindowFocus: false,
  })

  return { workspace, workspaceLoading, workspaceError }
}

/* ── MUTATIONS ─────────────────────────────────────────────────────────── */

export function useWorkspaceMutations() {
  const workspaceId = useWorkspaceId()
  const qc = useQueryClient()

  const invalidateMembers = async () => {
    await Promise.all([
      qc.invalidateQueries({ queryKey: ["workspace", workspaceId] }),
      qc.invalidateQueries({
        queryKey: ["workspace", workspaceId, "members"],
      }),
      qc.invalidateQueries({
        queryKey: ["workspace", workspaceId, "assignees"],
      }),
    ])
  }

  // Callers render add/invite failures inline, so skip the global error toast.
  const { mutateAsync: addMember, isPending: addPending } = useMutation<
    WorkspacesCreateWorkspaceMembershipResponse,
    Error,
    WorkspacesCreateWorkspaceMembershipData
  >({
    mutationFn: workspacesCreateWorkspaceMembership,
    onSuccess: invalidateMembers,
    meta: { suppressErrorToast: true },
  })

  const { mutateAsync: inviteMember, isPending: invitePending } = useMutation({
    mutationFn: (params: InvitationCreate) =>
      invitationsCreateInvitation({ requestBody: params }),
    onSuccess: async () => {
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["org-members"] }),
        qc.invalidateQueries({ queryKey: ["org-invitations", "pending"] }),
      ])
    },
    meta: { suppressErrorToast: true },
  })

  const { mutateAsync: removeMember, isPending: removePending } = useMutation<
    unknown,
    Error,
    string
  >({
    mutationFn: (userId: string) =>
      workspacesDeleteWorkspaceMembership({
        workspaceId,
        userId,
      }),
    onSuccess: invalidateMembers,
  })

  return {
    addMember,
    addPending,
    inviteMember,
    invitePending,
    removeMember,
    removePending,
  }
}

export function useWorkspaceMembers(
  workspaceId: string,
  options: { enabled?: boolean } = {}
) {
  const enabled = options.enabled ?? true
  const {
    data: members,
    isLoading: membersLoading,
    error: membersError,
  } = useQuery<WorkspaceMember[], ApiError>({
    queryKey: ["workspace", workspaceId, "members"],
    queryFn: () => workspacesListWorkspaceMembers({ workspaceId }),
    enabled: enabled && !!workspaceId,
    staleTime: 5 * 60 * 1000,
    refetchOnWindowFocus: false,
  })

  return { members, membersLoading, membersError }
}

const WORKSPACE_ASSIGNEES_PAGE_SIZE = 200

async function listAllWorkspaceAssignees(
  workspaceId: string
): Promise<WorkspaceAssignee[]> {
  const assignees: WorkspaceAssignee[] = []
  let cursor: string | undefined
  const seenCursors = new Set<string>()

  while (true) {
    const page = await workspacesListWorkspaceAssignees({
      workspaceId,
      limit: WORKSPACE_ASSIGNEES_PAGE_SIZE,
      cursor,
    })
    assignees.push(...page.items)
    if (
      !page.has_more ||
      !page.next_cursor ||
      seenCursors.has(page.next_cursor)
    ) {
      break
    }
    seenCursors.add(page.next_cursor)
    cursor = page.next_cursor
  }

  return assignees
}

/**
 * List active users assignable to cases and tasks in a workspace, including
 * organization owners and admins without a direct workspace role.
 */
export function useWorkspaceAssignees(
  workspaceId: string,
  options: { enabled?: boolean } = {}
) {
  const enabled = options.enabled ?? true
  const {
    data: assignees,
    isLoading: assigneesLoading,
    error: assigneesError,
  } = useQuery<WorkspaceAssignee[], ApiError>({
    queryKey: ["workspace", workspaceId, "assignees"],
    queryFn: () => listAllWorkspaceAssignees(workspaceId),
    enabled: enabled && !!workspaceId,
    staleTime: 5 * 60 * 1000,
    refetchOnWindowFocus: false,
  })

  return { assignees, assigneesLoading, assigneesError }
}

/**
 * List users for assignee filters and name lookups: the union of workspace
 * members (including deactivated members who may still own historical cases)
 * and active workspace assignees (including org owners/admins), deduplicated
 * by user ID. Pickers for new assignments should use `useWorkspaceAssignees`.
 */
export function useWorkspaceAssigneeFilterOptions(
  workspaceId: string,
  options: { enabled?: boolean } = {}
) {
  const { assignees, assigneesLoading, assigneesError } = useWorkspaceAssignees(
    workspaceId,
    options
  )
  const { members, membersLoading, membersError } = useWorkspaceMembers(
    workspaceId,
    options
  )

  const filterAssignees = useMemo<WorkspaceAssignee[] | undefined>(() => {
    if (assignees === undefined && members === undefined) {
      return undefined
    }
    const byId = new Map<string, WorkspaceAssignee>()
    for (const assignee of assignees ?? []) {
      byId.set(assignee.user_id, assignee)
    }
    for (const member of members ?? []) {
      if (!byId.has(member.user_id)) {
        byId.set(member.user_id, {
          user_id: member.user_id,
          first_name: member.first_name ?? null,
          last_name: member.last_name ?? null,
          email: member.email,
        })
      }
    }
    return Array.from(byId.values()).sort((a, b) =>
      a.email.localeCompare(b.email, undefined, { sensitivity: "base" })
    )
  }, [assignees, members])

  return {
    assignees,
    filterAssignees,
    isLoading: assigneesLoading || membersLoading,
    error: assigneesError ?? membersError,
  }
}
