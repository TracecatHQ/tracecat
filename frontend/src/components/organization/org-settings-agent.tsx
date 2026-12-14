"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { ChevronDown, Loader2, MoreVertical } from "lucide-react"
import { type ReactNode, useEffect, useMemo, useState } from "react"
import { useForm } from "react-hook-form"
import { z } from "zod"
import {
  type AgentCatalogRead,
  type AgentCustomProviderCreate,
  type AgentCustomProviderRead,
  type AgentCustomProviderUpdate,
  type AgentModelAccessRead,
  type ApiError,
  type AzureAICatalogCreate,
  type AzureOpenAICatalogCreate,
  agentDeleteProviderCredentials,
  agentRefreshProviderModels,
  agentSubscribeBedrockModel,
  type BedrockCatalogCreate,
  type BedrockSubscriptionRead,
  clearCatalogModelMatch,
  createCatalogEntry,
  createCustomProvider,
  deleteCatalogEntry,
  deleteCustomProvider,
  disableModel,
  enableModel,
  listCatalog,
  listCustomProviders,
  listEnabledModels,
  type ModelMatchCandidateRead,
  type ModelMatchSource,
  refreshCustomProviderCatalog,
  setCatalogModelMatch,
  updateCatalogEntry,
  updateCustomProvider,
  type VertexAICatalogCreate,
  validateCustomProviderConnection,
} from "@/client"
import {
  getModelLifecycleLabel,
  getModelLifecycleNote,
} from "@/components/agents/agent-model-combobox"
import { ProviderIcon } from "@/components/icons"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  formatMatchPricingSummary,
  getMatchCandidateLabel,
  type MatchableCatalogRow,
  ModelMatchPickerDialog,
} from "@/components/organization/model-match-picker-dialog"
import { AgentCredentialsDialog } from "@/components/organization/org-agent-credentials-dialog"
import { getProviderIconId } from "@/components/organization/org-settings-agent-utils"
import {
  RbacListContainer,
  RbacListItem,
} from "@/components/organization/rbac-list-item"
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
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import { useDebounce } from "@/hooks"
import { useEntitlements } from "@/hooks/use-entitlements"
import { getApiErrorDetail, retryHandler } from "@/lib/errors"
import {
  useAgentDefaultModel,
  useModelProvidersStatus,
  useOrgAgentSettings,
  useProviderCredentialConfigs,
} from "@/lib/hooks"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"
import { cn } from "@/lib/utils"

const CURSOR_PAGE_SIZE = 100

const customProviderSchema = z
  .object({
    displayName: z.string().trim().min(1, "Name is required"),
    baseUrl: z.union([z.string().url(), z.literal(""), z.undefined()]),
    apiKeyHeader: z.string().trim().optional(),
    apiKey: z.string().optional(),
    customHeadersJson: z.string().optional(),
    passthrough: z.boolean(),
  })
  .superRefine((value, ctx) => {
    const raw = value.customHeadersJson?.trim()
    if (!raw) {
      return
    }

    try {
      const parsed = JSON.parse(raw)
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: "Custom headers must be a JSON object.",
          path: ["customHeadersJson"],
        })
        return
      }
      for (const [key, headerValue] of Object.entries(parsed)) {
        if (typeof key !== "string" || typeof headerValue !== "string") {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: "Custom headers must map string keys to string values.",
            path: ["customHeadersJson"],
          })
          return
        }
      }
    } catch {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "Custom headers must be valid JSON.",
        path: ["customHeadersJson"],
      })
    }
  })

type CustomProviderFormValues = z.infer<typeof customProviderSchema>

const DEFAULT_CUSTOM_PROVIDER_VALUES: CustomProviderFormValues = {
  displayName: "",
  baseUrl: "",
  apiKeyHeader: "",
  apiKey: "",
  customHeadersJson: "",
  passthrough: false,
}

const CLOUD_CATALOG_PROVIDERS = [
  "bedrock",
  "azure_openai",
  "azure_ai",
  "vertex_ai",
] as const

type CloudCatalogProvider = (typeof CLOUD_CATALOG_PROVIDERS)[number]

function isCloudCatalogProvider(
  provider: string
): provider is CloudCatalogProvider {
  return (CLOUD_CATALOG_PROVIDERS as readonly string[]).includes(provider)
}

const bedrockCloudModelSchema = z.object({
  provider: z.literal("bedrock"),
  model_name: z.string().trim().min(1, "Model name is required"),
  display_name: z.string().trim().optional(),
  inference_profile_id: z.string().trim().optional(),
  model_id: z.string().trim().optional(),
  use_converse: z.boolean().default(false),
})

const azureOpenAICloudModelSchema = z.object({
  provider: z.literal("azure_openai"),
  model_name: z.string().trim().min(1, "Model name is required"),
  display_name: z.string().trim().optional(),
  deployment_name: z.string().trim().min(1, "Deployment name is required"),
})

const azureAICloudModelSchema = z.object({
  provider: z.literal("azure_ai"),
  model_name: z.string().trim().min(1, "Model name is required"),
  display_name: z.string().trim().optional(),
  azure_ai_model_name: z
    .string()
    .trim()
    .min(1, "Azure AI model name is required"),
})

const vertexAICloudModelSchema = z.object({
  provider: z.literal("vertex_ai"),
  model_name: z.string().trim().min(1, "Model name is required"),
  display_name: z.string().trim().optional(),
  vertex_model: z.string().trim().min(1, "Vertex model is required"),
})

const cloudCatalogModelSchema = z
  .discriminatedUnion("provider", [
    bedrockCloudModelSchema,
    azureOpenAICloudModelSchema,
    azureAICloudModelSchema,
    vertexAICloudModelSchema,
  ])
  .superRefine((value, ctx) => {
    if (value.provider === "bedrock") {
      const hasProfile = !!value.inference_profile_id
      const hasModelId = !!value.model_id
      if (hasProfile && hasModelId) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: "Provide at most one of Inference profile ID or Model ID.",
          path: ["inference_profile_id"],
        })
      } else if (!hasProfile && !hasModelId) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: "Provide exactly one of Inference profile ID or Model ID.",
          path: ["inference_profile_id"],
        })
      }
    }
  })

type CloudCatalogModelFormValues = z.infer<typeof cloudCatalogModelSchema>

function getCatalogMetadataString(
  metadata: Record<string, unknown> | null | undefined,
  key: string
): string {
  if (!metadata) {
    return ""
  }
  const value = metadata[key]
  return typeof value === "string" ? value : ""
}

function buildCloudCatalogDefaults(
  provider: CloudCatalogProvider,
  entry: AgentCatalogRead | null
): CloudCatalogModelFormValues {
  const metadata = entry?.model_metadata ?? null
  const displayName = getCatalogMetadataString(metadata, "display_name")
  const modelName = entry?.model_name ?? ""
  switch (provider) {
    case "bedrock":
      return {
        provider: "bedrock",
        model_name: modelName,
        display_name: displayName,
        inference_profile_id: getCatalogMetadataString(
          metadata,
          "inference_profile_id"
        ),
        model_id: getCatalogMetadataString(metadata, "model_id"),
        use_converse: metadata?.use_converse === true,
      }
    case "azure_openai":
      return {
        provider: "azure_openai",
        model_name: modelName,
        display_name: displayName,
        deployment_name: getCatalogMetadataString(metadata, "deployment_name"),
      }
    case "azure_ai":
      return {
        provider: "azure_ai",
        model_name: modelName,
        display_name: displayName,
        azure_ai_model_name: getCatalogMetadataString(
          metadata,
          "azure_ai_model_name"
        ),
      }
    case "vertex_ai":
      return {
        provider: "vertex_ai",
        model_name: modelName,
        display_name: displayName,
        vertex_model: getCatalogMetadataString(metadata, "vertex_model"),
      }
  }
}

function buildCatalogCreatePayload(
  values: CloudCatalogModelFormValues
):
  | BedrockCatalogCreate
  | AzureOpenAICatalogCreate
  | AzureAICatalogCreate
  | VertexAICatalogCreate {
  const displayName = values.display_name?.trim() || null
  switch (values.provider) {
    case "bedrock":
      return {
        model_provider: "bedrock",
        model_name: values.model_name,
        display_name: displayName,
        inference_profile_id: values.inference_profile_id || null,
        model_id: values.model_id || null,
        use_converse: values.use_converse,
      }
    case "azure_openai":
      return {
        model_provider: "azure_openai",
        model_name: values.model_name,
        display_name: displayName,
        deployment_name: values.deployment_name,
      }
    case "azure_ai":
      return {
        model_provider: "azure_ai",
        model_name: values.model_name,
        display_name: displayName,
        azure_ai_model_name: values.azure_ai_model_name,
      }
    case "vertex_ai":
      return {
        model_provider: "vertex_ai",
        model_name: values.model_name,
        display_name: displayName,
        vertex_model: values.vertex_model,
      }
    default:
      throw new Error(
        `Unsupported cloud provider: ${(values as { provider: string }).provider}`
      )
  }
}

function buildCatalogUpdatePayload(values: CloudCatalogModelFormValues) {
  const displayName = values.display_name?.trim() || null
  switch (values.provider) {
    case "bedrock":
      return {
        model_provider: "bedrock" as const,
        display_name: displayName,
        inference_profile_id: values.inference_profile_id || null,
        model_id: values.model_id || null,
        use_converse: values.use_converse,
      }
    case "azure_openai":
      return {
        model_provider: "azure_openai" as const,
        display_name: displayName,
        deployment_name: values.deployment_name,
      }
    case "azure_ai":
      return {
        model_provider: "azure_ai" as const,
        display_name: displayName,
        azure_ai_model_name: values.azure_ai_model_name,
      }
    case "vertex_ai":
      return {
        model_provider: "vertex_ai" as const,
        display_name: displayName,
        vertex_model: values.vertex_model,
      }
    default:
      throw new Error(
        `Unsupported cloud provider: ${(values as { provider: string }).provider}`
      )
  }
}

function getCloudProviderLabel(provider: CloudCatalogProvider): string {
  switch (provider) {
    case "bedrock":
      return "AWS Bedrock"
    case "azure_openai":
      return "Azure OpenAI"
    case "azure_ai":
      return "Azure AI"
    case "vertex_ai":
      return "Google Vertex AI"
  }
}

type ModelSelection = {
  source_id: string | null
  model_provider: string
  model_name: string
}

interface ModelCatalogEntry {
  id: string
  source_id: string | null
  source_name: string | null
  source_type: string
  model_provider: string
  model_name: string
  metadata: Record<string, unknown> | null
  base_url: string | null
  enabled: boolean
  organization_id?: string | null
  matched_base_model?: string | null
  matched_base_model_source?: ModelMatchSource | null
  matched_entry?: ModelMatchCandidateRead | null
  suggested_match?: ModelMatchCandidateRead | null
  readiness_message?: string | null
  runtime_target_configured?: boolean
}

interface BuiltInCatalogEntry extends ModelCatalogEntry {
  enableable?: boolean
  ready?: boolean
  credential_provider?: string | null
  credential_label?: string | null
  credentials_configured?: boolean
  metadata_display_name?: string | null
  bedrock_subscription_status?: BedrockSubscriptionStatus | null
}

type BedrockSubscriptionStatus = BedrockSubscriptionRead["status"]

const BEDROCK_SUBSCRIPTION_LABELS: Record<
  BedrockSubscriptionStatus,
  string | null
> = {
  subscribed: "Subscribed",
  not_subscribed: "Not subscribed",
  pending: "Subscription pending",
  not_authorized: "Not authorized",
  unavailable: "Unavailable in region",
  error: "Subscription error",
  unknown: null,
}

const BEDROCK_SUBSCRIBABLE_STATUSES: ReadonlySet<BedrockSubscriptionStatus> =
  new Set(["not_subscribed", "error", "unknown"])

function getBedrockSubscriptionStatus(
  metadata: Record<string, unknown> | null | undefined
): BedrockSubscriptionStatus | null {
  const subscription = metadata?.bedrock_subscription
  if (!subscription || typeof subscription !== "object") {
    return null
  }
  const status = (subscription as Record<string, unknown>).status
  return typeof status === "string" && status in BEDROCK_SUBSCRIPTION_LABELS
    ? (status as BedrockSubscriptionStatus)
    : null
}

