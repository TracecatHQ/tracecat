import type { AgentCatalogRead, AgentCustomProviderRead } from "@/client"

/**
 * Return a stable key for a catalog row.
 */
export function getAgentCatalogEntryKey(
  entry: Pick<AgentCatalogRead, "id">
): string {
  return entry.id
}

/**
 * Resolve a catalog row's source label from the current provider map.
 */
export function getAgentCatalogSourceName(
  entry: Pick<AgentCatalogRead, "custom_provider_id">,
  providersById: ReadonlyMap<
    string,
    Pick<AgentCustomProviderRead, "display_name">
  >
): string {
  if (!entry.custom_provider_id) {
    return "Platform"
  }
  return (
    providersById.get(entry.custom_provider_id)?.display_name ??
    "Custom provider"
  )
}

/**
 * Map a backend model provider identifier to a ProviderIcon identifier.
 */
export function getProviderIconId(provider?: string | null): string {
  switch (provider) {
    case "anthropic":
      return "anthropic"
    case "azure_ai":
    case "azure_openai":
      return "microsoft"
    case "bedrock":
      return "amazon-bedrock"
    case "gemini":
    case "vertex_ai":
      return "google"
    case "mistral":
      return "mistral"
    case "openai":
      return "openai"
    case "ollama":
      return "ollama"
    case "vllm":
      return "vllm"
    case "litellm":
      return "litellm"
    case "openrouter":
      return "openrouter"
    default:
      return "custom"
  }
}
