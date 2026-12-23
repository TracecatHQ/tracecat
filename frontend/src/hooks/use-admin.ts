"use client"

import { useEffect, useMemo, useState } from "react"
import {
  type AdminCreateOrganizationDomainResponse,
  type AdminCreateOrganizationInvitationResponse,
  type AdminCreateOrganizationResponse,
  type AdminCreateTierResponse,
  type AdminCreateUserResponse,
  type AdminListOrganizationDomainsResponse,
  type AdminListOrganizationInvitationsResponse,
  type AdminListOrganizationsResponse,
  type AdminListTiersResponse,
  type AdminListUsersResponse,
  type AdminOrgInvitationCreate,
  type AdminRegistryGetRegistryStatusResponse,
  type AdminRegistryListRegistryVersionsResponse,
  type AdminResendOrganizationInvitationResponse,
  type AdminTestAuditWebhookData,
  type AdminUserCreate,
  type AdminUserRead,
  type AgentCatalogListResponse,
  type AgentCatalogRead,
  type AuditWebhookTestResult,
  adminBuildGetBuildInfo,
  adminCheckIpAllowlist,
  adminCreateOrganization,
  adminCreateOrganizationDomain,
  adminCreateOrganizationInvitation,
  adminCreateTier,
  adminCreateUser,
  adminDeleteOrganization,
  adminDeleteOrganizationDomain,
  adminDeleteTier,
  adminDeleteUser,
  adminDemoteFromSuperuser,
  adminGetAuditSettings,
  adminGetOrganization,
  adminGetOrganizationInvitationToken,
  adminGetOrgTier,
  adminGetRegistrySettings,
  adminGetSecuritySettings,
  adminGetTier,
  adminListOrganizationDomains,
  adminListOrganizationInvitations,
  adminListOrganizations,
  adminListOrgRepositories,
  adminListOrgRepositoryVersions,
  adminListOrgTiers,
  adminListTiers,
  adminListUsers,
  adminPromoteOrgRepositoryVersion,
  adminPromoteToSuperuser,
  adminRegistryDeleteRegistryVersion,
  adminRegistryGetRegistryStatus,
  adminRegistryListRegistryVersions,
  adminRegistryPromoteRegistryVersion,
  adminRegistryStartRegistryArtifactsBackfill,
  adminRegistrySyncAllRepositories,
  adminRegistrySyncRepository,
  adminResendOrganizationInvitation,
  adminResetUserMfa,
  adminRevealAuditCustomPayload,
  adminRevokeOrganizationInvitation,
  adminSlackAppDeleteSlackApp,
  adminSlackAppGetSlackApp,
  adminSlackAppMarkSlackAppSetupSteps,
  adminSlackAppSaveSlackApp,
  adminSyncOrgRepository,
  adminTestAuditWebhook,
  adminUpdateAuditSettings,
  adminUpdateOrganization,
  adminUpdateOrganizationDomain,
  adminUpdateOrgTier,
  adminUpdateRegistrySettings,
  adminUpdateSecuritySettings,
  adminUpdateTier,
  type IPAllowlistCheckRequest,
  type IPAllowlistCheckResult,
  OpenAPI,
  type OrganizationTierRead,
  type OrganizationTierUpdate,
  type OrgCreate,
  type OrgDomainCreate,
  type tracecat_ee__admin__organizations__schemas__OrgDomainRead as OrgDomainRead,
  type OrgDomainUpdate,
  type tracecat_ee__admin__organizations__schemas__OrgRead as OrgRead,
  type OrgUpdate,
  type PlatformAuditSettingsRead,
  type PlatformAuditSettingsUpdate,
  type PlatformBuildInfo,
  type PlatformRegistrySettingsUpdate,
  type PlatformSecuritySettingsRead,
  type PlatformSecuritySettingsUpdate,
  type RegistryArtifactsBackfillStartRequest,
  type RegistryArtifactsBackfillStartResponse,
  type SlackPlatformAppRead,
  type SlackPlatformAppSetupStepsUpdate,
  type SlackPlatformAppUpdate,
  type TierCreate,
  type TierRead,
  type TierUpdate,
} from "@/client"
import { request as apiRequest } from "@/client/core/request"
import { toast } from "@/components/ui/use-toast"
import {
  getAuditWebhookTestDescription,
  getAuditWebhookTestTitle,
} from "@/lib/audit-webhook-test"
import {
  getApiErrorDetail,
  getErrorStatus,
  retryHandler,
  type TracecatApiError,
} from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