function BedrockSubscriptionBadge({
  status,
}: {
  status: BedrockSubscriptionStatus
}) {
  const label = BEDROCK_SUBSCRIPTION_LABELS[status]
  if (!label) {
    return null
  }
  return (
    <Badge
      className={cn(
        "shrink-0 font-medium",
        status === "subscribed" &&
          "border-emerald-500/40 text-emerald-700 dark:text-emerald-400",
        status === "pending" &&
          "border-amber-500/40 text-amber-700 dark:text-amber-400",
        (status === "not_subscribed" ||
          status === "not_authorized" ||
          status === "error") &&
          "border-red-500/40 text-red-600 dark:text-red-400",
        status === "unavailable" && "text-muted-foreground"
      )}
      variant="outline"
    >
      {label}
    </Badge>
  )
}

interface BuiltInProviderConnection {
  provider: string
  label: string
  source_type: string
  credentials_configured: boolean
  base_url?: string | null
  runtime_target?: string | null
  discovery_status: string
  last_refreshed_at?: string | null
  last_error?: string | null
  discovered_models: BuiltInCatalogEntry[]
}

interface CustomSourceRead {
  id: string
  type: string
  flavor?: string | null
  display_name: string
  base_url?: string | null
  api_key_configured: boolean
  api_key_header?: string | null
  api_version?: string | null
  discovery_status: string
  last_refreshed_at?: string | null
  last_error?: string | null
}

interface CustomSourceCard extends CustomSourceRead {
  models: ModelCatalogEntry[]
  provider: AgentCustomProviderRead
}

function getModelSelectionKey(selection: {
  source_id?: string | null
  model_provider?: string | null
  model_name?: string | null
}): string {
  return `${selection.source_id ?? "platform"}::${selection.model_provider ?? ""}::${selection.model_name ?? ""}`
}

function toModelSelection(
  model: Pick<ModelCatalogEntry, "source_id" | "model_provider" | "model_name">
): ModelSelection {
  return {
    source_id: model.source_id ?? null,
    model_provider: model.model_provider,
    model_name: model.model_name,
  }
}

function normalizeOptional(value: string | null | undefined): string | null {
  if (value == null) {
    return null
  }
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : null
}

function parseCustomHeaders(
  value: string | null | undefined
): Record<string, string> | null {
  const trimmed = value?.trim()
  if (!trimmed) {
    return null
  }
  return JSON.parse(trimmed) as Record<string, string>
}

function formatDateTime(value?: string | null): string {
  if (!value) {
    return "Never"
  }
  return new Date(value).toLocaleString()
}

function formatStatus(value?: string | null): string {
  if (!value) {
    return "Unknown"
  }
  return value
    .split(/[_\s]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ")
}

/**
 * Display order for built-in providers. Providers missing from this list are
 * appended after it in their API order.
 */
const PROVIDER_DISPLAY_ORDER: readonly string[] = [
  "openai",
  "anthropic",
  "bedrock",
  "azure_openai",
  "azure_ai",
  "gemini",
  "vertex_ai",
  "mistral",
  "ollama",
  "vllm",
  "litellm",
  "openrouter",
]

/**
 * Built-in providers that expose an OpenAI-compatible `/models` endpoint and
 * support re-discovering their catalog from the org credentials.
 */
const GATEWAY_PROVIDERS: ReadonlySet<string> = new Set([
  "ollama",
  "vllm",
  "litellm",
  "openrouter",
])

function isGatewayProvider(provider: string): boolean {
  return GATEWAY_PROVIDERS.has(provider)
}

function supportsModelRefresh(provider: string): boolean {
  return isGatewayProvider(provider) || provider === "bedrock"
}

function providerDisplayRank(provider: string, fallbackIndex: number): number {
  const index = PROVIDER_DISPLAY_ORDER.indexOf(provider)
  if (index === -1) {
    return PROVIDER_DISPLAY_ORDER.length + fallbackIndex
  }
  return index
}

function getProviderDisplayLabel(provider: string): string {
  if (isCloudCatalogProvider(provider)) {
    return getCloudProviderLabel(provider)
  }

  switch (provider) {
    case "anthropic":
      return "Anthropic"
    case "gemini":
      return "Google Gemini"
    case "mistral":
      return "Mistral AI"
    case "openai":
      return "OpenAI"
    case "ollama":
      return "Ollama"
    case "vllm":
      return "vLLM"
    case "litellm":
      return "LiteLLM"
    case "openrouter":
      return "OpenRouter"
    case "custom-model-provider":
      return "Custom"
    default:
      return formatStatus(provider)
  }
}

function normalizeSourceName(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/[\s_-]+/g, "")
}

function getCustomSourceTypeLabel(type: string): string {
  switch (type) {
    case "manual_custom":
      return "Manual custom"
    case "openai_compatible_gateway":
      return "OpenAI-compatible"
    default:
      return type.replaceAll("_", " ")
  }
}

function getCustomSourceFlavorLabel(flavor?: string | null): string | null {
  if (!flavor) {
    return null
  }
  switch (flavor) {
    case "generic_openai_compatible":
      return "Generic OpenAI-compatible"
    case "ollama":
      return "Ollama"
    case "vllm":
      return "vLLM"
    case "manual":
      return "Manual"
    default:
      return flavor.replaceAll("_", " ")
  }
}

function getMetadataNumber(metadata: unknown, key: string): number | null {
  if (!metadata || typeof metadata !== "object") {
    return null
  }
  const value = (metadata as Record<string, unknown>)[key]
  return typeof value === "number" && Number.isFinite(value) ? value : null
}

function getMetadataString(metadata: unknown, key: string): string | null {
  if (!metadata || typeof metadata !== "object") {
    return null
  }
  const value = (metadata as Record<string, unknown>)[key]
  return typeof value === "string" && value.trim() ? value : null
}

function formatTokenCount(value: number | null): string {
  if (value == null) {
    return "n/a"
  }
  return new Intl.NumberFormat("en-US", {
    maximumFractionDigits: 1,
    notation: "compact",
  }).format(value)
}

function getModelContextLabel(model: { metadata?: unknown | null }): string {
  return formatTokenCount(getMetadataNumber(model.metadata, "max_input_tokens"))
}

function getModelOutputLabel(model: { metadata?: unknown | null }): string {
  return formatTokenCount(
    getMetadataNumber(model.metadata, "max_output_tokens") ??
      getMetadataNumber(model.metadata, "max_tokens")
  )
}

function getModelModeLabel(model: { metadata?: unknown | null }): string {
  return getMetadataString(model.metadata, "mode") ?? "n/a"
}

function getModelLabel(model: Pick<ModelCatalogEntry, "model_name">): string {
  return model.model_name
}

/** Row labels keyed by catalog ID: a display name shared by several rows stays on the shortest model ID. */
function getModelRowLabels(
  models: readonly BuiltInCatalogEntry[]
): Map<string, string> {
  const ownerByName = new Map<string, string>()
  for (const model of models) {
    const name = model.metadata_display_name?.trim()
    const owner = name ? ownerByName.get(name) : undefined
    if (
      name &&
      (owner === undefined ||
        model.model_name.length < owner.length ||
        (model.model_name.length === owner.length && model.model_name < owner))
    ) {
      ownerByName.set(name, model.model_name)
    }
  }
  return new Map(
    models.map((model) => {
      const name = model.metadata_display_name?.trim()
      const label =
        name && ownerByName.get(name) === model.model_name
          ? name
          : model.model_name
      return [model.id, label]
    })
  )
}

function getCustomSourceModelTitle(
  model: Pick<ModelCatalogEntry, "model_name" | "metadata">
): string {
  return (
    getMetadataString(model.metadata, "display_name") ??
    getMetadataString(model.metadata, "name") ??
    model.model_name
  )
}

function getModelSourceLabel(
  model: Pick<ModelCatalogEntry, "source_id" | "source_name" | "model_provider">
): string {
  return (
    model.source_name ??
    (model.source_id ? "Custom" : getProviderDisplayLabel(model.model_provider))
  )
}

function getCustomSourceIconId(
  source: Pick<CustomSourceRead, "type" | "flavor">
): string {
  switch (source.flavor) {
    case "ollama":
      return "ollama"
    case "vllm":
      return "vllm"
    case "manual":
      return "manual-custom-source"
    default:
      return source.type === "manual_custom" ? "manual-custom-source" : "custom"
  }
}

function inferCustomSourceFlavor(
  provider: Pick<AgentCustomProviderRead, "base_url" | "display_name">
): string | null {
  const candidates = [provider.display_name, provider.base_url ?? ""].map(
    normalizeSourceName
  )

  if (candidates.some((candidate) => candidate.includes("ollama"))) {
    return "ollama"
  }
  if (candidates.some((candidate) => candidate.includes("vllm"))) {
    return "vllm"
  }
  return null
}

function canEnableBuiltInCatalogModel(model: BuiltInCatalogEntry): boolean {
  return (
    model.enabled ||
    (typeof model.enableable === "boolean"
      ? model.enableable
      : typeof model.ready === "boolean"
        ? model.ready
        : true)
  )
}

function ProviderMetaPill({
  active = false,
  children,
}: {
  active?: boolean
  children: ReactNode
}) {
  return (
    <span
      className={cn(
        "inline-flex h-7 items-center rounded-md border px-2.5 text-xs font-medium",
        active
          ? "border-border bg-muted/50 text-foreground"
          : "border-border/60 bg-background text-muted-foreground"
      )}
    >
      {children}
    </span>
  )
}

function getProviderDialogDefaults(
  provider: AgentCustomProviderRead | null
): CustomProviderFormValues {
  if (!provider) {
    return DEFAULT_CUSTOM_PROVIDER_VALUES
  }
  return {
    displayName: provider.display_name,
    baseUrl: provider.base_url ?? "",
    apiKeyHeader: provider.api_key_header ?? "",
    apiKey: "",
    customHeadersJson: "",
    passthrough: provider.passthrough,
  }
}

function buildProviderCreatePayload(
  values: CustomProviderFormValues
): AgentCustomProviderCreate {
  return {
    display_name: values.displayName.trim(),
    base_url: normalizeOptional(values.baseUrl),
    api_key_header: normalizeOptional(values.apiKeyHeader),
    api_key: normalizeOptional(values.apiKey),
    custom_headers: parseCustomHeaders(values.customHeadersJson),
    passthrough: values.passthrough,
  }
}

function buildProviderUpdatePayload(
  values: CustomProviderFormValues
): AgentCustomProviderUpdate {
  const payload: AgentCustomProviderUpdate = {
    display_name: values.displayName.trim(),
    base_url: normalizeOptional(values.baseUrl),
    api_key_header: normalizeOptional(values.apiKeyHeader),
    passthrough: values.passthrough,
  }

  const apiKey = normalizeOptional(values.apiKey)
  if (apiKey) {
    payload.api_key = apiKey
  }
  const customHeaders = parseCustomHeaders(values.customHeadersJson)
  if (customHeaders) {
    payload.custom_headers = customHeaders
  }

  return payload
}

async function fetchAllProviders(): Promise<AgentCustomProviderRead[]> {
  const items: AgentCustomProviderRead[] = []
  let cursor: string | undefined

  do {
    const response = await listCustomProviders({
      cursor,
      limit: CURSOR_PAGE_SIZE,
    })
    items.push(...response.items)
    cursor = response.next_cursor ?? undefined
  } while (cursor)

  return items
}

async function fetchAllCatalogEntries(): Promise<AgentCatalogRead[]> {
  const items: AgentCatalogRead[] = []
  let cursor: string | undefined

  do {
    const response = await listCatalog({
      cursor,
      limit: CURSOR_PAGE_SIZE,
    })
    items.push(...response.items)
    cursor = response.next_cursor ?? undefined
  } while (cursor)

  return items
}

async function fetchAllEnabledModels(): Promise<AgentModelAccessRead[]> {
  const items: AgentModelAccessRead[] = []
  let cursor: string | undefined

  do {
    const response = await listEnabledModels({
      cursor,
      limit: CURSOR_PAGE_SIZE,
    })
    items.push(...response.items)
    cursor = response.next_cursor ?? undefined
  } while (cursor)

  return items
}

