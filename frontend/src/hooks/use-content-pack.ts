"use client"

import {
  ApiError,
  type ConnectionAuthRead,
  type ConnectionRead,
  type ContentPackRead,
  contentPackGetContentPack,
  contentPackInstallContentPack,
  secretsCreateSecret,
  secretsListSecrets,
  secretsUpdateSecretById,
  variablesCreateVariable,
  variablesGetVariableByName,
  variablesUpdateVariableById,
} from "@/client"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

/** The wizard writes connections to the default environment. */
const ENVIRONMENT = "default"

function contentPackQueryKey(workspaceId: string) {
  return ["workspace", workspaceId, "content-pack"] as const
}

export function useContentPack(workspaceId: string) {
  const {
    data: contentPack,
    isLoading: contentPackLoading,
    error: contentPackError,
    refetch: refetchContentPack,
  } = useQuery<ContentPackRead, ApiError>({
    queryKey: contentPackQueryKey(workspaceId),
    queryFn: async () => await contentPackGetContentPack({ workspaceId }),
    enabled: !!workspaceId,
  })
  return {
    contentPack,
    contentPackLoading,
    contentPackError,
    refetchContentPack,
  }
}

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
      queryClient.setQueryData(contentPackQueryKey(workspaceId), pack)
      queryClient.invalidateQueries({ queryKey: ["agent-presets"] })
      queryClient.invalidateQueries({ queryKey: ["agent-directory-items"] })
      queryClient.invalidateQueries({ queryKey: ["skills"] })
      queryClient.invalidateQueries({ queryKey: ["skill-directory-items"] })
      queryClient.invalidateQueries({ queryKey: ["tables"] })
    },
  })
  return { installContentPack, installPending, installError }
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
    const enteredKeys = Object.entries(secretValues)
      .filter(([, value]) => value.trim() !== "")
      .map(([key, value]) => ({ key, value: value.trim() }))
    if (enteredKeys.length > 0) {
      const existingSecrets = await secretsListSecrets({ workspaceId })
      const existing = existingSecrets.find(
        (secret) =>
          secret.name === auth.secret && secret.environment === ENVIRONMENT
      )
      const secretId = existing?.id ?? null
      if (secretId) {
        const missing = new Set(auth.missing_keys ?? [])
        const enteredByKey = new Map(
          enteredKeys.map(({ key, value }) => [key, value])
        )
        const preservedKeys = (auth.keys ?? [])
          .filter((key) => !missing.has(key) && !enteredByKey.has(key))
          .map((key) => ({ key, value: "" }))
        await secretsUpdateSecretById({
          workspaceId,
          secretId,
          requestBody: { keys: [...preservedKeys, ...enteredKeys] },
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

/** Search param that opens the Set up Tracecat dialog on any workspace page. */
export const SETUP_PARAM = "setup"

/** Search param that opens one vendor's connect view inside the dialog. */
export const CONNECT_PARAM = "connect"

export type SetupStep = "model" | "tools" | "done"

export function isSetupStep(value: string | null): value is SetupStep {
  return value === "model" || value === "tools" || value === "done"
}
