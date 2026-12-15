"use client"

import { Loader2 } from "lucide-react"
import { useMemo } from "react"
import type {
  ApiError,
  WorkspaceAgentModelListResponse,
  WorkspaceAgentModelRead,
  WorkspaceRead,
} from "@/client"
import { getWorkspaceModels } from "@/client"
import { ProviderIcon } from "@/components/icons"
import { getProviderIconId } from "@/components/organization/org-settings-agent-utils"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { getApiErrorDetail, retryHandler } from "@/lib/errors"
import { useQuery } from "@/lib/query"

function getProviderDisplayLabel(provider: string): string {
  switch (provider) {
    case "anthropic":
      return "Anthropic"
    case "azure_ai":
      return "Azure AI"
    case "azure_openai":
      return "Azure OpenAI"
    case "bedrock":
      return "AWS Bedrock"
    case "gemini":
      return "Google Gemini"
    case "mistral":
      return "Mistral AI"
    case "openai":
      return "OpenAI"
    case "vertex_ai":
      return "Google Vertex AI"
    case "custom-model-provider":
      return "Custom"
    default:
      return provider
        .split(/[_\s-]+/)
        .filter(Boolean)
        .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
        .join(" ")
  }
}

function getModelSourceLabel(entry: WorkspaceAgentModelRead): string {
  if (entry.custom_provider_id) {
    return entry.custom_provider_name ?? "Custom"
  }
  return getProviderDisplayLabel(entry.model_provider)
}

/**
 * Show the AI models this workspace can use. Organization admins choose them
 * in the organization's agent configuration.
 */
export function WorkspaceModelSettings({
  workspace,
}: {
  workspace: WorkspaceRead
}) {
  const { data, isLoading, error } = useQuery<
    WorkspaceAgentModelListResponse,
    ApiError
  >({
    queryKey: ["workspace", workspace.id, "agent-models"],
    queryFn: async () =>
      await getWorkspaceModels({ workspaceId: workspace.id }),
    retry: retryHandler,
  })

  const models = useMemo(
    () =>
      [...(data?.items ?? [])].sort(
        (left, right) =>
          getModelSourceLabel(left).localeCompare(getModelSourceLabel(right)) ||
          left.model_name.localeCompare(right.model_name)
      ),
    [data]
  )

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-10">
        <Loader2 className="size-5 animate-spin text-muted-foreground" />
      </div>
    )
  }

  if (error) {
    return (
      <Alert variant="destructive">
        <AlertTitle>Unable to load workspace models</AlertTitle>
        <AlertDescription>
          {getApiErrorDetail(error) ?? "Something went wrong."}
        </AlertDescription>
      </Alert>
    )
  }

  return (
    <div className="space-y-6">
      <div className="space-y-1">
        <h3 className="text-lg font-medium">Enabled AI models</h3>
        <p className="text-sm text-muted-foreground">
          Models agents in this workspace can use. Organization admins manage
          them in the organization&apos;s agent configuration.
        </p>
      </div>

      {models.length ? (
        <div className="divide-y rounded-lg border">
          {models.map((model) => (
            <div key={model.id} className="flex items-center gap-3 px-4 py-3">
              <ProviderIcon
                className="size-4 rounded-sm"
                providerId={getProviderIconId(model.model_provider)}
              />
              <div className="min-w-0 space-y-0.5">
                <p className="truncate text-sm font-medium">
                  {model.model_name}
                </p>
                <p className="text-xs text-muted-foreground">
                  {getModelSourceLabel(model)}
                  {model.id === data?.default_catalog_id ? " · Default" : ""}
                </p>
              </div>
            </div>
          ))}
        </div>
      ) : (
        <p className="text-sm text-muted-foreground">
          No models are enabled for this workspace.
        </p>
      )}
    </div>
  )
}