function CustomProviderDialog({
  provider,
  open,
  onOpenChange,
}: {
  provider: AgentCustomProviderRead | null
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const queryClient = useQueryClient()
  const form = useForm<CustomProviderFormValues>({
    resolver: zodResolver(customProviderSchema),
    mode: "onBlur",
    defaultValues: getProviderDialogDefaults(provider),
  })

  const [advancedOpen, setAdvancedOpen] = useState(false)
  const hasCustomHeadersError = !!form.formState.errors.customHeadersJson

  useEffect(() => {
    form.reset(getProviderDialogDefaults(provider))
    setAdvancedOpen(false)
  }, [form, provider, open])

  useEffect(() => {
    if (hasCustomHeadersError) {
      setAdvancedOpen(true)
    }
  }, [hasCustomHeadersError])

  const saveMutation = useMutation({
    mutationFn: async (values: CustomProviderFormValues) => {
      if (provider) {
        return await updateCustomProvider({
          providerId: provider.id,
          requestBody: buildProviderUpdatePayload(values),
        })
      }
      return await createCustomProvider({
        requestBody: buildProviderCreatePayload(values),
      })
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["organization", "agent-providers"],
      })
      onOpenChange(false)
      toast({
        title: provider ? "Custom source updated" : "Custom source created",
        description: provider
          ? "Saved the custom source configuration."
          : "Created the custom source.",
      })
    },
    onError: (error: ApiError) => {
      toast({
        title: provider ? "Update failed" : "Create failed",
        description:
          getApiErrorDetail(error) ?? "Unable to save the custom source.",
        variant: "destructive",
      })
    },
  })

  const validateMutation = useMutation({
    mutationFn: async (values: CustomProviderFormValues) =>
      await validateCustomProviderConnection({
        requestBody: buildProviderCreatePayload(values),
      }),
    onSuccess: (result) => {
      toast({
        title: result.valid ? "Connection looks good" : "Connection failed",
        description: result.valid
          ? "The provider responded successfully."
          : "The provider did not respond successfully.",
        variant: result.valid ? "default" : "destructive",
      })
    },
    onError: (error: ApiError) => {
      toast({
        title: "Connection test failed",
        description:
          getApiErrorDetail(error) ?? "Unable to validate the custom source.",
        variant: "destructive",
      })
    },
  })

  async function handleValidate() {
    const valid = await form.trigger()
    if (!valid) {
      if (form.formState.errors.customHeadersJson) {
        setAdvancedOpen(true)
      }
      return
    }
    await validateMutation.mutateAsync(form.getValues())
  }

  async function handleSubmit(values: CustomProviderFormValues) {
    await saveMutation.mutateAsync(values)
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg" className="sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle>
            {provider ? "Edit custom source" : "Add custom source"}
          </DialogTitle>
          <DialogDescription>
            Configure a user-defined OpenAI-compatible endpoint. Discovery reads
            the source&apos;s <code>/models</code> endpoint.
          </DialogDescription>
        </DialogHeader>

        <Form {...form}>
          <form
            onSubmit={form.handleSubmit(handleSubmit, () => {
              if (form.formState.errors.customHeadersJson) setAdvancedOpen(true)
            })}
            className="flex min-h-0 flex-1 flex-col"
          >
            <DialogBody>
              <FormField
                control={form.control}
                name="displayName"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Name</FormLabel>
                    <FormControl>
                      <Input {...field} placeholder="Local gateway" />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="baseUrl"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Base URL</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        placeholder="http://localhost:11434/v1"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <div className="space-y-2">
                <div className="grid gap-4 sm:grid-cols-2">
                  <FormField
                    control={form.control}
                    name="apiKeyHeader"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Auth header</FormLabel>
                        <FormControl>
                          <Input {...field} placeholder="Authorization" />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name="apiKey"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Auth value</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            type="password"
                            placeholder={
                              provider
                                ? "Leave blank to keep saved value"
                                : "sk-••••••••"
                            }
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                </div>
                <p className="text-muted-foreground text-xs">
                  Defaults to{" "}
                  <code className="bg-muted rounded px-1 py-0.5 font-mono">
                    Authorization: Bearer &lt;value&gt;
                  </code>{" "}
                  if no header is set.
                </p>
              </div>

              <FormField
                control={form.control}
                name="passthrough"
                render={({ field }) => (
                  <FormItem className="flex items-center justify-between gap-4 rounded-md border p-3">
                    <div className="space-y-1">
                      <FormLabel className="text-sm">
                        Passthrough mode
                      </FormLabel>
                      <FormDescription>
                        Recommended for bring-your-own gateways (LiteLLM, vLLM,
                        etc.). Skips Tracecat&apos;s transforms and forwards
                        requests directly to your endpoint.
                      </FormDescription>
                    </div>
                    <FormControl>
                      <Switch
                        checked={field.value}
                        onCheckedChange={field.onChange}
                      />
                    </FormControl>
                  </FormItem>
                )}
              />

              <Collapsible open={advancedOpen} onOpenChange={setAdvancedOpen}>
                <CollapsibleTrigger className="text-muted-foreground hover:text-foreground flex items-center gap-1 text-sm [&[data-state=open]>svg]:rotate-180">
                  <ChevronDown className="size-4 transition-transform duration-200" />
                  Advanced
                </CollapsibleTrigger>
                <CollapsibleContent>
                  <div className="pt-3">
                    <FormField
                      control={form.control}
                      name="customHeadersJson"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>Additional headers</FormLabel>
                          <FormControl>
                            <Textarea
                              {...field}
                              className="min-h-28 font-mono text-xs"
                              placeholder='{"X-Custom-Header":"value"}'
                            />
                          </FormControl>
                          <FormDescription>
                            Optional JSON object of extra static headers sent on
                            every request. Use this for non-auth headers not
                            covered by the API key above. Saving new JSON
                            replaces the saved value.
                          </FormDescription>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>
                </CollapsibleContent>
              </Collapsible>
            </DialogBody>
            <DialogFooter>
              <Button
                size="sm"
                type="button"
                variant="outline"
                disabled={saveMutation.isPending || validateMutation.isPending}
                onClick={() => void handleValidate()}
              >
                {validateMutation.isPending ? (
                  <Loader2 className="mr-2 size-4 animate-spin" />
                ) : null}
                Test connection
              </Button>
              <Button
                size="sm"
                type="submit"
                disabled={saveMutation.isPending || validateMutation.isPending}
              >
                {saveMutation.isPending ? (
                  <Loader2 className="mr-2 size-4 animate-spin" />
                ) : null}
                {provider ? "Save source" : "Add source"}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  )
}

function ModelMatchStatusRow({
  disabled,
  model,
  onClearMatch,
  onConfirmMatch,
  onOpenMatchPicker,
}: {
  disabled: boolean
  model: ModelCatalogEntry
  onClearMatch?: (model: ModelCatalogEntry) => Promise<void>
  onConfirmMatch?: (model: ModelCatalogEntry, matchId: string) => Promise<void>
  onOpenMatchPicker?: (model: ModelCatalogEntry) => void
}) {
  const [confirmPending, setConfirmPending] = useState(false)
  const [clearPending, setClearPending] = useState(false)

  if (model.matched_base_model) {
    const matchLabel = model.matched_entry
      ? getMatchCandidateLabel(model.matched_entry)
      : model.matched_base_model
    const pricingSummary = model.matched_entry
      ? formatMatchPricingSummary(model.matched_entry)
      : null
    return (
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span>
          Matched:{" "}
          <span className="font-medium text-foreground">{matchLabel}</span>
          {pricingSummary ? ` · ${pricingSummary}` : ""}
        </span>
        {onOpenMatchPicker ? (
          <Button
            className="h-6 px-2 text-xs"
            disabled={disabled || clearPending}
            onClick={() => onOpenMatchPicker(model)}
            size="sm"
            type="button"
            variant="outline"
          >
            Change match
          </Button>
        ) : null}
        {onClearMatch ? (
          <Button
            className="h-6 px-2 text-xs"
            disabled={disabled || clearPending}
            onClick={async () => {
              setClearPending(true)
              try {
                await onClearMatch(model)
              } finally {
                setClearPending(false)
              }
            }}
            size="sm"
            type="button"
            variant="ghost"
          >
            {clearPending ? (
              <Loader2 className="mr-1 size-3 animate-spin" />
            ) : null}
            Clear
          </Button>
        ) : null}
      </div>
    )
  }

  if (model.suggested_match) {
    const suggestion = model.suggested_match
    return (
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span>
          Suggested:{" "}
          <span className="font-medium text-foreground">
            {getMatchCandidateLabel(suggestion)}
          </span>{" "}
          · {formatMatchPricingSummary(suggestion)}
        </span>
        {onConfirmMatch ? (
          <Button
            className="h-6 px-2 text-xs"
            disabled={disabled || confirmPending}
            onClick={async () => {
              setConfirmPending(true)
              try {
                await onConfirmMatch(model, suggestion.match_id)
              } finally {
                setConfirmPending(false)
              }
            }}
            size="sm"
            type="button"
            variant="secondary"
          >
            {confirmPending ? (
              <Loader2 className="mr-1 size-3 animate-spin" />
            ) : null}
            Confirm
          </Button>
        ) : null}
        {onOpenMatchPicker ? (
          <Button
            className="h-6 px-2 text-xs"
            disabled={disabled || confirmPending}
            onClick={() => onOpenMatchPicker(model)}
            size="sm"
            type="button"
            variant="outline"
          >
            Choose
          </Button>
        ) : null}
      </div>
    )
  }

  return (
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
      <span>Unmatched · unpriced</span>
      {onOpenMatchPicker ? (
        <Button
          className="h-6 px-2 text-xs"
          disabled={disabled}
          onClick={() => onOpenMatchPicker(model)}
          size="sm"
          type="button"
          variant="outline"
        >
          Match model
        </Button>
      ) : null}
    </div>
  )
}

function CustomSourceModelRow({
  disabled,
  model,
  onClearMatch,
  onConfirmMatch,
  onOpenMatchPicker,
  onToggle,
}: {
  disabled: boolean
  model: ModelCatalogEntry
  onClearMatch: (model: ModelCatalogEntry) => Promise<void>
  onConfirmMatch: (model: ModelCatalogEntry, matchId: string) => Promise<void>
  onOpenMatchPicker: (model: ModelCatalogEntry) => void
  onToggle: (model: ModelCatalogEntry) => Promise<void>
}) {
  const title = getCustomSourceModelTitle(model)
  const showModelName = title !== model.model_name
  const contextLabel = getModelContextLabel(model)
  const outputLabel = getModelOutputLabel(model)
  const modeLabel = getModelModeLabel(model)
  const sourceLabel = getModelSourceLabel(model)
  const detailParts = [
    sourceLabel,
    showModelName ? model.model_name : null,
    modeLabel !== "n/a" ? modeLabel : null,
  ].filter(Boolean)
  const capabilityParts = [
    contextLabel !== "n/a" ? `${contextLabel} ctx` : null,
    outputLabel !== "n/a" ? `${outputLabel} out` : null,
  ].filter(Boolean)

  return (
    <div className="flex flex-col gap-3 rounded-lg border p-4 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
      <div className="min-w-0 space-y-1.5">
        <div className="flex flex-wrap items-center gap-2">
          <p className="truncate text-sm font-medium">{title}</p>
          <Badge variant="outline">{model.model_provider}</Badge>
          {model.base_url ? <Badge variant="outline">Custom URL</Badge> : null}
        </div>
        {detailParts.length ? (
          <p className="truncate text-xs text-muted-foreground">
            {detailParts.join(" · ")}
          </p>
        ) : null}
        {capabilityParts.length ? (
          <p className="truncate text-xs text-muted-foreground">
            {capabilityParts.join(" · ")}
          </p>
        ) : null}
        <ModelMatchStatusRow
          disabled={disabled}
          model={model}
          onClearMatch={onClearMatch}
          onConfirmMatch={onConfirmMatch}
          onOpenMatchPicker={onOpenMatchPicker}
        />
      </div>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            aria-label="Model actions"
            disabled={disabled}
            size="icon"
            type="button"
            variant="ghost"
          >
            <MoreVertical className="size-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          <DropdownMenuItem
            onSelect={() => {
              void onToggle(model)
            }}
          >
            {model.enabled ? "Disable" : "Enable"}
          </DropdownMenuItem>
          <DropdownMenuItem
            onSelect={() => {
              onOpenMatchPicker(model)
            }}
          >
            {model.matched_base_model ? "Change match..." : "Match model..."}
          </DropdownMenuItem>
          {model.matched_base_model ? (
            <DropdownMenuItem
              onSelect={() => {
                void onClearMatch(model)
              }}
            >
              Clear match
            </DropdownMenuItem>
          ) : null}
          <DropdownMenuItem
            onSelect={async () => {
              try {
                await navigator.clipboard.writeText(model.id)
                toast({
                  title: "Copied",
                  description: `Catalog ID ${model.id} copied to clipboard.`,
                })
              } catch {
                toast({
                  title: "Copy failed",
                  description:
                    "Could not copy the catalog ID to your clipboard.",
                  variant: "destructive",
                })
              }
            }}
          >
            Copy catalog ID
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  )
}