export interface AdminPlatformCatalogEntry {
  id: string
  model_provider: string
  model_name: string
  model_id: string
  display_name: string
  metadata?: Record<string, unknown> | null
}

export interface AdminPlatformCatalogRead {
  models: AdminPlatformCatalogEntry[]
}

function adminListPlatformCatalog({
  cursor,
  limit,
}: {
  cursor?: string
  limit?: number
} = {}) {
  return apiRequest<AgentCatalogListResponse>(OpenAPI, {
    method: "GET",
    url: "/admin/agent/catalog",
    query: {
      cursor,
      limit,
    },
    errors: {
      422: "Validation Error",
    },
  })
}

/* ── ORGANIZATIONS ─────────────────────────────────────────────────────────── */

const ADMIN_ORG_INVITATIONS_PAGE_SIZE = 20

interface AdminOrgInvitationsPaginationState {
  cursor: string | null
  reverse: boolean
  page: number
}

const DEFAULT_ADMIN_ORG_INVITATIONS_PAGINATION: AdminOrgInvitationsPaginationState =
  {
    cursor: null,
    reverse: false,
    page: 0,
  }

export function useAdminOrganizations({
  enabled = true,
}: {
  enabled?: boolean
} = {}) {
  const queryClient = useQueryClient()

  const {
    data: organizations,
    isLoading,
    error,
  } = useQuery<AdminListOrganizationsResponse>({
    queryKey: ["admin", "organizations"],
    queryFn: adminListOrganizations,
    enabled,
  })

  const { mutateAsync: createOrganization, isPending: createPending } =
    useMutation<AdminCreateOrganizationResponse, Error, OrgCreate>({
      mutationFn: (data) => adminCreateOrganization({ requestBody: data }),
      onSuccess: () =>
        queryClient.invalidateQueries({ queryKey: ["admin", "organizations"] }),
    })

  const { mutateAsync: updateOrganization, isPending: updatePending } =
    useMutation<OrgRead, Error, { orgId: string; data: OrgUpdate }>({
      mutationFn: ({ orgId, data }) =>
        adminUpdateOrganization({ orgId, requestBody: data }),
      onSuccess: () =>
        queryClient.invalidateQueries({ queryKey: ["admin", "organizations"] }),
    })

  const { mutateAsync: deleteOrganization, isPending: deletePending } =
    useMutation<void, Error, { orgId: string; confirmation: string }>({
      mutationFn: ({ orgId, confirmation }) =>
        adminDeleteOrganization({
          orgId,
          confirm: confirmation,
        }),
      onSuccess: () =>
        queryClient.invalidateQueries({ queryKey: ["admin", "organizations"] }),
    })

  return {
    organizations,
    isLoading,
    error,
    createOrganization,
    createPending,
    updateOrganization,
    updatePending,
    deleteOrganization,
    deletePending,
  }
}

export function useAdminOrganization(orgId: string, enabled = true) {
  const queryClient = useQueryClient()

  const {
    data: organization,
    isLoading,
    error,
  } = useQuery<OrgRead>({
    queryKey: ["admin", "organizations", orgId],
    queryFn: () => adminGetOrganization({ orgId }),
    enabled: enabled && !!orgId,
  })

  const { mutateAsync: updateOrganization, isPending: updatePending } =
    useMutation<OrgRead, Error, OrgUpdate>({
      mutationFn: (data) =>
        adminUpdateOrganization({ orgId, requestBody: data }),
      onSuccess: () => {
        queryClient.invalidateQueries({
          queryKey: ["admin", "organizations", orgId],
        })
        queryClient.invalidateQueries({ queryKey: ["admin", "organizations"] })
      },
    })

  return {
    organization,
    isLoading,
    error,
    updateOrganization,
    updatePending,
  }
}

