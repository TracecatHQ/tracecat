"use client"

import {
  ApiError,
  type ConnectionAuthRead,
  type ConnectionRead,
  type ConnectionTestRead,
  type ConnectionTestRequest,
  type ContentPackRead,
  contentPackGetContentPack,
  contentPackInstallContentPack,
  contentPackTestContentPackConnection,
  integrationsDisconnectIntegration,
  schedulesUpdateSchedule,
  secretsCreateSecret,
  secretsDeleteSecretById,
  secretsListSecrets,
  secretsUpdateSecretById,
  variablesCreateVariable,
  variablesGetVariableByName,
  variablesUpdateVariableById,
} from "@/client"
import { managedResourceKeys } from "@/hooks/use-managed-resources"
import { responseActionsQueryKey } from "@/hooks/use-response-actions"
import { triggersQueryKey } from "@/hooks/use-triggers"
import { useAppInfo } from "@/lib/hooks"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

/** The wizard writes connections to the default environment. */
const ENVIRONMENT = "default"

/**
 * Return the operations and scopes needed to disconnect a configured vendor.
 */
export function connectionDisconnectRequirements(connection: ConnectionRead): {
  secretNames: string[]
  oauthProviderIds: string[]
  requiredScopes: Array<"secret:read" | "secret:delete" | "integration:update">
} {
  const secretNames =
    connection.status === "not_connected"
      ? []
      : [
          ...new Set(
            connection.auth.flatMap((auth) =>
              auth.kind === "secret" && auth.secret ? [auth.secret] : []
            )
          ),
        ]
  const oauthProviderIds = [
    ...new Set(
      connection.auth.flatMap((auth) =>
        auth.kind === "oauth" && auth.provider_id && auth.satisfied
          ? [auth.provider_id]
          : []
      )
    ),
  ]
  const requiredScopes: Array<
    "secret:read" | "secret:delete" | "integration:update"
  > = []
  if (secretNames.length > 0) {
    requiredScopes.push("secret:read", "secret:delete")
  }
  if (oauthProviderIds.length > 0) {
    requiredScopes.push("integration:update")
  }
  return { secretNames, oauthProviderIds, requiredScopes }
}

/**
 * While the pack is not installed yet, poll this often so the setup dialog
 * opens as soon as the startup apply finishes.
 */
const INSTALL_POLL_INTERVAL_MS = 2_000
/** Stop polling after this many fetches (~60 s), for workspaces startup apply skips. */
const INSTALL_POLL_MAX_FETCHES = 30

/** How long content-pack status stays fresh before background refetching. */
const CONTENT_PACK_STALE_TIME_MS = 60_000

/** Query key for the workspace's content pack status. */
export function contentPackQueryKey(workspaceId: string) {
  return ["workspace", workspaceId, "content-pack"] as const
}

/** Fetch the workspace's built-in content pack status and connections. */
export function useContentPack(
  workspaceId: string,
  options?: { enabled?: boolean }
) {
  const { appInfo } = useAppInfo()
  const isSingleTenant = appInfo?.ee_multi_tenant === false
  const {
    data: contentPack,
    isLoading: contentPackLoading,
    error: contentPackError,
    refetch: refetchContentPack,
  } = useQuery<ContentPackRead, ApiError>({
    queryKey: contentPackQueryKey(workspaceId),
    queryFn: async () => await contentPackGetContentPack({ workspaceId }),
    enabled: !!workspaceId && (options?.enabled ?? true),
    staleTime: CONTENT_PACK_STALE_TIME_MS,
    // Single-tenant startup auto-installs into untouched workspaces; poll
    // briefly until it reports installed. Multi-tenant never auto-installs.
    refetchInterval: (query) => {
      if (!isSingleTenant) {
        return false
      }
      const install = query.state.data?.install
      if (!install || install.installed || install.has_managed_target) {
        return false
      }
      return query.state.dataUpdateCount < INSTALL_POLL_MAX_FETCHES
        ? INSTALL_POLL_INTERVAL_MS
        : false
    },
  })
  return {
    contentPack,
    contentPackLoading,
    contentPackError,
    refetchContentPack,
  }
}