function ProviderAllowlistModelRow({
  canManageModels,
  disabled,
  label,
  model,
  showCapabilityColumns,
  onClearMatch,
  onConfirmMatch,
  onOpenMatchPicker,
  onToggle,
  onEdit,
  onDelete,
  onSubscribe,
}: {
  canManageModels: boolean
  disabled: boolean
  label: string
  model: BuiltInCatalogEntry
  showCapabilityColumns: boolean
  onClearMatch?: (model: ModelCatalogEntry) => Promise<void>
  onConfirmMatch?: (model: ModelCatalogEntry, matchId: string) => Promise<void>
  onOpenMatchPicker?: (model: ModelCatalogEntry) => void
  onToggle: (model: ModelCatalogEntry) => Promise<void>
  onEdit?: (model: BuiltInCatalogEntry) => void
  onDelete?: (model: BuiltInCatalogEntry) => void
  onSubscribe?: (model: BuiltInCatalogEntry) => Promise<void>
}) {
  const [subscribePending, setSubscribePending] = useState(false)
  const subscriptionStatus = model.bedrock_subscription_status ?? null
  const canSubscribe =
    canManageModels &&
    onSubscribe !== undefined &&
    model.organization_id != null &&
    model.credentials_configured === true &&
    subscriptionStatus !== null &&
    BEDROCK_SUBSCRIBABLE_STATUSES.has(subscriptionStatus)
  const canEnable = canEnableBuiltInCatalogModel(model)
  const statusMessage = model.readiness_message
  const isCloudCatalogModel = isCloudCatalogProvider(model.model_provider)
  const isOrgScoped = model.organization_id != null
  const supportsModelMatch = isOrgScoped && !isCloudCatalogModel
  const showOverflowMenu =
    (isOrgScoped && isCloudCatalogModel && (onEdit || onDelete)) ||
    (supportsModelMatch && canManageModels && onOpenMatchPicker !== undefined)

  return (
    <div className="border-b border-border/40 py-3 last:border-b-0">
      <div
        className={cn(
          "grid gap-3 sm:items-center sm:gap-4",
          showCapabilityColumns
            ? canManageModels
              ? "sm:grid-cols-[minmax(0,1fr)_88px_88px_7rem_2rem]"
              : "sm:grid-cols-[minmax(0,1fr)_88px_88px_2rem]"
            : canManageModels
              ? "sm:grid-cols-[minmax(0,1fr)_7rem_2rem]"
              : "sm:grid-cols-[minmax(0,1fr)_2rem]"
        )}
      >
        <div className="min-w-0 space-y-1">
          <div className="flex min-w-0 items-center gap-2">
            <p
              className="min-w-0 truncate text-sm font-medium"
              title={model.model_name}
            >
              {label}
            </p>
            {subscriptionStatus ? (
              <BedrockSubscriptionBadge status={subscriptionStatus} />
            ) : null}
            {canSubscribe ? (
              <Button
                className="h-6 shrink-0 px-2 text-xs"
                disabled={disabled || subscribePending}
                onClick={async () => {
                  setSubscribePending(true)
                  try {
                    await onSubscribe(model)
                  } finally {
                    setSubscribePending(false)
                  }
                }}
                size="sm"
                variant="outline"
              >
                {subscribePending ? (
                  <Loader2 className="mr-1 size-3 animate-spin" />
                ) : null}
                Subscribe
              </Button>
            ) : null}
          </div>
          {showCapabilityColumns ? (
            <p className="text-xs text-muted-foreground sm:hidden">
              {getModelContextLabel(model)} ctx {"·"}{" "}
              {getModelOutputLabel(model)} out
            </p>
          ) : null}
          {statusMessage ? (
            <p className="text-xs text-muted-foreground">{statusMessage}</p>
          ) : null}
          {supportsModelMatch ? (
            <ModelMatchStatusRow
              disabled={disabled || !canManageModels}
              model={model}
              onClearMatch={canManageModels ? onClearMatch : undefined}
              onConfirmMatch={canManageModels ? onConfirmMatch : undefined}
              onOpenMatchPicker={
                canManageModels ? onOpenMatchPicker : undefined
              }
            />
          ) : null}
        </div>
        {showCapabilityColumns ? (
          <>
            <p className="hidden text-right text-xs text-muted-foreground sm:block">
              {getModelContextLabel(model)}
            </p>
            <p className="hidden text-right text-xs text-muted-foreground sm:block">
              {getModelOutputLabel(model)}
            </p>
          </>
        ) : null}
        {canManageModels ? (
          <div className="flex items-center justify-center">
            <Button
              className="w-24"
              disabled={disabled || !canEnable}
              onClick={() => {
                void onToggle(model)
              }}
              size="sm"
              variant={model.enabled ? "secondary" : "outline"}
            >
              {model.enabled ? "Disallow" : "Allow"}
            </Button>
          </div>
        ) : null}
        <div className="flex items-center justify-end">
          {showOverflowMenu ? (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  aria-label="Model actions"
                  disabled={disabled}
                  size="icon"
                  type="button"
                  variant="ghost"
                >
                  <MoreVertical className="size-4" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                {supportsModelMatch && onOpenMatchPicker ? (
                  <DropdownMenuItem onSelect={() => onOpenMatchPicker(model)}>
                    {model.matched_base_model
                      ? "Change match..."
                      : "Match model..."}
                  </DropdownMenuItem>
                ) : null}
                {supportsModelMatch &&
                model.matched_base_model &&
                onClearMatch ? (
                  <DropdownMenuItem
                    onSelect={() => {
                      void onClearMatch(model)
                    }}
                  >
                    Clear match
                  </DropdownMenuItem>
                ) : null}
                {onEdit ? (
                  <DropdownMenuItem onSelect={() => onEdit(model)}>
                    Edit
                  </DropdownMenuItem>
                ) : null}
                {onDelete ? (
                  <DropdownMenuItem onSelect={() => onDelete(model)}>
                    Delete
                  </DropdownMenuItem>
                ) : null}
              </DropdownMenuContent>
            </DropdownMenu>
          ) : null}
        </div>
      </div>
    </div>
  )
}

function ProviderConnectionItem({
  canManageModels,
  disabled,
  enabledCount,
  isExpanded,
  onAddCatalogModel,
  onClearModelMatch,
  onConfigureProvider,
  onConfirmModelMatch,
  onDeleteCatalogModel,
  onDeleteCredentials,
  onDisableAllModels,
  onEditCatalogModel,
  onEnableAllModels,
  onExpandedChange,
  onOpenModelMatchPicker,
  onRefreshModels,
  onSubscribeModel,
  onToggleModel,
  provider,
  refreshPending = false,
}: {
  canManageModels: boolean
  disabled: boolean
  enabledCount: number
  isExpanded: boolean
  onAddCatalogModel?: (provider: string) => void
  onClearModelMatch?: (model: ModelCatalogEntry) => Promise<void>
  onConfigureProvider: (provider: string) => void
  onConfirmModelMatch?: (
    model: ModelCatalogEntry,
    matchId: string
  ) => Promise<void>
  onRefreshModels?: (provider: string) => void
  onSubscribeModel?: (model: BuiltInCatalogEntry) => Promise<void>
  refreshPending?: boolean
  onDeleteCatalogModel?: (model: BuiltInCatalogEntry) => void
  onDeleteCredentials: (provider: string, label: string) => Promise<void>
  onDisableAllModels: (provider: string, label: string) => Promise<void>
  onEditCatalogModel?: (model: BuiltInCatalogEntry) => void
  onEnableAllModels: (provider: string, label: string) => Promise<void>
  onExpandedChange: (expanded: boolean) => void
  onOpenModelMatchPicker?: (model: ModelCatalogEntry) => void
  onToggleModel: (model: ModelCatalogEntry) => Promise<void>
  provider: BuiltInProviderConnection
}) {
  const [catalogQueryInput, setCatalogQueryInput] = useState("")
  const [allowAllOverride, setAllowAllOverride] = useState<boolean | null>(null)
  const [enabledCountOverride, setEnabledCountOverride] = useState<
    number | null
  >(null)
  const [isWhitelistMode, setIsWhitelistMode] = useState(false)
  const [catalogQuery] = useDebounce(catalogQueryInput.trim(), 250)

  const allProviderModels = provider.discovered_models
  const providerModels = useMemo(() => {
    if (!catalogQuery) {
      return allProviderModels
    }
    const normalizedQuery = catalogQuery.toLowerCase()
    return allProviderModels.filter((model) => {
      const sourceName = getModelSourceLabel(model)
      return (
        model.model_name.toLowerCase().includes(normalizedQuery) ||
        model.metadata_display_name?.toLowerCase().includes(normalizedQuery) ||
        model.model_provider.toLowerCase().includes(normalizedQuery) ||
        sourceName.toLowerCase().includes(normalizedQuery)
      )
    })
  }, [allProviderModels, catalogQuery])
  // Labels come from the unfiltered list so a search never changes them.
  const rowLabels = useMemo(
    () => getModelRowLabels(allProviderModels),
    [allProviderModels]
  )

  useEffect(() => {
    setCatalogQueryInput("")
    setAllowAllOverride(null)
    setEnabledCountOverride(null)
    setIsWhitelistMode(false)
  }, [provider.provider])

  const selectableProviderModelCount = allProviderModels.filter((model) =>
    canEnableBuiltInCatalogModel(model)
  ).length
  const enabledSelectableProviderCount = enabledCountOverride ?? enabledCount
  const allSelectableAllowed =
    selectableProviderModelCount > 0 &&
    enabledSelectableProviderCount === selectableProviderModelCount
  const allowAllChecked =
    !isWhitelistMode && (allowAllOverride ?? allSelectableAllowed)
  const showCapabilityColumns = !isCloudCatalogProvider(provider.provider)
  const subtitle = provider.credentials_configured
    ? provider.base_url || provider.runtime_target
      ? [provider.base_url, provider.runtime_target].filter(Boolean).join(" · ")
      : "Connected"
    : "Not connected"

  return (
    <RbacListItem
      actions={
        <div className="flex flex-wrap items-center justify-end gap-2">
          {provider.credentials_configured ? (
            <ProviderMetaPill active={enabledSelectableProviderCount > 0}>
              {enabledSelectableProviderCount} enabled
            </ProviderMetaPill>
          ) : null}
          {onRefreshModels && provider.credentials_configured ? (
            <Button
              disabled={disabled || refreshPending}
              onClick={() => onRefreshModels(provider.provider)}
              size="sm"
              variant="outline"
            >
              {refreshPending ? (
                <Loader2 className="mr-2 size-3.5 animate-spin" />
              ) : null}
              Refresh models
            </Button>
          ) : null}
          {onAddCatalogModel && provider.credentials_configured ? (
            <Button
              disabled={disabled}
              onClick={() => onAddCatalogModel(provider.provider)}
              size="sm"
              variant="outline"
            >
              Add model
            </Button>
          ) : null}
          <Button
            onClick={() => onConfigureProvider(provider.provider)}
            size="sm"
            variant="outline"
          >
            {provider.credentials_configured ? "Configure" : "Connect"}
          </Button>
        </div>
      }
      badges={null}
      icon={
        <ProviderIcon
          className="size-8 rounded-md"
          providerId={getProviderIconId(provider.provider)}
        />
      }
      isExpanded={isExpanded}
      onExpandedChange={onExpandedChange}
      reserveExpandSpace
      subtitle={subtitle}
      title={provider.label}
    >
      <div className="space-y-4">
        {provider.credentials_configured ? (
          <div className="flex flex-wrap gap-2">
            <Button
              onClick={() => {
                void onDeleteCredentials(provider.provider, provider.label)
              }}
              size="sm"
              variant="outline"
            >
              Disconnect
            </Button>
          </div>
        ) : (
          <div className="rounded-lg border border-dashed px-4 py-4">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
              <div className="space-y-1">
                <p className="text-sm font-medium">Connect {provider.label}</p>
                <p className="text-xs text-muted-foreground">
                  Use the Connect action above to add organization credentials
                  before these models can be enabled for organization use.
                </p>
              </div>
            </div>
          </div>
        )}

        {provider.last_error ? (
          <div className="rounded-md border border-destructive/40 px-3 py-2 text-sm text-destructive">
            {provider.last_error}
          </div>
        ) : null}

        {canManageModels ? (
          <div className="rounded-lg border px-4 py-3">
            <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
              <div className="space-y-1">
                <p className="text-sm font-medium">Model access</p>
                <p className="text-xs text-muted-foreground">
                  {allowAllChecked
                    ? `All selectable ${provider.label} models are allowed. Turn this off to manage a whitelist.`
                    : `Use a whitelist to choose which ${provider.label} models can appear in default-model and preset selection.`}
                </p>
              </div>
              <div className="flex items-center gap-3">
                <span
                  className={cn(
                    "text-xs font-medium",
                    allowAllChecked
                      ? "text-foreground"
                      : "text-muted-foreground"
                  )}
                >
                  Allow all
                </span>
                <Switch
                  checked={allowAllChecked}
                  disabled={
                    disabled ||
                    !provider.credentials_configured ||
                    !selectableProviderModelCount
                  }
                  onCheckedChange={(checked) => {
                    if (checked) {
                      setIsWhitelistMode(false)
                      setAllowAllOverride(true)
                      setEnabledCountOverride(selectableProviderModelCount)
                      void onEnableAllModels(
                        provider.provider,
                        provider.label
                      ).catch(() => {
                        setAllowAllOverride(null)
                        setEnabledCountOverride(null)
                      })
                      return
                    }
                    setIsWhitelistMode(true)
                    setAllowAllOverride(false)
                    setEnabledCountOverride(0)
                    void onDisableAllModels(
                      provider.provider,
                      provider.label
                    ).catch(() => {
                      setIsWhitelistMode(false)
                      setAllowAllOverride(null)
                      setEnabledCountOverride(null)
                    })
                  }}
                  size="md"
                />
              </div>
            </div>
            <div className="mt-3 flex flex-wrap gap-2">
              <ProviderMetaPill active={enabledSelectableProviderCount > 0}>
                {selectableProviderModelCount
                  ? `${enabledSelectableProviderCount} of ${selectableProviderModelCount} models enabled`
                  : provider.credentials_configured
                    ? "No selectable models available"
                    : "Connect to manage platform models"}
              </ProviderMetaPill>
            </div>
          </div>
        ) : null}

        {provider.credentials_configured ? (
          <div className="space-y-3">
            <div className="flex items-center gap-2">
              <Input
                className="focus-visible:ring-0 focus-visible:ring-offset-0"
                onChange={(event) => {
                  setCatalogQueryInput(event.target.value)
                }}
                placeholder={`Search ${provider.label} models`}
                value={catalogQueryInput}
              />
              {catalogQueryInput.trim() ? (
                <Button
                  onClick={() => {
                    setCatalogQueryInput("")
                  }}
                  size="sm"
                  type="button"
                  variant="ghost"
                >
                  Clear
                </Button>
              ) : null}
            </div>
            {providerModels.length ? (
              <ScrollArea className="h-96 rounded-lg border">
                <div className="px-4">
                  <div
                    className={cn(
                      "hidden gap-4 border-b border-border/40 py-3 text-[11px] font-medium uppercase tracking-wide text-muted-foreground sm:grid",
                      showCapabilityColumns
                        ? canManageModels
                          ? "grid-cols-[minmax(0,1fr)_88px_88px_7rem_2rem]"
                          : "grid-cols-[minmax(0,1fr)_88px_88px_2rem]"
                        : canManageModels
                          ? "grid-cols-[minmax(0,1fr)_7rem_2rem]"
                          : "grid-cols-[minmax(0,1fr)_2rem]"
                    )}
                  >
                    <span>Model</span>
                    {showCapabilityColumns ? (
                      <>
                        <span className="text-right">Context</span>
                        <span className="text-right">Output</span>
                      </>
                    ) : null}
                    {canManageModels ? (
                      <span className="text-center">Access</span>
                    ) : null}
                    <span aria-hidden="true" />
                  </div>
                  {providerModels.map((model) => (
                    <ProviderAllowlistModelRow
                      canManageModels={canManageModels}
                      disabled={disabled}
                      key={getModelSelectionKey(toModelSelection(model))}
                      label={rowLabels.get(model.id) ?? model.model_name}
                      model={model}
                      onClearMatch={onClearModelMatch}
                      onConfirmMatch={onConfirmModelMatch}
                      onDelete={onDeleteCatalogModel}
                      onEdit={onEditCatalogModel}
                      onOpenMatchPicker={onOpenModelMatchPicker}
                      onSubscribe={onSubscribeModel}
                      showCapabilityColumns={showCapabilityColumns}
                      onToggle={async (nextModel) => {
                        const nextCountDelta = nextModel.enabled ? -1 : 1
                        setAllowAllOverride(null)
                        setEnabledCountOverride((current) =>
                          Math.min(
                            selectableProviderModelCount ||
                              Number.POSITIVE_INFINITY,
                            Math.max(
                              0,
                              (current ?? enabledCount) + nextCountDelta
                            )
                          )
                        )
                        try {
                          await onToggleModel(nextModel)
                        } catch {
                          setEnabledCountOverride(null)
                        }
                      }}
                    />
                  ))}
                </div>
              </ScrollArea>
            ) : (
              <div className="rounded-md border border-dashed px-3 py-4 text-sm text-muted-foreground">
                {catalogQueryInput.trim()
                  ? `No ${provider.label} models matched this search.`
                  : "No selectable models are currently available for this provider."}
              </div>
            )}
          </div>
        ) : (
          <div className="rounded-md border border-dashed px-3 py-4 text-sm text-muted-foreground">
            Connect this provider, then allow the platform models your
            organization should be able to choose.
          </div>
        )}
      </div>
    </RbacListItem>
  )
}