export function useAdminOrgDomains(orgId: string) {
  const queryClient = useQueryClient()

  const {
    data: domains,
    isLoading,
    error,
  } = useQuery<AdminListOrganizationDomainsResponse>({
    queryKey: ["admin", "organizations", orgId, "domains"],
    queryFn: () => adminListOrganizationDomains({ orgId }),
    enabled: !!orgId,
  })

  const { mutateAsync: createDomain, isPending: createPending } = useMutation<
    AdminCreateOrganizationDomainResponse,
    Error,
    OrgDomainCreate
  >({
    mutationFn: (data) =>
      adminCreateOrganizationDomain({ orgId, requestBody: data }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["admin", "organizations", orgId, "domains"],
      })
    },
  })

  const { mutateAsync: updateDomain, isPending: updatePending } = useMutation<
    OrgDomainRead,
    Error,
    { domainId: string; data: OrgDomainUpdate }
  >({
    mutationFn: ({ domainId, data }) =>
      adminUpdateOrganizationDomain({ orgId, domainId, requestBody: data }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["admin", "organizations", orgId, "domains"],
      })
    },
  })

  const { mutateAsync: deleteDomain, isPending: deletePending } = useMutation<
    void,
    Error,
    string
  >({
    mutationFn: (domainId) =>
      adminDeleteOrganizationDomain({ orgId, domainId }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["admin", "organizations", orgId, "domains"],
      })
    },
  })

  return {
    domains,
    isLoading,
    error,
    createDomain,
    createPending,
    updateDomain,
    updatePending,
    deleteDomain,
    deletePending,
  }
}

/** Fetch and mutate platform-created organization invitations. */
export function useAdminOrgInvitations(orgId: string, enabled = true) {
  const [pollUntil, setPollUntil] = useState(0)
  const queryClient = useQueryClient()
  const [pagination, setPagination] =
    useState<AdminOrgInvitationsPaginationState>(
      DEFAULT_ADMIN_ORG_INVITATIONS_PAGINATION
    )
  const queryKey = ["admin", "organizations", orgId, "invitations"]

  useEffect(() => {
    setPagination(DEFAULT_ADMIN_ORG_INVITATIONS_PAGINATION)
    setPollUntil(0)
  }, [orgId])

  const {
    data: invitationsPage,
    isLoading,
    error,
  } = useQuery<AdminListOrganizationInvitationsResponse>({
    queryKey: [...queryKey, pagination.cursor, pagination.reverse],
    queryFn: () =>
      adminListOrganizationInvitations({
        orgId,
        limit: ADMIN_ORG_INVITATIONS_PAGE_SIZE,
        cursor: pagination.cursor,
        reverse: pagination.reverse,
      }),
    enabled: enabled && !!orgId,
    // Delivery is asynchronous; stop after 60 seconds, the resend cooldown, even if SMTP never succeeds.
    refetchInterval: () => (enabled && Date.now() < pollUntil ? 2_000 : false),
  })

  const { mutateAsync: createInvitation, isPending: createPending } =
    useMutation<
      AdminCreateOrganizationInvitationResponse,
      Error,
      AdminOrgInvitationCreate
    >({
      mutationFn: (data) =>
        adminCreateOrganizationInvitation({ orgId, requestBody: data }),
      onSuccess: () => {
        setPagination(DEFAULT_ADMIN_ORG_INVITATIONS_PAGINATION)
        setPollUntil(Date.now() + 60_000)
        queryClient.invalidateQueries({ queryKey })
      },
    })

  const { mutateAsync: getInvitationToken } = useMutation<
    { token: string },
    Error,
    string
  >({
    mutationFn: (invitationId) =>
      adminGetOrganizationInvitationToken({ orgId, invitationId }),
  })

  const { mutateAsync: revokeInvitation, isPending: revokePending } =
    useMutation<void, Error, string>({
      mutationFn: (invitationId) =>
        adminRevokeOrganizationInvitation({ orgId, invitationId }),
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey })
      },
    })

  const { mutateAsync: resendInvitation, isPending: resendPending } =
    useMutation<AdminResendOrganizationInvitationResponse, Error, string>({
      mutationFn: (invitationId) =>
        adminResendOrganizationInvitation({ orgId, invitationId }),
      onSuccess: () => {
        setPollUntil(Date.now() + 60_000)
        queryClient.invalidateQueries({ queryKey })
      },
      // Callers toast on the awaited result, including the 409 cooldown.
      meta: { suppressErrorToast: true },
    })

  function goToNextPage() {
    if (!invitationsPage?.next_cursor) return
    setPagination((previous) => ({
      cursor: invitationsPage.next_cursor ?? null,
      reverse: false,
      page: previous.page + 1,
    }))
  }

  function goToPreviousPage() {
    if (!invitationsPage?.prev_cursor) return
    setPagination((previous) => ({
      cursor: invitationsPage.prev_cursor ?? null,
      reverse: true,
      page: Math.max(previous.page - 1, 0),
    }))
  }

  return {
    invitations: invitationsPage?.items ?? [],
    isLoading,
    error,
    createInvitation,
    createPending,
    getInvitationToken,
    revokeInvitation,
    revokePending,
    resendInvitation,
    resendPending,
    goToNextPage,
    goToPreviousPage,
    hasNextPage: invitationsPage?.has_more ?? false,
    hasPreviousPage: invitationsPage?.has_previous ?? false,
    currentPage: pagination.page,
  }
}