/** Mutation hook to install missing built-in content-pack resources in a workspace. */
export function useInstallContentPack(workspaceId: string) {
  const queryClient = useQueryClient()
  const {
    mutateAsync: installContentPack,
    isPending: installPending,
    error: installError,
  } = useMutation<ContentPackRead, ApiError>({
    mutationFn: async () =>
      await contentPackInstallContentPack({ workspaceId }),
    onSuccess: (pack) => {
      if (typeof window !== "undefined") {
        window.localStorage.setItem(`tracecat:setup-seen:${workspaceId}`, "1")
      }
      queryClient.setQueryData(contentPackQueryKey(workspaceId), pack)
      queryClient.invalidateQueries({
        queryKey: managedResourceKeys.list(workspaceId),
      })
      queryClient.invalidateQueries({
        queryKey: managedResourceKeys.detached(workspaceId),
      })
      queryClient.invalidateQueries({ queryKey: ["agent-presets"] })
      queryClient.invalidateQueries({ queryKey: ["agent-directory-items"] })
      queryClient.invalidateQueries({ queryKey: ["skills"] })
      queryClient.invalidateQueries({ queryKey: ["skill-directory-items"] })
      queryClient.invalidateQueries({ queryKey: ["workflows"] })
      queryClient.invalidateQueries({
        queryKey: responseActionsQueryKey(workspaceId),
      })
      queryClient.invalidateQueries({ queryKey: ["tables"] })
    },
  })
  return { installContentPack, installPending, installError }
}

/** Mutation input for toggling a built-in workflow's schedule online/offline. */
export type WorkflowScheduleToggleInput = {
  scheduleId: string
  status: "online" | "offline"
}

/** Mutation hook to enable or pause a built-in workflow schedule. */
export function useSetWorkflowScheduleStatus(workspaceId: string) {
  const queryClient = useQueryClient()
  const {
    mutateAsync: setWorkflowScheduleStatus,
    isPending: schedulePending,
    error: scheduleError,
  } = useMutation<void, ApiError, WorkflowScheduleToggleInput>({
    mutationFn: async ({ scheduleId, status }) => {
      await schedulesUpdateSchedule({
        workspaceId,
        scheduleId,
        requestBody: { status },
      })
    },
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: contentPackQueryKey(workspaceId),
      })
      queryClient.invalidateQueries({ queryKey: ["workflows"] })
      queryClient.invalidateQueries({ queryKey: triggersQueryKey(workspaceId) })
      queryClient.invalidateQueries({
        predicate: (query) => query.queryKey[1] === "schedules",
      })
    },
  })
  return { setWorkflowScheduleStatus, schedulePending, scheduleError }
}

/** Disconnect a content-pack vendor by deleting its default-env secret(s) and revoking OAuth. */
async function disconnectConnection(
  workspaceId: string,
  connection: ConnectionRead
): Promise<void> {
  const { secretNames, oauthProviderIds } =
    connectionDisconnectRequirements(connection)
  if (secretNames.length > 0) {
    const secretNameSet = new Set(secretNames)
    const existingSecrets = await secretsListSecrets({ workspaceId })
    for (const secret of existingSecrets) {
      if (
        secret.environment === ENVIRONMENT &&
        secretNameSet.has(secret.name)
      ) {
        await secretsDeleteSecretById({ workspaceId, secretId: secret.id })
      }
    }
  }
  for (const providerId of oauthProviderIds) {
    await integrationsDisconnectIntegration({ workspaceId, providerId })
  }
}

/** Mutation hook to disconnect a vendor connection in the workspace. */
export function useDisconnectConnection(workspaceId: string) {
  const queryClient = useQueryClient()
  const {
    mutateAsync: disconnectConnectionAsync,
    isPending: disconnectPending,
    error: disconnectError,
  } = useMutation<void, ApiError, ConnectionRead>({
    mutationFn: async (connection) =>
      await disconnectConnection(workspaceId, connection),
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: contentPackQueryKey(workspaceId),
      })
      queryClient.invalidateQueries({ queryKey: ["workspace-secrets"] })
      queryClient.invalidateQueries({ queryKey: ["integrations"] })
      queryClient.invalidateQueries({
        queryKey: ["agent-preset", workspaceId],
      })
      queryClient.invalidateQueries({
        queryKey: ["agent-presets", workspaceId],
      })
      queryClient.invalidateQueries({
        queryKey: ["agent-preset-tool-policy-preview", workspaceId],
      })
    },
  })
  return {
    disconnectConnection: disconnectConnectionAsync,
    disconnectPending,
    disconnectError,
  }
}

/** Payload for saving one vendor connection's secret keys and settings. */
export type ConnectionInput = {
  connection: ConnectionRead
  auth: ConnectionAuthRead
  secretValues: Record<string, string>
  settingValues: Record<string, string>
}

function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404
}

/** Save the entered secret keys and settings for one connection.
 *
 * Both secrets and settings merge into any existing default-environment
 * entry: keys left blank or not present in the form keep their stored value,
 * and only non-empty values entered in the form are overwritten or added.
 */
