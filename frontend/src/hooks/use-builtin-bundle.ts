"use client"

import {
  ApiError,
  type BuiltinBundleRead,
  builtinBundleGetBuiltinBundle,
  builtinBundleInstallBuiltinBundle,
  type ConnectionAuthRead,
  type ConnectionRead,
  secretsCreateSecret,
  secretsGetSecretByName,
  secretsUpdateSecretById,
  variablesCreateVariable,
  variablesGetVariableByName,
  variablesUpdateVariableById,
} from "@/client"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

/** The wizard writes connections to the default environment. */
const ENVIRONMENT = "default"

function bundleQueryKey(workspaceId: string) {
  return ["workspace", workspaceId, "builtin-bundle"] as const
}

export function useBuiltinBundle(workspaceId: string) {
  const {
    data: bundle,
    isLoading: bundleLoading,
    error: bundleError,
    refetch: refetchBundle,
  } = useQuery<BuiltinBundleRead, ApiError>({
    queryKey: bundleQueryKey(workspaceId),
    queryFn: async () => await builtinBundleGetBuiltinBundle({ workspaceId }),
    enabled: !!workspaceId,
  })
  return { bundle, bundleLoading, bundleError, refetchBundle }
}

export function useInstallBuiltinBundle(workspaceId: string) {
  const queryClient = useQueryClient()
  const {
    mutateAsync: installBundle,
    isPending: installPending,
    error: installError,
  } = useMutation<BuiltinBundleRead, ApiError>({
    mutationFn: async () =>
      await builtinBundleInstallBuiltinBundle({ workspaceId }),
    onSuccess: (bundle) => {
      queryClient.setQueryData(bundleQueryKey(workspaceId), bundle)
      queryClient.invalidateQueries({ queryKey: ["agent-presets"] })
      queryClient.invalidateQueries({ queryKey: ["tables"] })
    },
  })
  return { installBundle, installPending, installError }
}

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
 * The secret is written whole: the form asks for every key of the chosen
 * auth alternative. Settings are merged into the existing variable, so
 * keys the form leaves blank keep their current value.
 */
async function saveConnection(
  workspaceId: string,
  { connection, auth, secretValues, settingValues }: ConnectionInput
): Promise<void> {
  if (auth.kind === "secret" && auth.secret) {
    const keys = Object.entries(secretValues)
      .filter(([, value]) => value.trim() !== "")
      .map(([key, value]) => ({ key, value: value.trim() }))
    if (keys.length > 0) {
      let secretId: string | null = null
      try {
        const existing = await secretsGetSecretByName({
          workspaceId,
          secretName: auth.secret,
        })
        secretId = existing.environment === ENVIRONMENT ? existing.id : null
      } catch (error) {
        if (!isNotFound(error)) throw error
      }
      if (secretId) {
        await secretsUpdateSecretById({
          workspaceId,
          secretId,
          requestBody: { keys },
        })
      } else {
        await secretsCreateSecret({
          workspaceId,
          requestBody: {
            name: auth.secret,
            type: "custom",
            keys,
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

export function useSaveConnection(workspaceId: string) {
  const queryClient = useQueryClient()
  const {
    mutateAsync: saveConnectionAsync,
    isPending: savePending,
    error: saveError,
  } = useMutation<void, ApiError, ConnectionInput>({
    mutationFn: async (input) => await saveConnection(workspaceId, input),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: bundleQueryKey(workspaceId) })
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

/** Search param that opens the Set up Tracecat dialog on any workspace page. */
export const SETUP_PARAM = "setup"

/** Search param that opens one vendor's connect view inside the dialog. */
export const CONNECT_PARAM = "connect"

export type SetupStep = "model" | "tools" | "done"

export function isSetupStep(value: string | null): value is SetupStep {
  return value === "model" || value === "tools" || value === "done"
}