/* ── USERS ─────────────────────────────────────────────────────────────────── */

export function useAdminUsers() {
  const queryClient = useQueryClient()

  const {
    data: users,
    isLoading,
    error,
  } = useQuery<AdminListUsersResponse>({
    queryKey: ["admin", "users"],
    queryFn: adminListUsers,
  })

  const { mutateAsync: createUser, isPending: createPending } = useMutation<
    AdminCreateUserResponse,
    Error,
    AdminUserCreate
  >({
    mutationFn: (data) => adminCreateUser({ requestBody: data }),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["admin", "users"] }),
  })

  const { mutateAsync: promoteToSuperuser, isPending: promotePending } =
    useMutation<AdminUserRead, Error, string>({
      mutationFn: (userId) => adminPromoteToSuperuser({ userId }),
      onSuccess: () =>
        queryClient.invalidateQueries({ queryKey: ["admin", "users"] }),
    })

  const { mutateAsync: demoteFromSuperuser, isPending: demotePending } =
    useMutation<AdminUserRead, Error, string>({
      mutationFn: (userId) => adminDemoteFromSuperuser({ userId }),
      onSuccess: () =>
        queryClient.invalidateQueries({ queryKey: ["admin", "users"] }),
    })

  const { mutateAsync: deleteUser, isPending: deletePending } = useMutation<
    void,
    Error,
    string
  >({
    mutationFn: async (userId) => {
      await adminDeleteUser({ userId })
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "users"] })
      queryClient.invalidateQueries({ queryKey: ["sessions"] })
    },
  })

  const { mutateAsync: resetUserMfa, isPending: resetMfaPending } = useMutation<
    void,
    Error,
    string
  >({
    mutationFn: async (userId) => {
      await adminResetUserMfa({ userId })
    },
  })

  return {
    users,
    isLoading,
    error,
    resetUserMfa,
    resetMfaPending,
    createUser,
    createPending,
    promoteToSuperuser,
    promotePending,
    demoteFromSuperuser,
    demotePending,
    deleteUser,
    deletePending,
  }
}

/* ── TIERS ─────────────────────────────────────────────────────────────────── */

export function useAdminTiers(includeInactive = true, enabled = true) {
  const queryClient = useQueryClient()

  const {
    data: tiers,
    isLoading,
    error,
  } = useQuery<AdminListTiersResponse>({
    queryKey: ["admin", "tiers", { includeInactive }],
    queryFn: () => adminListTiers({ includeInactive }),
    enabled,
  })

  const { mutateAsync: createTier, isPending: createPending } = useMutation<
    AdminCreateTierResponse,
    Error,
    TierCreate
  >({
    mutationFn: (data) => adminCreateTier({ requestBody: data }),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["admin", "tiers"] }),
  })

  const { mutateAsync: updateTier, isPending: updatePending } = useMutation<
    TierRead,
    Error,
    { tierId: string; data: TierUpdate }
  >({
    mutationFn: ({ tierId, data }) =>
      adminUpdateTier({ tierId, requestBody: data }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "tiers"] })
      queryClient.invalidateQueries({
        queryKey: ["admin", "organizations", "tiers"],
      })
    },
  })

  const { mutateAsync: deleteTier, isPending: deletePending } = useMutation<
    void,
    Error,
    string
  >({
    mutationFn: (tierId) => adminDeleteTier({ tierId }),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["admin", "tiers"] }),
  })

  return {
    tiers,
    isLoading,
    error,
    createTier,
    createPending,
    updateTier,
    updatePending,
    deleteTier,
    deletePending,
  }
}