async function saveConnection(
  workspaceId: string,
  { connection, auth, secretValues, settingValues }: ConnectionInput
): Promise<void> {
  if (auth.kind === "secret" && auth.secret) {
    const enteredKeys = Object.entries(secretValues)
      .filter(([, value]) => value.trim() !== "")
      .map(([key, value]) => ({ key, value: value.trim() }))
    if (enteredKeys.length > 0) {
      const existingSecrets = await secretsListSecrets({ workspaceId })
      const existing = existingSecrets.find(
        (secret) =>
          secret.name === auth.secret && secret.environment === ENVIRONMENT
      )
      if (existing) {
        const enteredByKey = new Map(
          enteredKeys.map(({ key, value }) => [key, value])
        )
        const existingKeyNames = existing.keys ?? []
        const existingKeySet = new Set(existingKeyNames)
        // Preserve every existing key not overwritten by the form so extra
        // keys stored on the same vendor secret are never dropped.
        const mergedKeys = [
          ...existingKeyNames.map((key) => ({
            key,
            value: enteredByKey.get(key) ?? "",
          })),
          ...enteredKeys.filter(({ key }) => !existingKeySet.has(key)),
        ]
        await secretsUpdateSecretById({
          workspaceId,
          secretId: existing.id,
          requestBody: { keys: mergedKeys },
        })
      } else {
        await secretsCreateSecret({
          workspaceId,
          requestBody: {
            name: auth.secret,
            type: "custom",
            keys: enteredKeys,
            environment: ENVIRONMENT,
          },
        })
      }
    }
  }

  const variable = connection.settings_variable
  const entered = Object.fromEntries(
    Object.entries(settingValues)
      .filter(([, value]) => value.trim() !== "")
      .map(([key, value]) => [key, value.trim()])
  )
  if (!variable || Object.keys(entered).length === 0) {
    return
  }
  try {
    const existing = await variablesGetVariableByName({
      workspaceId,
      variableName: variable,
      environment: ENVIRONMENT,
    })
    await variablesUpdateVariableById({
      workspaceId,
      variableId: existing.id,
      requestBody: { values: { ...existing.values, ...entered } },
    })
  } catch (error) {
    if (!isNotFound(error)) throw error
    await variablesCreateVariable({
      workspaceId,
      requestBody: {
        name: variable,
        values: entered,
        environment: ENVIRONMENT,
      },
    })
  }
}

/** Mutation hook to save credentials and settings for a content-pack connection. */
export function useSaveConnection(workspaceId: string) {
  const queryClient = useQueryClient()
  const {
    mutateAsync: saveConnectionAsync,
    isPending: savePending,
    error: saveError,
  } = useMutation<void, ApiError, ConnectionInput>({
    mutationFn: async (input) => await saveConnection(workspaceId, input),
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: contentPackQueryKey(workspaceId),
      })
      queryClient.invalidateQueries({ queryKey: ["workspace-secrets"] })
      queryClient.invalidateQueries({ queryKey: ["workspace-variables"] })
      queryClient.invalidateQueries({
        queryKey: ["agent-preset", workspaceId],
      })
      queryClient.invalidateQueries({
        queryKey: ["agent-presets", workspaceId],
      })
      queryClient.invalidateQueries({
        queryKey: ["agent-preset-tool-policy-preview", workspaceId],
      })
    },
  })
  return { saveConnection: saveConnectionAsync, savePending, saveError }
}

/** Input for executing an advisory connection test against a built-in vendor. */
export type TestConnectionInput = {
  connectionId: string
  requestBody?: ConnectionTestRequest
}

/** Mutation hook to run a cheap read-only advisory connection test for a vendor. */
export function useTestConnection(workspaceId: string) {
  const queryClient = useQueryClient()
  const {
    mutateAsync: testConnection,
    isPending: testPending,
    error: testError,
  } = useMutation<ConnectionTestRead, ApiError, TestConnectionInput>({
    mutationFn: async ({ connectionId, requestBody }) =>
      await contentPackTestContentPackConnection({
        workspaceId,
        connectionId,
        requestBody,
      }),
    onSuccess: (_result, variables) => {
      if (variables.requestBody?.persist !== false) {
        queryClient.invalidateQueries({
          queryKey: contentPackQueryKey(workspaceId),
        })
      }
    },
  })
  return { testConnection, testPending, testError }
}

/** Search param that opens the Getting started dialog on any workspace page. */
export const SETUP_PARAM = "setup"

/** Search param that opens one vendor's connect view inside the dialog. */
export const CONNECT_PARAM = "connect"

/** Valid step identifiers for the Getting started dialog query parameter. */
export type SetupStep = "model" | "tools" | "done"

/** Type guard checking whether a query param value is a valid setup step. */
export function isSetupStep(value: string | null): value is SetupStep {
  return value === "model" || value === "tools" || value === "done"
}