interface CloudCatalogModelDialogProps {
  provider: CloudCatalogProvider | null
  entry: AgentCatalogRead | null
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * Create or edit an org-scoped cloud catalog entry for Bedrock, Azure OpenAI,
 * Azure AI, or Vertex AI.
 */
function CloudCatalogModelDialog({
  provider,
  entry,
  open,
  onOpenChange,
}: CloudCatalogModelDialogProps) {
  const queryClient = useQueryClient()
  const activeProvider = provider ?? "bedrock"
  const form = useForm<CloudCatalogModelFormValues>({
    resolver: zodResolver(cloudCatalogModelSchema),
    mode: "onBlur",
    defaultValues: buildCloudCatalogDefaults(activeProvider, entry),
  })

  useEffect(() => {
    if (!open || !provider) {
      return
    }
    form.reset(buildCloudCatalogDefaults(provider, entry))
  }, [form, provider, entry, open])

  const saveMutation = useMutation({
    mutationFn: async (values: CloudCatalogModelFormValues) => {
      if (entry) {
        return await updateCatalogEntry({
          catalogId: entry.id,
          requestBody: buildCatalogUpdatePayload(values),
        })
      }
      return await createCatalogEntry({
        requestBody: buildCatalogCreatePayload(values),
      })
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: ["organization", "agent-catalog"],
      })
      onOpenChange(false)
      toast({
        title: entry ? "Model updated" : "Model added",
        description: entry
          ? "Saved the catalog entry."
          : "Added the catalog entry.",
      })
    },
    onError: (error: ApiError) => {
      toast({
        title: entry ? "Update failed" : "Add failed",
        description:
          getApiErrorDetail(error) ?? "Unable to save the catalog entry.",
        variant: "destructive",
      })
    },
  })

  async function handleSubmit(values: CloudCatalogModelFormValues) {
    await saveMutation.mutateAsync(values)
  }

  if (!provider) {
    return null
  }

  const label = getCloudProviderLabel(provider)
  const isEdit = entry !== null

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg" className="sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle>
            {isEdit ? `Edit ${label} model` : `Add ${label} model`}
          </DialogTitle>
          <DialogDescription>
            {provider === "bedrock"
              ? "Reference a Bedrock inference profile or a direct model ID."
              : provider === "azure_openai"
                ? "Map a catalog entry to an Azure OpenAI deployment."
                : provider === "azure_ai"
                  ? "Map a catalog entry to an Azure AI model name."
                  : "Map a catalog entry to a Vertex AI model."}
          </DialogDescription>
        </DialogHeader>

        <Form {...form}>
          <form
            onSubmit={form.handleSubmit(handleSubmit)}
            className="flex min-h-0 flex-1 flex-col"
          >
            <DialogBody>
              <FormField
                control={form.control}
                name="model_name"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Model name</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        disabled={isEdit}
                        placeholder="e.g. claude-sonnet-4"
                      />
                    </FormControl>
                    <FormDescription>
                      Catalog identifier exposed to presets and default-model
                      selection. Cannot be changed after creation.
                    </FormDescription>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="display_name"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Display name</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        value={field.value ?? ""}
                        placeholder="Optional friendly label"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              {provider === "bedrock" ? (
                <>
                  <FormField
                    control={form.control}
                    name="inference_profile_id"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Inference profile ID</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            value={field.value ?? ""}
                            placeholder="us.anthropic.claude-sonnet-4-20250514-v1:0"
                          />
                        </FormControl>
                        <FormDescription>
                          Required for newer models. Provide either this or a
                          direct model ID.
                        </FormDescription>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name="model_id"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Model ID</FormLabel>
                        <FormControl>
                          <Input
                            {...field}
                            value={field.value ?? ""}
                            placeholder="anthropic.claude-3-haiku-20240307-v1:0"
                          />
                        </FormControl>
                        <FormDescription>
                          Direct model ID for older on-demand models.
                        </FormDescription>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name="use_converse"
                    render={({ field }) => (
                      <FormItem className="flex items-center justify-between gap-4 rounded-md border p-3">
                        <div className="space-y-1">
                          <FormLabel className="text-sm">
                            Use Converse API
                          </FormLabel>
                          <FormDescription>
                            Force the Bedrock Converse API instead of
                            InvokeModel. Enable this for models that require the
                            Converse API.
                          </FormDescription>
                        </div>
                        <FormControl>
                          <Switch
                            checked={field.value}
                            onCheckedChange={field.onChange}
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </>
              ) : null}

              {provider === "azure_openai" ? (
                <FormField
                  control={form.control}
                  name="deployment_name"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>Deployment name</FormLabel>
                      <FormControl>
                        <Input {...field} placeholder="gpt-4o" />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
              ) : null}

              {provider === "azure_ai" ? (
                <FormField
                  control={form.control}
                  name="azure_ai_model_name"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>Azure AI model name</FormLabel>
                      <FormControl>
                        <Input {...field} placeholder="claude-sonnet-4-5" />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
              ) : null}

              {provider === "vertex_ai" ? (
                <FormField
                  control={form.control}
                  name="vertex_model"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>Vertex model</FormLabel>
                      <FormControl>
                        <Input {...field} placeholder="gemini-3-flash" />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
              ) : null}
            </DialogBody>
            <DialogFooter>
              <Button size="sm" type="submit" disabled={saveMutation.isPending}>
                {saveMutation.isPending ? (
                  <Loader2 className="mr-2 size-4 animate-spin" />
                ) : null}
                {isEdit ? "Save model" : "Add model"}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  )
}

/**
 * Organization agent settings using the `feat/llm-provider-v2` layout, backed
 * by the current backend and OpenAPI surface.
 */