export function useAdminTier(tierId: string, enabled = true) {
  const queryClient = useQueryClient()

  const {
    data: tier,
    isLoading,
    error,
  } = useQuery<TierRead>({
    queryKey: ["admin", "tiers", tierId],
    queryFn: () => adminGetTier({ tierId }),
    enabled: enabled && !!tierId,
  })

  const { mutateAsync: updateTier, isPending: updatePending } = useMutation<
    TierRead,
    Error,
    TierUpdate
  >({
    mutationFn: (data) => adminUpdateTier({ tierId, requestBody: data }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "tiers", tierId] })
      queryClient.invalidateQueries({ queryKey: ["admin", "tiers"] })
      queryClient.invalidateQueries({
        queryKey: ["admin", "organizations", "tiers"],
      })
    },
  })

  return {
    tier,
    isLoading,
    error,
    updateTier,
    updatePending,
  }
}

/* ── ORG TIER ASSIGNMENT ───────────────────────────────────────────────────── */

export function useAdminOrgTier(orgId: string, enabled = true) {
  const queryClient = useQueryClient()

  const {
    data: orgTier,
    isLoading,
    error,
  } = useQuery<OrganizationTierRead | null>({
    queryKey: ["admin", "organizations", orgId, "tier"],
    queryFn: async () => {
      try {
        return await adminGetOrgTier({ orgId })
      } catch (err) {
        if (getErrorStatus(err) === 404) {
          return null
        }
        throw err
      }
    },
    enabled: enabled && !!orgId,
  })

  const { mutateAsync: updateOrgTier, isPending: updatePending } = useMutation({
    mutationFn: (data: OrganizationTierUpdate) =>
      adminUpdateOrgTier({ orgId, requestBody: data }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["admin", "organizations", orgId, "tier"],
      })
      queryClient.invalidateQueries({
        queryKey: ["admin", "organizations", "tiers"],
      })
      queryClient.invalidateQueries({ queryKey: ["admin", "organizations"] })
    },
  })

  return {
    orgTier,
    isLoading,
    error,
    updateOrgTier,
    updatePending,
  }
}

export function useAdminOrgTiers(orgIds?: string[], enabled = true) {
  const fetchAll = orgIds === undefined
  const {
    data: orgTiers,
    isLoading,
    error,
  } = useQuery<OrganizationTierRead[]>({
    queryKey: fetchAll
      ? ["admin", "organizations", "tiers", "all"]
      : ["admin", "organizations", "tiers", orgIds],
    queryFn: () =>
      fetchAll ? adminListOrgTiers({}) : adminListOrgTiers({ orgIds }),
    enabled: enabled && (fetchAll || orgIds.length > 0),
  })

  const orgTiersByOrgId = useMemo(() => {
    const entries = orgTiers ?? []
    return new Map(entries.map((orgTier) => [orgTier.organization_id, orgTier]))
  }, [orgTiers])

  return {
    orgTiers: orgTiers ?? [],
    orgTiersByOrgId,
    isLoading,
    error,
  }
}

/* ── ORG REGISTRY ──────────────────────────────────────────────────────────── */

export function useAdminOrgRegistry(orgId: string) {
  const queryClient = useQueryClient()

  const {
    data: repositories,
    isLoading,
    error,
  } = useQuery({
    queryKey: ["admin", "organizations", orgId, "registry"],
    queryFn: () => adminListOrgRepositories({ orgId }),
    enabled: !!orgId,
  })

  const { mutateAsync: syncRepository, isPending: syncPending } = useMutation({
    mutationFn: ({
      repositoryId,
      force,
    }: {
      repositoryId: string
      force?: boolean
    }) =>
      adminSyncOrgRepository({
        orgId,
        repositoryId,
        requestBody: { force: force ?? false },
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["admin", "organizations", orgId, "registry"],
      })
    },
  })

  const { mutateAsync: promoteVersion, isPending: promotePending } =
    useMutation({
      mutationFn: ({
        repositoryId,
        versionId,
      }: {
        repositoryId: string
        versionId: string
      }) =>
        adminPromoteOrgRepositoryVersion({
          orgId,
          repositoryId,
          versionId,
        }),
      onSuccess: () => {
        queryClient.invalidateQueries({
          queryKey: ["admin", "organizations", orgId, "registry"],
        })
      },
    })

  return {
    repositories,
    isLoading,
    error,
    syncRepository,
    syncPending,
    promoteVersion,
    promotePending,
  }
}

export function useAdminOrgRepositoryVersions(
  orgId: string,
  repositoryId: string
) {
  const {
    data: versions,
    isLoading,
    error,
  } = useQuery({
    queryKey: ["admin", "organizations", orgId, "registry", repositoryId],
    queryFn: () => adminListOrgRepositoryVersions({ orgId, repositoryId }),
    enabled: !!orgId && !!repositoryId,
  })

  return {
    versions,
    isLoading,
    error,
  }
}

/* ── PLATFORM REGISTRY ─────────────────────────────────────────────────────── */

export function useAdminRegistryStatus(options?: {
  enabled?: boolean
  suppressErrorToast?: boolean
}) {
  const {
    data: status,
    isLoading,
    error,
    refetch,
  } = useQuery<AdminRegistryGetRegistryStatusResponse>({
    queryKey: ["admin", "registry", "status"],
    queryFn: adminRegistryGetRegistryStatus,
    enabled: options?.enabled ?? true,
    meta: { suppressErrorToast: options?.suppressErrorToast ?? false },
  })

  return {
    status,
    isLoading,
    error,
    refetch,
  }
}

export function useAdminRegistryVersions(
  repositoryId?: string,
  limit?: number
) {
  const {
    data: versions,
    isLoading,
    error,
  } = useQuery<AdminRegistryListRegistryVersionsResponse>({
    queryKey: ["admin", "registry", "versions", { repositoryId, limit }],
    queryFn: () => adminRegistryListRegistryVersions({ repositoryId, limit }),
  })

  return {
    versions,
    isLoading,
    error,
  }
}

export function useAdminRegistrySync() {
  const queryClient = useQueryClient()

  const { mutateAsync: syncAllRepositories, isPending: syncAllPending } =
    useMutation({
      mutationFn: (force?: boolean) =>
        adminRegistrySyncAllRepositories({ force }),
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: ["admin", "registry"] })
      },
    })

  const { mutateAsync: deleteVersion, isPending: deletePending } = useMutation({
    mutationFn: ({
      repositoryId,
      versionId,
    }: {
      repositoryId: string
      versionId: string
    }) => adminRegistryDeleteRegistryVersion({ repositoryId, versionId }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "registry"] })
    },
  })

  const { mutateAsync: syncRepository, isPending: syncPending } = useMutation({
    mutationFn: ({
      repositoryId,
      force,
    }: {
      repositoryId: string
      force?: boolean
    }) => adminRegistrySyncRepository({ repositoryId, force }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "registry"] })
    },
  })

  const { mutateAsync: promoteVersion, isPending: promotePending } =
    useMutation({
      mutationFn: ({
        repositoryId,
        versionId,
      }: {
        repositoryId: string
        versionId: string
      }) => adminRegistryPromoteRegistryVersion({ repositoryId, versionId }),
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: ["admin", "registry"] })
      },
    })

  const {
    mutateAsync: backfillArtifacts,
    isPending: backfillArtifactsPending,
  } = useMutation<
    RegistryArtifactsBackfillStartResponse,
    Error,
    RegistryArtifactsBackfillStartRequest
  >({
    mutationFn: (data) =>
      adminRegistryStartRegistryArtifactsBackfill({ requestBody: data }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "registry"] })
    },
  })

  return {
    syncAllRepositories,
    syncAllPending,
    syncRepository,
    syncPending,
    promoteVersion,
    promotePending,
    deleteVersion,
    deletePending,
    backfillArtifacts,
    backfillArtifactsPending,
  }
}

export function useAdminRegistrySettings() {
  const queryClient = useQueryClient()

  const {
    data: settings,
    isLoading,
    error,
  } = useQuery({
    queryKey: ["admin", "registry", "settings"],
    queryFn: adminGetRegistrySettings,
  })

  const { mutateAsync: updateSettings, isPending: updatePending } = useMutation(
    {
      mutationFn: (data: PlatformRegistrySettingsUpdate) =>
        adminUpdateRegistrySettings({ requestBody: data }),
      onSuccess: () => {
        queryClient.invalidateQueries({
          queryKey: ["admin", "registry", "settings"],
        })
      },
    }
  )

  return {
    settings,
    isLoading,
    error,
    updateSettings,
    updatePending,
  }
}

/** Loads the version and build details of the running deployment. */
export function useAdminBuildInfo() {
  const {
    data: buildInfo,
    isLoading: buildInfoIsLoading,
    error: buildInfoError,
  } = useQuery<PlatformBuildInfo, Error>({
    queryKey: ["admin", "build-info"],
    queryFn: adminBuildGetBuildInfo,
  })

  return { buildInfo, buildInfoIsLoading, buildInfoError }
}