export function OrgSettingsAgentForm() {
  const queryClient = useQueryClient()
  const { hasEntitlement } = useEntitlements()
  const agentAddonsEnabled = hasEntitlement("agent_addons")
  const [credentialsProvider, setCredentialsProvider] = useState<string | null>(
    null
  )
  const [editingProvider, setEditingProvider] =
    useState<AgentCustomProviderRead | null>(null)
  const [deletingProvider, setDeletingProvider] =
    useState<AgentCustomProviderRead | null>(null)
  const [expandedProvider, setExpandedProvider] = useState<string | null>(null)
  const [customProviderDialogOpen, setCustomProviderDialogOpen] =
    useState(false)
  const [cloudModelDialog, setCloudModelDialog] = useState<{
    provider: CloudCatalogProvider
    entry: AgentCatalogRead | null
  } | null>(null)
  const [deletingCatalogEntry, setDeletingCatalogEntry] =
    useState<AgentCatalogRead | null>(null)
  const [matchingCatalogEntry, setMatchingCatalogEntry] =
    useState<MatchableCatalogRow | null>(null)

  const { providerConfigs, providerConfigsLoading, providerConfigsError } =
    useProviderCredentialConfigs()
  const { agentSettings, updateAgentSettings, updateAgentSettingsIsPending } =
    useOrgAgentSettings()
  const {
    providersStatus,
    isLoading: providersStatusLoading,
    error: providersStatusError,
  } = useModelProvidersStatus()
  const {
    defaultModelSelection,
    defaultModelLoading,
    defaultModelError,
    updateDefaultModel,
    isUpdating,
  } = useAgentDefaultModel()

  const {
    data: customProviders,
    isLoading: customProvidersLoading,
    error: customProvidersError,
  } = useQuery<AgentCustomProviderRead[], ApiError>({
    queryKey: ["organization", "agent-providers"],
    queryFn: fetchAllProviders,
    retry: retryHandler,
  })

  const {
    data: catalogEntries,
    isLoading: catalogEntriesLoading,
    error: catalogEntriesError,
  } = useQuery<AgentCatalogRead[], ApiError>({
    queryKey: ["organization", "agent-catalog"],
    queryFn: fetchAllCatalogEntries,
    retry: retryHandler,
  })

  const {
    data: enabledAccessRows,
    isLoading: enabledAccessRowsLoading,
    error: enabledAccessRowsError,
  } = useQuery<AgentModelAccessRead[], ApiError>({
    queryKey: ["organization", "agent-model-access"],
    queryFn: fetchAllEnabledModels,
    retry: retryHandler,
  })

  const providerConfigsByProvider = useMemo(
    () =>
      new Map(
        (providerConfigs ?? []).map((providerConfig) => [
          providerConfig.provider,
          providerConfig,
        ])
      ),
    [providerConfigs]
  )

  const orgEnabledAccessRows = useMemo(
    () => (enabledAccessRows ?? []).filter((row) => row.workspace_id === null),
    [enabledAccessRows]
  )
  const enabledCatalogIdToAccess = useMemo(
    () => new Map(orgEnabledAccessRows.map((row) => [row.catalog_id, row])),
    [orgEnabledAccessRows]
  )

  const customProvidersById = useMemo(
    () =>
      new Map(
        (customProviders ?? []).map((provider) => [provider.id, provider])
      ),
    [customProviders]
  )

  const orgEnabledCatalogEntries = useMemo(
    () =>
      (catalogEntries ?? []).filter((entry) =>
        enabledCatalogIdToAccess.has(entry.id)
      ),
    [catalogEntries, enabledCatalogIdToAccess]
  )

  const defaultModelOptions = useMemo(
    () =>
      [...orgEnabledCatalogEntries]
        .sort((left, right) => left.model_name.localeCompare(right.model_name))
        .map((entry) => {
          const customProvider = entry.custom_provider_id
            ? customProvidersById.get(entry.custom_provider_id)
            : null
          const sourceLabel =
            customProvider?.display_name ??
            providerConfigsByProvider.get(entry.model_provider)?.label ??
            entry.model_provider
          return {
            catalog_id: entry.id,
            model_name: entry.model_name,
            model_provider: entry.model_provider,
            source_label: sourceLabel,
            lifecycle: entry.lifecycle,
          }
        }),
    [orgEnabledCatalogEntries, customProvidersById, providerConfigsByProvider]
  )
  const currentDefaultModelOption =
    defaultModelOptions.find(
      (model) => model.catalog_id === defaultModelSelection?.catalog_id
    ) ?? null
  const builtInCatalogEntries = useMemo(
    () =>
      (catalogEntries ?? []).filter(
        (entry) => entry.custom_provider_id === null
      ),
    [catalogEntries]
  )
  const builtInProviders = useMemo(() => {
    const entriesByProvider = new Map<string, AgentCatalogRead[]>()

    for (const entry of builtInCatalogEntries) {
      const current = entriesByProvider.get(entry.model_provider)
      if (current) {
        current.push(entry)
      } else {
        entriesByProvider.set(entry.model_provider, [entry])
      }
    }

    return [...(providerConfigs ?? [])]
      .filter(
        // The custom-model-provider slug has its own dedicated "Custom
        // sources" section below; excluding it from the built-in provider
        // list prevents a duplicate card.
        (providerConfig) => providerConfig.provider !== "custom-model-provider"
      )
      .map((providerConfig, index) => ({ providerConfig, index }))
      .sort(
        (left, right) =>
          providerDisplayRank(left.providerConfig.provider, left.index) -
          providerDisplayRank(right.providerConfig.provider, right.index)
      )
      .map(({ providerConfig }): BuiltInProviderConnection => {
        const credentialsConfigured =
          providersStatus?.[providerConfig.provider] ?? false
        const discoveredModels = [
          ...(entriesByProvider.get(providerConfig.provider) ?? []),
        ]
          // Newest release first; rows without a release date go last.
          .sort(
            (left, right) =>
              getCatalogMetadataString(
                right.model_metadata,
                "release_date"
              ).localeCompare(
                getCatalogMetadataString(left.model_metadata, "release_date")
              ) || left.model_name.localeCompare(right.model_name)
          )
          .map(
            (entry): BuiltInCatalogEntry => ({
              id: entry.id,
              source_id: null,
              source_name:
                providerConfig.label ??
                getProviderDisplayLabel(entry.model_provider),
              source_type:
                entry.organization_id === null ? "platform" : "organization",
              model_provider: entry.model_provider,
              model_name: entry.model_name,
              metadata: entry.model_metadata,
              base_url: null,
              enabled: enabledCatalogIdToAccess.has(entry.id),
              enableable: credentialsConfigured,
              ready: credentialsConfigured,
              credentials_configured: credentialsConfigured,
              credential_provider: providerConfig.provider,
              credential_label: providerConfig.label,
              organization_id: entry.organization_id,
              matched_base_model: entry.matched_base_model,
              matched_base_model_source: entry.matched_base_model_source,
              matched_entry: entry.matched_entry,
              suggested_match: entry.suggested_match,
              metadata_display_name: getCatalogMetadataString(
                entry.model_metadata,
                "display_name"
              ),
              bedrock_subscription_status:
                entry.model_provider === "bedrock"
                  ? getBedrockSubscriptionStatus(entry.model_metadata)
                  : null,
              readiness_message: credentialsConfigured
                ? null
                : "Connect this provider before allowing its platform models.",
            })
          )

        return {
          provider: providerConfig.provider,
          label: providerConfig.label,
          source_type: "platform",
          credentials_configured: credentialsConfigured,
          base_url: null,
          runtime_target: null,
          discovery_status: discoveredModels.length ? "loaded" : "unknown",
          last_refreshed_at: null,
          last_error: null,
          discovered_models: discoveredModels,
        }
      })
  }, [
    enabledCatalogIdToAccess,
    builtInCatalogEntries,
    providerConfigs,
    providersStatus,
  ])
  const builtInProvidersById = useMemo(
    () =>
      new Map(
        builtInProviders.map((provider) => [provider.provider, provider])
      ),
    [builtInProviders]
  )
  const customSourceCards = useMemo(() => {
    const catalogByProviderId = new Map<string, AgentCatalogRead[]>()

    for (const entry of catalogEntries ?? []) {
      if (!entry.custom_provider_id) {
        continue
      }
      const current = catalogByProviderId.get(entry.custom_provider_id)
      if (current) {
        current.push(entry)
      } else {
        catalogByProviderId.set(entry.custom_provider_id, [entry])
      }
    }

    return [...(customProviders ?? [])]
      .sort((left, right) =>
        left.display_name.localeCompare(right.display_name)
      )
      .map((provider): CustomSourceCard => {
        const sourceFlavor = inferCustomSourceFlavor(provider)
        const providerEntries = [
          ...(catalogByProviderId.get(provider.id) ?? []),
        ]
          .sort((left, right) =>
            left.model_name.localeCompare(right.model_name)
          )
          .map(
            (entry): ModelCatalogEntry => ({
              id: entry.id,
              source_id: provider.id,
              source_name: provider.display_name,
              source_type: "openai_compatible_gateway",
              model_provider: entry.model_provider,
              model_name: entry.model_name,
              metadata: entry.model_metadata,
              base_url: provider.base_url,
              enabled: enabledCatalogIdToAccess.has(entry.id),
              organization_id: entry.organization_id,
              matched_base_model: entry.matched_base_model,
              matched_base_model_source: entry.matched_base_model_source,
              matched_entry: entry.matched_entry,
              suggested_match: entry.suggested_match,
            })
          )

        return {
          id: provider.id,
          type: "openai_compatible_gateway",
          flavor: sourceFlavor,
          display_name: provider.display_name,
          base_url: provider.base_url,
          api_key_configured: false,
          api_key_header: provider.api_key_header,
          discovery_status: providerEntries.length ? "loaded" : "unknown",
          last_refreshed_at: provider.last_refreshed_at,
          last_error: null,
          models: providerEntries,
          provider,
        }
      })
  }, [catalogEntries, customProviders, enabledCatalogIdToAccess])

  const pageLoading =
    !providerConfigs &&
    !customProviders &&
    !catalogEntries &&
    !enabledAccessRows &&
    (providerConfigsLoading ||
      providersStatusLoading ||
      customProvidersLoading ||
      catalogEntriesLoading ||
      enabledAccessRowsLoading ||
      defaultModelLoading)

  function invalidateOrganizationAgentQueries() {
    void queryClient.invalidateQueries({
      queryKey: ["organization", "agent-providers"],
    })
    void queryClient.invalidateQueries({
      queryKey: ["organization", "agent-catalog"],
    })
    void queryClient.invalidateQueries({
      queryKey: ["organization", "agent-model-access"],
    })
  }

  function invalidateBuiltInAgentQueries() {
    void queryClient.invalidateQueries({
      queryKey: ["agent-providers-status"],
    })
    void queryClient.invalidateQueries({
      queryKey: ["agent-default-model"],
    })
    void queryClient.invalidateQueries({
      queryKey: ["organization", "agent-model-access"],
    })
  }

  const credentialDeleteMutation = useMutation({
    mutationFn: async (provider: string) =>
      await agentDeleteProviderCredentials({ provider }),
    meta: { suppressErrorToast: true },
    onSuccess: () => {
      invalidateBuiltInAgentQueries()
    },
  })
  const refreshProviderMutation = useMutation({
    mutationFn: async (providerId: string) =>
      await refreshCustomProviderCatalog({ providerId }),
    meta: { suppressErrorToast: true },
    onSuccess: () => {
      invalidateOrganizationAgentQueries()
    },
  })
  const refreshBuiltInProviderMutation = useMutation({
    mutationFn: async (provider: string) =>
      await agentRefreshProviderModels({ provider }),
    meta: { suppressErrorToast: true },
    onSuccess: () => {
      invalidateOrganizationAgentQueries()
      invalidateBuiltInAgentQueries()
    },
  })
  const subscribeBedrockModelMutation = useMutation({
    mutationFn: async (catalogId: string) =>
      await agentSubscribeBedrockModel({ catalogId }),
    meta: { suppressErrorToast: true },
    onSuccess: () => {
      invalidateOrganizationAgentQueries()
      invalidateBuiltInAgentQueries()
    },
  })
  const deleteCustomProviderMutation = useMutation({
    mutationFn: async (providerId: string) =>
      await deleteCustomProvider({ providerId }),
    meta: { suppressErrorToast: true },
    onSuccess: () => {
      invalidateOrganizationAgentQueries()
    },
  })
  const deleteCatalogEntryMutation = useMutation({
    mutationFn: async (catalogId: string) =>
      await deleteCatalogEntry({ catalogId }),
    meta: { suppressErrorToast: true },
    onSuccess: () => {
      invalidateOrganizationAgentQueries()
    },
  })
  const toggleCatalogAccessMutation = useMutation({
    mutationFn: async (model: ModelCatalogEntry) => {
      const existingAccess = enabledCatalogIdToAccess.get(model.id)
      if (existingAccess) {
        await disableModel({ accessId: existingAccess.id })
        return
      }
      await enableModel({
        requestBody: {
          catalog_id: model.id,
        },
      })
    },
    meta: { suppressErrorToast: true },
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: ["organization", "agent-model-access"],
      })
    },
  })
  const bulkCatalogAccessMutation = useMutation({
    mutationFn: async ({
      accessIdsToDisable,
      catalogIdsToEnable,
    }: {
      accessIdsToDisable: string[]
      catalogIdsToEnable: string[]
    }) => {
      if (catalogIdsToEnable.length) {
        await Promise.all(
          catalogIdsToEnable.map(
            async (catalogId) =>
              await enableModel({
                requestBody: {
                  catalog_id: catalogId,
                },
              })
          )
        )
      }
      if (accessIdsToDisable.length) {
        await Promise.all(
          accessIdsToDisable.map(
            async (accessId) => await disableModel({ accessId })
          )
        )
      }
    },
    meta: { suppressErrorToast: true },
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: ["organization", "agent-model-access"],
      })
    },
  })
  const setModelMatchMutation = useMutation({
    mutationFn: async ({
      catalogId,
      matchId,
    }: {
      catalogId: string
      matchId: string
    }) => {
      return await setCatalogModelMatch({
        catalogId,
        requestBody: { match_id: matchId },
      })
    },
    meta: { suppressErrorToast: true },
    onSuccess: (_data, variables) => {
      void queryClient.invalidateQueries({
        queryKey: ["organization", "agent-catalog"],
      })
      void queryClient.invalidateQueries({
        queryKey: ["organization", "agent-model-access"],
      })
      void queryClient.invalidateQueries({
        queryKey: [
          "organization",
          "agent-catalog",
          variables.catalogId,
          "model-match",
        ],
      })
    },
  })
  const clearModelMatchMutation = useMutation({
    mutationFn: async (catalogId: string) => {
      return await clearCatalogModelMatch({ catalogId })
    },
    meta: { suppressErrorToast: true },
    onSuccess: (_data, catalogId) => {
      void queryClient.invalidateQueries({
        queryKey: ["organization", "agent-catalog"],
      })
      void queryClient.invalidateQueries({
        queryKey: ["organization", "agent-model-access"],
      })
      void queryClient.invalidateQueries({
        queryKey: ["organization", "agent-catalog", catalogId, "model-match"],
      })
    },
  })

  async function handleConfirmModelMatch(catalogId: string, matchId: string) {
    try {
      const updated = await setModelMatchMutation.mutateAsync({
        catalogId,
        matchId,
      })
      const matchLabel = updated.matched_entry
        ? getMatchCandidateLabel(updated.matched_entry)
        : matchId
      toast({
        title: "Model match confirmed",
        description: `${updated.model_name} now uses ${matchLabel} for pricing and fallback limits.`,
      })
    } catch (error) {
      toast({
        title: "Match failed",
        description:
          getApiErrorDetail(error) ?? "Unable to save the bundled model match.",
        variant: "destructive",
      })
      throw error
    }
  }

  async function handleClearModelMatch(catalogId: string, modelName?: string) {
    try {
      const updated = await clearModelMatchMutation.mutateAsync(catalogId)
      toast({
        title: "Model match cleared",
        description: `${modelName ?? updated.model_name} no longer inherits bundled pricing or limits.`,
      })
    } catch (error) {
      toast({
        title: "Clear failed",
        description:
          getApiErrorDetail(error) ??
          "Unable to clear the bundled model match.",
        variant: "destructive",
      })
      throw error
    }
  }

  async function handleDeleteBuiltInCredentials(
    provider: string,
    label: string
  ) {
    if (
      !window.confirm(
        `Delete the saved ${label} credentials for this organization?`
      )
    ) {
      return
    }

    try {
      await credentialDeleteMutation.mutateAsync(provider)
      toast({
        title: "Credentials deleted",
        description: `${label} credentials were removed.`,
      })
    } catch (error) {
      toast({
        title: `Failed to delete ${label} credentials`,
        description:
          getApiErrorDetail(error) ??
          "Unable to delete the provider credentials.",
        variant: "destructive",
      })
    }
  }

  async function handleDefaultModelChange(catalogId: string) {
    try {
      await updateDefaultModel(catalogId)
      toast({
        title: "Default model updated",
      })
    } catch (error) {
      toast({
        title: "Update failed",
        description:
          getApiErrorDetail(error) ?? "Unable to update the default model.",
        variant: "destructive",
      })
    }
  }

  async function handleModelToggle(model: ModelCatalogEntry) {
    try {
      await toggleCatalogAccessMutation.mutateAsync(model)
    } catch (error) {
      toast({
        title: `Failed to ${model.enabled ? "disable" : "enable"} ${getModelLabel(model)}`,
        description:
          getApiErrorDetail(error) ?? "Unable to update model access.",
        variant: "destructive",
      })
      throw error
    }
  }

  async function handleEnableAllProviderModels(
    providerId: string,
    label: string
  ) {
    const provider = builtInProvidersById.get(providerId)
    if (!provider) {
      return
    }

    const catalogIdsToEnable = provider.discovered_models
      .filter((model) => canEnableBuiltInCatalogModel(model) && !model.enabled)
      .map((model) => model.id)

    try {
      await bulkCatalogAccessMutation.mutateAsync({
        accessIdsToDisable: [],
        catalogIdsToEnable,
      })
      toast({
        title: "Provider access updated",
        description: catalogIdsToEnable.length
          ? `Every selectable ${label} model is now allowed.`
          : `All selectable ${label} models were already allowed.`,
      })
    } catch (error) {
      toast({
        title: `Failed to update ${label} model access`,
        description:
          getApiErrorDetail(error) ?? "Unable to update model access.",
        variant: "destructive",
      })
      throw error
    }
  }

  async function handleDisableAllProviderModels(
    providerId: string,
    label: string
  ) {
    const provider = builtInProvidersById.get(providerId)
    if (!provider) {
      return
    }

    const accessIdsToDisable = provider.discovered_models.flatMap((model) => {
      const access = enabledCatalogIdToAccess.get(model.id)
      return access ? [access.id] : []
    })

    try {
      await bulkCatalogAccessMutation.mutateAsync({
        accessIdsToDisable,
        catalogIdsToEnable: [],
      })
      toast({
        title: "Provider access updated",
        description: accessIdsToDisable.length
          ? `All ${label} models were removed from the allowlist.`
          : `No ${label} models were currently allowed.`,
      })
    } catch (error) {
      toast({
        title: `Failed to update ${label} model access`,
        description:
          getApiErrorDetail(error) ?? "Unable to update model access.",
        variant: "destructive",
      })
      throw error
    }
  }

  async function handleRefreshBuiltInProvider(provider: string) {
    const label = getProviderDisplayLabel(provider)
    try {
      const result = await refreshBuiltInProviderMutation.mutateAsync(provider)
      toast({
        title: `${label} models refreshed`,
        description: `Discovered ${result.models_discovered} models.`,
      })
    } catch (error) {
      toast({
        title: `Failed to refresh ${label} models`,
        description:
          getApiErrorDetail(error) ??
          (provider === "bedrock"
            ? "Unable to list models from AWS Bedrock."
            : "Unable to reach the provider's /models endpoint."),
        variant: "destructive",
      })
    }
  }

  async function handleSubscribeBedrockModel(model: BuiltInCatalogEntry) {
    if (!model.id) {
      return
    }
    const name = model.metadata_display_name || model.model_name
    try {
      const result = await subscribeBedrockModelMutation.mutateAsync(model.id)
      toast({
        title:
          result.status === "subscribed"
            ? `Subscribed to ${name}`
            : `Subscription requested for ${name}`,
        description:
          result.status === "subscribed"
            ? "The model is ready to use."
            : "AWS can take a few minutes to activate model access.",
      })
    } catch (error) {
      toast({
        title: `Failed to subscribe to ${name}`,
        description:
          getApiErrorDetail(error) ??
          "Check that the AWS credentials allow aws-marketplace:Subscribe.",
        variant: "destructive",
      })
    }
  }

  async function handleRefreshCustomProvider(source: CustomSourceCard) {
    try {
      await refreshProviderMutation.mutateAsync(source.id)
      toast({
        title: "Custom source refreshed",
        description: `Updated ${source.display_name}.`,
      })
    } catch (error) {
      toast({
        title: `Failed to refresh ${source.display_name}`,
        description:
          getApiErrorDetail(error) ??
          "Unable to refresh the custom provider catalog.",
        variant: "destructive",
      })
    }
  }

  async function handleDeleteCustomProvider(provider: AgentCustomProviderRead) {
    try {
      await deleteCustomProviderMutation.mutateAsync(provider.id)
      toast({
        title: "Custom source deleted",
        description: `${provider.display_name} was removed.`,
      })
    } catch (error) {
      toast({
        title: `Failed to delete ${provider.display_name}`,
        description:
          getApiErrorDetail(error) ?? "Unable to delete the custom provider.",
        variant: "destructive",
      })
    }
  }

  function handleProviderCredentialsSaved() {
    invalidateBuiltInAgentQueries()
    toast({
      title: selectedCredentialsConfigured
        ? "Credentials updated"
        : "Provider connected",
      description: "Provider credentials were saved.",
    })
  }

  function handleOpenAddCatalogModel(providerSlug: string) {
    if (!isCloudCatalogProvider(providerSlug)) {
      return
    }
    setCloudModelDialog({ provider: providerSlug, entry: null })
  }

  function handleOpenEditCatalogModel(model: BuiltInCatalogEntry) {
    if (!isCloudCatalogProvider(model.model_provider)) {
      return
    }
    const source = (catalogEntries ?? []).find((entry) => entry.id === model.id)
    if (!source) {
      return
    }
    setCloudModelDialog({
      provider: model.model_provider,
      entry: source,
    })
  }

  function handleOpenDeleteCatalogModel(model: BuiltInCatalogEntry) {
    const source = (catalogEntries ?? []).find((entry) => entry.id === model.id)
    if (!source) {
      return
    }
    setDeletingCatalogEntry(source)
  }

  async function handleConfirmDeleteCatalogEntry(entry: AgentCatalogRead) {
    try {
      await deleteCatalogEntryMutation.mutateAsync(entry.id)
      toast({
        title: "Model deleted",
        description: `Removed ${entry.model_name} from the catalog.`,
      })
    } catch (error) {
      toast({
        title: "Delete failed",
        description:
          getApiErrorDetail(error) ?? "Unable to delete the catalog entry.",
        variant: "destructive",
      })
    } finally {
      setDeletingCatalogEntry(null)
    }
  }

  if (pageLoading) {
    return <CenteredSpinner />
  }

  const pageError =
    providerConfigsError ??
    providersStatusError ??
    customProvidersError ??
    catalogEntriesError ??
    enabledAccessRowsError ??
    defaultModelError
  const providerSectionLoading =
    providerConfigsLoading ||
    providersStatusLoading ||
    catalogEntriesLoading ||
    enabledAccessRowsLoading
  const customSourcesSectionLoading =
    customProvidersLoading || catalogEntriesLoading || enabledAccessRowsLoading
  const defaultModelSectionLoading =
    defaultModelLoading ||
    catalogEntriesLoading ||
    enabledAccessRowsLoading ||
    providersStatusLoading ||
    providerConfigsLoading
  const isSelectionUpdating =
    toggleCatalogAccessMutation.isPending ||
    bulkCatalogAccessMutation.isPending ||
    isUpdating
  const selectedCredentialsConfigured = credentialsProvider
    ? (providersStatus?.[credentialsProvider] ?? false)
    : false

  return (
    <div className="space-y-12">
      {pageError ? (
        <AlertNotification
          level="error"
          message={
            getApiErrorDetail(pageError) ?? "Unable to load agent settings."
          }
        />
      ) : null}

      <section className="space-y-4">
        <div className="space-y-1">
          <h3 className="text-lg font-semibold tracking-tight">
            Default model
          </h3>
          <p className="text-sm text-muted-foreground">
            Choose the organization-wide default from the models enabled for
            this organization.
          </p>
        </div>

        {defaultModelSectionLoading ? (
          <CenteredSpinner />
        ) : !defaultModelOptions.length ? (
          <p className="text-sm text-muted-foreground">
            Enable at least one model below to choose a default.
          </p>
        ) : (
          <Select
            disabled={isSelectionUpdating}
            onValueChange={(catalogId) => {
              if (catalogId === defaultModelSelection?.catalog_id) {
                return
              }
              void handleDefaultModelChange(catalogId)
            }}
            value={currentDefaultModelOption?.catalog_id ?? ""}
          >
            <SelectTrigger className="h-12 px-4 [&>svg]:shrink-0">
              {currentDefaultModelOption ? (
                <div className="flex min-w-0 items-center gap-3 text-left">
                  <ProviderIcon
                    className="size-5 rounded-sm p-0.5"
                    providerId={getProviderIconId(
                      currentDefaultModelOption.model_provider
                    )}
                  />
                  <div className="min-w-0 space-y-0.5">
                    <span className="flex min-w-0 items-center gap-2">
                      <span className="truncate text-sm font-medium text-foreground">
                        {currentDefaultModelOption.model_name}
                      </span>
                      {currentDefaultModelOption.lifecycle ? (
                        <span
                          className="shrink-0 text-xs text-muted-foreground"
                          title={
                            getModelLifecycleNote(
                              currentDefaultModelOption.lifecycle
                            ) ?? undefined
                          }
                        >
                          {getModelLifecycleLabel(
                            currentDefaultModelOption.lifecycle
                          )}
                        </span>
                      ) : null}
                    </span>
                    <span className="block truncate text-xs text-muted-foreground">
                      {currentDefaultModelOption.source_label}
                    </span>
                  </div>
                </div>
              ) : (
                <SelectValue placeholder="Choose a default model" />
              )}
            </SelectTrigger>
            <SelectContent>
              {defaultModelOptions.map((model) => {
                const isSelected =
                  model.catalog_id === defaultModelSelection?.catalog_id

                return (
                  <SelectItem key={model.catalog_id} value={model.catalog_id}>
                    <div className="flex min-w-0 items-start gap-3 py-1">
                      <ProviderIcon
                        className="mt-0.5 size-5 rounded-sm p-0.5"
                        providerId={getProviderIconId(model.model_provider)}
                      />
                      <div className="min-w-0 space-y-1">
                        <div className="flex min-w-0 items-center gap-2">
                          <span className="truncate text-sm font-medium">
                            {model.model_name}
                          </span>
                          {isSelected ? (
                            <span className="shrink-0 text-xs text-muted-foreground">
                              Current default
                            </span>
                          ) : null}
                        </div>
                        <p className="truncate text-xs text-muted-foreground">
                          {model.source_label}
                        </p>
                        {model.lifecycle ? (
                          <p className="truncate text-xs text-muted-foreground">
                            {getModelLifecycleNote(model.lifecycle)}
                          </p>
                        ) : null}
                      </div>
                    </div>
                  </SelectItem>
                )
              })}
            </SelectContent>
          </Select>
        )}

        {isSelectionUpdating ? (
          <p className="text-xs text-muted-foreground">Saving changes…</p>
        ) : null}

        <div className="flex items-center justify-between gap-4">
          <div className="space-y-1">
            <p className="text-sm font-medium">Auto-migrate retired models</p>
            <p className="text-xs text-muted-foreground">
              Runs on a model its provider has retired move to the replacement
              model, if it is enabled. Otherwise they keep the retired model.
            </p>
          </div>
          <Switch
            aria-label="Auto-migrate retired models"
            checked={agentSettings?.agent_auto_migrate_retired_models ?? false}
            disabled={!agentSettings || updateAgentSettingsIsPending}
            onCheckedChange={(checked) => {
              void updateAgentSettings({
                requestBody: { agent_auto_migrate_retired_models: checked },
              })
            }}
          />
        </div>
      </section>

      <section className="space-y-4">
        <div className="flex items-start justify-between gap-4">
          <div className="space-y-1">
            <h3 className="text-lg font-semibold tracking-tight">
              Provider connections
            </h3>
            <p className="text-sm text-muted-foreground">
              Connect a provider, open it, and allow the organization-level
              models your workspaces can draw from.
            </p>
          </div>
        </div>
        <div className="space-y-1">
          <p className="text-xs text-muted-foreground">
            {agentAddonsEnabled
              ? "The platform catalog stays shared, while each workspace can still restrict itself to a smaller subset of the organization-enabled catalog."
              : "Connect providers here. Upgrade to manage which organization-level models are enabled."}
          </p>
        </div>
        <div className="space-y-4">
          {providerSectionLoading ? (
            <CenteredSpinner />
          ) : builtInProviders.length ? (
            <RbacListContainer>
              {builtInProviders.map((provider) => {
                const enabledCount = provider.discovered_models.filter(
                  (model) => model.enabled
                ).length

                const isCloudProvider = isCloudCatalogProvider(
                  provider.provider
                )
                const supportsCatalogAuthoring = isCloudProvider
                const canManageModels = agentAddonsEnabled
                return (
                  <ProviderConnectionItem
                    canManageModels={canManageModels}
                    disabled={
                      isSelectionUpdating || credentialDeleteMutation.isPending
                    }
                    enabledCount={enabledCount}
                    isExpanded={expandedProvider === provider.provider}
                    key={provider.provider}
                    onAddCatalogModel={
                      supportsCatalogAuthoring
                        ? handleOpenAddCatalogModel
                        : undefined
                    }
                    onClearModelMatch={async (model) => {
                      await handleClearModelMatch(model.id, model.model_name)
                    }}
                    onConfigureProvider={setCredentialsProvider}
                    onConfirmModelMatch={async (model, matchId) => {
                      await handleConfirmModelMatch(model.id, matchId)
                    }}
                    onDeleteCatalogModel={
                      supportsCatalogAuthoring
                        ? handleOpenDeleteCatalogModel
                        : undefined
                    }
                    onDeleteCredentials={handleDeleteBuiltInCredentials}
                    onDisableAllModels={handleDisableAllProviderModels}
                    onEditCatalogModel={
                      supportsCatalogAuthoring
                        ? handleOpenEditCatalogModel
                        : undefined
                    }
                    onEnableAllModels={handleEnableAllProviderModels}
                    onExpandedChange={(expanded) => {
                      setExpandedProvider(expanded ? provider.provider : null)
                    }}
                    onOpenModelMatchPicker={setMatchingCatalogEntry}
                    onRefreshModels={
                      supportsModelRefresh(provider.provider)
                        ? handleRefreshBuiltInProvider
                        : undefined
                    }
                    onSubscribeModel={
                      provider.provider === "bedrock"
                        ? handleSubscribeBedrockModel
                        : undefined
                    }
                    onToggleModel={handleModelToggle}
                    provider={provider}
                    refreshPending={refreshBuiltInProviderMutation.isPending}
                  />
                )
              })}
            </RbacListContainer>
          ) : (
            <div className="rounded-md border border-dashed px-3 py-4 text-sm text-muted-foreground">
              No platform providers are available.
            </div>
          )}
        </div>
      </section>

      <section className="space-y-4">
        <div className="flex items-start justify-between gap-4">
          <div className="space-y-1">
            <h3 className="text-lg font-semibold tracking-tight">
              Custom sources
            </h3>
            <p className="text-sm text-muted-foreground">
              Add any other OpenAI-compatible gateway. Ollama, vLLM, LiteLLM,
              and OpenRouter are available as built-in providers above.
            </p>
          </div>
          <Button
            onClick={() => {
              setEditingProvider(null)
              setCustomProviderDialogOpen(true)
            }}
            variant="outline"
          >
            Add custom source
          </Button>
        </div>

        {customSourcesSectionLoading ? (
          <CenteredSpinner />
        ) : customSourceCards.length ? (
          <div className="space-y-4">
            {customSourceCards.map((source) => (
              <Card key={source.id}>
                <CardHeader className="space-y-4">
                  <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
                    <div className="flex items-start gap-3">
                      <ProviderIcon
                        className="size-8 rounded-md"
                        providerId={getCustomSourceIconId(source)}
                      />
                      <div className="space-y-2">
                        <CardTitle>{source.display_name}</CardTitle>
                        <CardDescription>
                          {getCustomSourceTypeLabel(source.type)}
                          {getCustomSourceFlavorLabel(source.flavor)
                            ? ` · ${getCustomSourceFlavorLabel(source.flavor)}`
                            : ""}
                          {` · ${formatStatus(source.discovery_status)}`}
                        </CardDescription>
                      </div>
                    </div>
                    <div className="flex flex-wrap gap-2">
                      <Button
                        disabled={
                          refreshProviderMutation.isPending ||
                          deleteCustomProviderMutation.isPending
                        }
                        onClick={() => {
                          setEditingProvider(source.provider)
                          setCustomProviderDialogOpen(true)
                        }}
                        size="sm"
                        variant="outline"
                      >
                        Edit
                      </Button>
                      <Button
                        disabled={
                          refreshProviderMutation.isPending ||
                          deleteCustomProviderMutation.isPending
                        }
                        onClick={() => {
                          void handleRefreshCustomProvider(source)
                        }}
                        size="sm"
                        variant="outline"
                      >
                        Refresh
                      </Button>
                      <Button
                        disabled={
                          refreshProviderMutation.isPending ||
                          deleteCustomProviderMutation.isPending
                        }
                        onClick={() => setDeletingProvider(source.provider)}
                        size="sm"
                        variant="outline"
                      >
                        Delete
                      </Button>
                    </div>
                  </div>
                  <div className="grid gap-2 text-xs text-muted-foreground sm:grid-cols-2">
                    <p>
                      Last refreshed: {formatDateTime(source.last_refreshed_at)}
                    </p>
                    {source.base_url ? (
                      <p>
                        Base URL:{" "}
                        <span className="font-mono">{source.base_url}</span>
                      </p>
                    ) : null}
                  </div>
                </CardHeader>
                <CardContent className="space-y-4">
                  {source.last_error ? (
                    <div className="rounded-lg border border-destructive/40 p-4 text-sm text-destructive">
                      {source.last_error}
                    </div>
                  ) : null}

                  {!source.base_url ? (
                    <div className="rounded-lg border border-dashed p-4 text-sm text-muted-foreground">
                      Set a base URL before refreshing this custom endpoint.
                    </div>
                  ) : null}

                  {source.models.length ? (
                    <>
                      {!agentAddonsEnabled ? (
                        <div className="rounded-lg border border-dashed p-3 text-xs text-muted-foreground">
                          Upgrade to enable or disable specific source-backed
                          models for presets and defaults.
                        </div>
                      ) : null}
                      {source.models.map((model) => (
                        <CustomSourceModelRow
                          disabled={!agentAddonsEnabled || isSelectionUpdating}
                          key={getModelSelectionKey(toModelSelection(model))}
                          model={model}
                          onClearMatch={async (target) => {
                            await handleClearModelMatch(
                              target.id,
                              target.model_name
                            )
                          }}
                          onConfirmMatch={async (target, matchId) => {
                            await handleConfirmModelMatch(target.id, matchId)
                          }}
                          onOpenMatchPicker={setMatchingCatalogEntry}
                          onToggle={handleModelToggle}
                        />
                      ))}
                    </>
                  ) : (
                    <div className="rounded-lg border border-dashed p-4 text-sm text-muted-foreground">
                      Refresh this source, then enable the entries you want
                      available to presets and defaults.
                    </div>
                  )}
                </CardContent>
              </Card>
            ))}
          </div>
        ) : (
          <Card>
            <CardContent className="flex flex-col items-center justify-center gap-3 py-10 text-center">
              <div className="space-y-1">
                <p className="text-sm font-medium">No custom sources yet</p>
                <p className="text-sm text-muted-foreground">
                  Use custom sources only when you need a user-defined endpoint
                  beyond the platform provider cards and shared platform
                  catalog.
                </p>
              </div>
            </CardContent>
          </Card>
        )}
      </section>

      <AgentCredentialsDialog
        isOpen={credentialsProvider !== null}
        onClose={() => setCredentialsProvider(null)}
        onSuccess={handleProviderCredentialsSaved}
        provider={credentialsProvider}
        providerConfigured={selectedCredentialsConfigured}
      />

      <CustomProviderDialog
        provider={editingProvider}
        open={customProviderDialogOpen}
        onOpenChange={(open) => {
          setCustomProviderDialogOpen(open)
          if (!open) {
            setEditingProvider(null)
          }
        }}
      />

      <AlertDialog
        onOpenChange={(open) => {
          if (!open) {
            setDeletingProvider(null)
          }
        }}
        open={deletingProvider !== null}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete custom source</AlertDialogTitle>
            <AlertDialogDescription>
              {deletingProvider
                ? `Delete ${deletingProvider.display_name} from this organization? Any models discovered from this source will stop being available for selection.`
                : "Delete this custom source from this organization?"}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                if (deletingProvider) {
                  void handleDeleteCustomProvider(deletingProvider)
                }
                setDeletingProvider(null)
              }}
              variant="destructive"
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <CloudCatalogModelDialog
        entry={cloudModelDialog?.entry ?? null}
        onOpenChange={(open) => {
          if (!open) {
            setCloudModelDialog(null)
          }
        }}
        open={cloudModelDialog !== null}
        provider={cloudModelDialog?.provider ?? null}
      />

      <ModelMatchPickerDialog
        entry={matchingCatalogEntry}
        onClear={async (catalogId) => {
          await handleClearModelMatch(
            catalogId,
            matchingCatalogEntry?.model_name
          )
        }}
        onConfirm={handleConfirmModelMatch}
        onOpenChange={(open) => {
          if (!open) {
            setMatchingCatalogEntry(null)
          }
        }}
        open={matchingCatalogEntry !== null}
      />

      <AlertDialog
        onOpenChange={(open) => {
          if (!open) {
            setDeletingCatalogEntry(null)
          }
        }}
        open={deletingCatalogEntry !== null}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete catalog model</AlertDialogTitle>
            <AlertDialogDescription>
              {deletingCatalogEntry
                ? `Delete ${deletingCatalogEntry.model_name} from the catalog? Any workspace access rows for this model will also be removed.`
                : "Delete this catalog entry?"}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={deleteCatalogEntryMutation.isPending}
              onClick={() => {
                if (deletingCatalogEntry) {
                  void handleConfirmDeleteCatalogEntry(deletingCatalogEntry)
                }
              }}
              variant="destructive"
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