export function useAdminAuditSettings() {
  const queryClient = useQueryClient()

  const {
    data: auditSettings,
    isLoading: auditSettingsIsLoading,
    error: auditSettingsError,
  } = useQuery<PlatformAuditSettingsRead, Error>({
    queryKey: ["admin", "audit", "settings"],
    queryFn: adminGetAuditSettings,
  })

  const {
    mutateAsync: updateAuditSettings,
    isPending: updateAuditSettingsIsPending,
    error: updateAuditSettingsError,
  } = useMutation<
    PlatformAuditSettingsRead,
    Error,
    { requestBody: PlatformAuditSettingsUpdate }
  >({
    mutationFn: ({ requestBody }) => adminUpdateAuditSettings({ requestBody }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["admin", "audit", "settings"],
      })
    },
  })

  const { mutate: testAuditWebhook, isPending: testAuditWebhookIsPending } =
    useMutation<
      AuditWebhookTestResult,
      TracecatApiError,
      AdminTestAuditWebhookData
    >({
      mutationFn: adminTestAuditWebhook,
      onSuccess: (result) => {
        toast({
          title: getAuditWebhookTestTitle(result),
          description: getAuditWebhookTestDescription(result),
          variant: result.ok ? "default" : "destructive",
        })
      },
      onError: (error) => {
        console.error("Failed to test platform audit webhook", error)
        toast({
          title: "Failed to test audit webhook",
          description: getApiErrorDetail(error) ?? "Unknown error",
        })
      },
    })

  const {
    mutateAsync: revealCustomPayload,
    isPending: revealCustomPayloadIsPending,
  } = useMutation({
    mutationFn: async () => {
      const result = await adminRevealAuditCustomPayload()
      return result.audit_webhook_custom_payload ?? null
    },
    onError: (error) => {
      console.error("Failed to reveal platform audit custom payload", error)
      toast({
        title: "Failed to reveal custom payload",
        description: getApiErrorDetail(error) ?? "Please try again.",
      })
    },
  })

  return {
    auditSettings,
    auditSettingsIsLoading,
    auditSettingsError,
    updateAuditSettings,
    updateAuditSettingsIsPending,
    updateAuditSettingsError,
    revealCustomPayload,
    revealCustomPayloadIsPending,
    testAuditWebhook,
    testAuditWebhookIsPending,
  }
}

const ADMIN_SECURITY_SETTINGS_QUERY_KEY = ["admin", "security", "settings"]

/**
 * Read, update, and probe the platform admin IP allowlist.
 */
export function useAdminSecuritySettings() {
  const queryClient = useQueryClient()

  const {
    data: securitySettings,
    isLoading: securitySettingsIsLoading,
    error: securitySettingsError,
  } = useQuery<PlatformSecuritySettingsRead, TracecatApiError>({
    queryKey: ADMIN_SECURITY_SETTINGS_QUERY_KEY,
    queryFn: adminGetSecuritySettings,
  })

  const {
    mutateAsync: updateSecuritySettings,
    isPending: updateSecuritySettingsIsPending,
  } = useMutation<
    PlatformSecuritySettingsRead,
    TracecatApiError,
    PlatformSecuritySettingsUpdate
  >({
    mutationFn: async (requestBody) =>
      await adminUpdateSecuritySettings({ requestBody }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ADMIN_SECURITY_SETTINGS_QUERY_KEY,
      })
      toast({
        title: "Updated IP allowlist",
        description: "Platform admin IP allowlist saved successfully.",
      })
    },
    onError: (error) => {
      toast({
        title: "Failed to update IP allowlist",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    },
  })

  const {
    mutateAsync: checkIpAllowlist,
    isPending: checkIpAllowlistIsPending,
  } = useMutation<
    IPAllowlistCheckResult,
    TracecatApiError,
    IPAllowlistCheckRequest
  >({
    mutationFn: async (requestBody) =>
      await adminCheckIpAllowlist({ requestBody }),
  })

  return {
    securitySettings,
    securitySettingsIsLoading,
    securitySettingsError,
    updateSecuritySettings,
    updateSecuritySettingsIsPending,
    checkIpAllowlist,
    checkIpAllowlistIsPending,
  }
}

const ADMIN_SLACK_APP_QUERY_KEY = ["admin", "slack-app"]

/** Read, save, and remove the Tracecat Slack app every organization installs,
 * and remember the Slack-only setup steps an admin marked done. */
export function useAdminSlackApp() {
  const queryClient = useQueryClient()

  const {
    data: slackApp,
    isLoading: slackAppIsLoading,
    error: slackAppError,
  } = useQuery<SlackPlatformAppRead, TracecatApiError>({
    queryKey: ADMIN_SLACK_APP_QUERY_KEY,
    queryFn: adminSlackAppGetSlackApp,
    retry: false,
  })

  const {
    mutateAsync: removeSlackApp,
    isPending: removeSlackAppIsPending,
    error: removeSlackAppError,
    reset: resetRemoveSlackApp,
  } = useMutation<void, TracecatApiError, void>({
    mutationFn: async () => await adminSlackAppDeleteSlackApp(),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ADMIN_SLACK_APP_QUERY_KEY })
      toast({ title: "Slack app removed" })
    },
    onError: (error) => {
      toast({
        title: "Failed to remove the Slack app",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    },
  })

  const { mutateAsync: saveSlackApp, isPending: saveSlackAppIsPending } =
    useMutation<SlackPlatformAppRead, TracecatApiError, SlackPlatformAppUpdate>(
      {
        mutationFn: async (requestBody) =>
          await adminSlackAppSaveSlackApp({ requestBody }),
        onSuccess: (saved) => {
          queryClient.setQueryData(ADMIN_SLACK_APP_QUERY_KEY, saved)
          resetRemoveSlackApp()
          toast({ title: "Slack app saved" })
        },
        onError: (error) => {
          toast({
            title: "Failed to save the Slack app",
            description: getApiErrorDetail(error) ?? "Please try again.",
            variant: "destructive",
          })
        },
      }
    )

  const {
    mutateAsync: markSlackAppSetupSteps,
    isPending: markSlackAppSetupStepsIsPending,
  } = useMutation<
    SlackPlatformAppRead,
    TracecatApiError,
    SlackPlatformAppSetupStepsUpdate
  >({
    mutationFn: async (requestBody) =>
      await adminSlackAppMarkSlackAppSetupSteps({ requestBody }),
    onSuccess: (saved) => {
      queryClient.setQueryData(ADMIN_SLACK_APP_QUERY_KEY, saved)
    },
    onError: (error) => {
      toast({
        title: "Failed to update the setup step",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    },
  })

  return {
    slackApp,
    slackAppIsLoading,
    slackAppError,
    saveSlackApp,
    saveSlackAppIsPending,
    markSlackAppSetupSteps,
    markSlackAppSetupStepsIsPending,
    removeSlackApp,
    removeSlackAppIsPending,
    removeSlackAppError,
  }
}

/**
 * Read platform-scoped catalog rows through the admin catalog surface.
 */
export function useAdminPlatformCatalog({
  query = "",
}: {
  query?: string
} = {}) {
  const {
    data: catalogItems,
    isLoading,
    error,
    refetch,
  } = useQuery<AgentCatalogRead[], TracecatApiError>({
    queryKey: ["admin", "agent-platform-catalog"],
    queryFn: async () => {
      const items: AgentCatalogRead[] = []
      let cursor: string | undefined

      do {
        const response = await adminListPlatformCatalog({
          cursor,
          limit: 100,
        })
        items.push(...response.items)
        cursor = response.next_cursor ?? undefined
      } while (cursor)

      return items
    },
    retry: retryHandler,
  })
  const catalog = useMemo<AdminPlatformCatalogRead | undefined>(() => {
    if (!catalogItems) {
      return undefined
    }

    const normalizedQuery = query.trim().toLowerCase()
    const models = catalogItems
      .filter((item) => {
        if (!normalizedQuery) {
          return true
        }
        return (
          item.model_name.toLowerCase().includes(normalizedQuery) ||
          item.model_provider.toLowerCase().includes(normalizedQuery)
        )
      })
      .sort((left, right) => {
        const providerComparison = left.model_provider.localeCompare(
          right.model_provider
        )
        if (providerComparison !== 0) {
          return providerComparison
        }
        return left.model_name.localeCompare(right.model_name)
      })
      .map((item) => ({
        id: item.id,
        model_provider: item.model_provider,
        model_name: item.model_name,
        model_id: item.model_name,
        display_name:
          (item.model_metadata?.display_name as string | undefined) ??
          item.model_name,
        metadata:
          (item.model_metadata as Record<string, unknown> | null) ?? null,
      }))

    return {
      models,
    }
  }, [catalogItems, query])

  return {
    catalog,
    isLoading,
    error,
    refetch,
  }
}
