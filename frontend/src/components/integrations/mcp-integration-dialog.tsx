"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import {
  Check,
  ExternalLink,
  Globe2,
  Loader2,
  PlayCircle,
  Plus,
  Server,
  Trash2,
} from "lucide-react"
import React, { useState } from "react"
import { type Resolver, useFieldArray, useForm } from "react-hook-form"
import type {
  MCPConnectionSpec,
  MCPHttpIntegrationCreate,
  MCPIntegrationRead,
  MCPIntegrationUpdate,
  MCPStdioIntegrationCreate,
  MCPToolSummary,
  PlatformMCPCatalogRead,
} from "@/client/types.gen"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import { getMcpProviderIconId, ProviderIcon } from "@/components/icons"
import {
  buildMcpHeaderPatch,
  EMPTY_MCP_HEADER_DRAFT,
  isMcpHeaderDraftDirty,
  type McpHeaderDraft,
  validateMcpHeaderDraft,
} from "@/components/integrations/mcp-header-draft"
import { McpHeadersEditor } from "@/components/integrations/mcp-headers-editor"
import {
  ALLOWED_COMMANDS,
  AUTH_TYPES,
  buildMcpIntegrationFormSchema,
  catalogEntryToFormValues,
  isAllowedCommand,
  MCP_INTEGRATION_FORM_DEFAULTS,
  type MCPIntegrationFormValues,
  missingRequiredHttpHeaderCredentials,
  missingRequiredOAuthClientCredentials,
  SERVER_TYPES,
  urlTypedStdioEnvKeys,
} from "@/components/integrations/mcp-integration-schema"
import { OAuthRedirectUriField } from "@/components/integrations/oauth-redirect-uri-field"
import { TunnelSelect } from "@/components/tunnels/tunnel-select"
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from "@/components/ui/accordion"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button, type ButtonProps } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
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
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { getMcpOAuthConnectErrorDetail } from "@/lib/errors"
import {
  useConnectMcpIntegration,
  useCreateMcpIntegration,
  useDeleteMcpIntegration,
  useGetMcpIntegration,
  useIntegrations,
  useTestMcpConnectionConfig,
  useTestMcpIntegrationConnection,
  useUpdateMcpIntegration,
  useUpdateMcpIntegrationToolPolicies,
} from "@/lib/hooks"
import { findProviderForIntegration, isMcpProvider } from "@/lib/integrations"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const MCP_INTEGRATION_FORM_ID = "mcp-integration-form"

function transportLabel(
  spec: PlatformMCPCatalogRead["connection_spec"] | null | undefined
) {
  return spec?.server_type?.toUpperCase() ?? null
}

function optionIcon(
  spec: PlatformMCPCatalogRead["connection_spec"] | null | undefined
) {
  return spec?.server_type === "stdio" ? Server : Globe2
}

/**
 * Whether a catalog HTTP recipe delegates its server URI to the user.
 *
 * Mirrors the backend resolver: a recipe declaring a `server_uri`-targeted
 * credential (or shipping no URI) accepts any user URI.
 */
function serverUriIsUserSupplied(spec: MCPConnectionSpec) {
  if (spec.server_type !== "http") {
    return false
  }
  if (
    (spec.credentials ?? []).some(
      (credential) => credential.target === "server_uri"
    )
  ) {
    return true
  }
  return !spec.server_uri
}

/**
 * Best-effort catalog option id for a stored integration.
 *
 * The option id is not persisted, so edit mode re-derives it with the same
 * rules the backend resolver applies; an ambiguous row resolves to "" and lets
 * the backend bind it.
 */
function catalogOptionIdForIntegration(
  entry: PlatformMCPCatalogRead | null | undefined,
  integration: MCPIntegrationRead
) {
  const options = entry?.connection_options ?? []
  const matches = options.filter((option) => {
    const spec = option.connection_spec
    if (!spec || spec.server_type !== integration.server_type) {
      return false
    }
    if (spec.server_type !== "http") {
      return true
    }
    if (spec.auth_type !== integration.auth_type) {
      return false
    }
    if (!integration.server_uri || serverUriIsUserSupplied(spec)) {
      return true
    }
    return spec.server_uri === integration.server_uri
  })
  if (matches.length !== 1) {
    return ""
  }
  return matches[0].id
}

function catalogSpecForOption(
  entry: PlatformMCPCatalogRead | null | undefined,
  optionId: string | null | undefined
): MCPConnectionSpec | null {
  if (!entry) {
    return null
  }
  const option = (entry.connection_options ?? []).find(
    (candidate) => candidate.id === optionId
  )
  return option?.connection_spec ?? entry.connection_spec ?? null
}

function hasOAuthClientConfig(spec: MCPConnectionSpec | null | undefined) {
  if (spec?.server_type !== "http" || spec.auth_type !== "OAUTH2") {
    return false
  }
  return (
    (spec.config_fields ?? []).some(
      (field) => field.target === "oauth_client"
    ) ||
    (spec.credentials ?? []).some(
      (credential) => credential.target === "oauth_client"
    )
  )
}

function CatalogEntrySummary({
  entry,
  actions,
}: {
  entry: PlatformMCPCatalogRead
  actions?: React.ReactNode
}) {
  const providerId = getMcpProviderIconId(entry.provider_id ?? entry.slug)
  const transports = Array.from(
    new Set(
      (entry.connection_options?.length
        ? entry.connection_options.map((option) =>
            transportLabel(option.connection_spec)
          )
        : [transportLabel(entry.connection_spec)]
      ).filter(Boolean)
    )
  )

  return (
    <div className="flex items-start gap-3 rounded-md border bg-muted/30 p-3">
      <ProviderIcon providerId={providerId} className="size-9 shrink-0" />
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex min-w-0 items-center gap-2">
          <div className="truncate text-sm font-medium text-foreground">
            {entry.name}
          </div>
          {transports.map((transport) => (
            <Badge
              key={transport}
              variant="outline"
              className="h-4 px-1.5 text-[10px] uppercase tracking-wide"
            >
              {transport}
            </Badge>
          ))}
        </div>
        <p className="line-clamp-2 text-xs leading-5 text-muted-foreground">
          {entry.description}
        </p>
        {entry.docs_url ? (
          <a
            href={entry.docs_url}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex w-fit items-center gap-1 text-xs text-blue-600 hover:underline"
          >
            View docs
            <ExternalLink className="size-3" />
          </a>
        ) : null}
      </div>
      {actions}
    </div>
  )
}

type MCPToolPolicyPatch = {
  enabled?: boolean
  requires_approval?: boolean
}

const STDIO_APPROVAL_UNSUPPORTED_HINT =
  "Approvals are not supported for local (stdio) MCP servers."

function MCPToolPolicyList({
  tools,
  canUpdate,
  approvalsSupported,
  onPolicyChange,
}: {
  tools: MCPToolSummary[]
  canUpdate: boolean
  /**
   * Whether per-tool approval can be enabled for this integration. Stdio
   * (local) MCP servers cannot support approvals because the subprocess lives
   * inside the per-turn sandbox and is gone by the time the approval
   * continuation runs, so the approval toggle is rendered disabled.
   */
  approvalsSupported: boolean
  onPolicyChange: (tool: MCPToolSummary, patch: MCPToolPolicyPatch) => void
}) {
  return (
    <ul className="divide-y divide-border/50">
      {tools.map((tool) => {
        const enabled = tool.enabled !== false
        const requiresApproval = tool.requires_approval === true
        const isMissing = tool.status === "missing"
        const disabled = !canUpdate || isMissing

        return (
          <li
            key={tool.name}
            className="grid gap-3 py-3 sm:grid-cols-[minmax(0,1fr)_auto]"
          >
            <div className="min-w-0 space-y-1">
              <div className="flex min-w-0 items-center gap-2">
                <p className="truncate font-mono text-xs text-foreground">
                  {tool.name}
                </p>
                {isMissing ? (
                  <Badge variant="outline" className="h-5 px-1.5 text-[10px]">
                    Missing
                  </Badge>
                ) : !enabled ? (
                  <Badge variant="outline" className="h-5 px-1.5 text-[10px]">
                    Disabled
                  </Badge>
                ) : requiresApproval ? (
                  <Badge variant="outline" className="h-5 px-1.5 text-[10px]">
                    Approval
                  </Badge>
                ) : null}
              </div>
              {tool.description ? (
                <p className="line-clamp-2 text-xs leading-5 text-muted-foreground">
                  {tool.description}
                </p>
              ) : null}
            </div>
            <div className="grid grid-cols-2 gap-4 sm:flex sm:items-center sm:gap-5">
              <label className="flex items-center justify-between gap-2 text-xs text-muted-foreground sm:justify-start">
                Enabled
                <Switch
                  checked={enabled}
                  disabled={disabled}
                  onCheckedChange={(checked) =>
                    onPolicyChange(tool, { enabled: checked })
                  }
                  aria-label={`Enable ${tool.name}`}
                />
              </label>
              <label className="flex items-center justify-between gap-2 text-xs text-muted-foreground sm:justify-start">
                Approval
                {approvalsSupported ? (
                  <Switch
                    checked={requiresApproval}
                    disabled={disabled || !enabled}
                    onCheckedChange={(checked) =>
                      onPolicyChange(tool, { requires_approval: checked })
                    }
                    aria-label={`Require approval for ${tool.name}`}
                  />
                ) : (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      {/* Wrap in a span so the tooltip still fires while the
                          disabled Switch swallows pointer events. */}
                      <span className="inline-flex">
                        <Switch
                          checked={false}
                          disabled
                          aria-label={`Require approval for ${tool.name}`}
                        />
                      </span>
                    </TooltipTrigger>
                    <TooltipContent>
                      {STDIO_APPROVAL_UNSUPPORTED_HINT}
                    </TooltipContent>
                  </Tooltip>
                )}
              </label>
            </div>
          </li>
        )
      })}
    </ul>
  )
}

export function MCPIntegrationDialog({
  triggerProps,
  mcpIntegrationId,
  onOpenChange,
  onSaved,
  open: controlledOpen,
  hideTrigger = false,
  catalogEntry,
}: {
  triggerProps?: ButtonProps
  mcpIntegrationId?: string | null
  onOpenChange?: (open: boolean) => void
  onSaved?: () => void
  open?: boolean
  hideTrigger?: boolean
  /**
   * When opening from the MCP servers catalog, prefill the create form from the
   * selected entry's connection metadata. Ignored in edit mode.
   */
  catalogEntry?: PlatformMCPCatalogRead | null
}) {
  const workspaceId = useWorkspaceId()
  const isEditMode = Boolean(mcpIntegrationId)
  const { connectMcpIntegration, connectMcpIntegrationIsPending } =
    useConnectMcpIntegration(workspaceId)
  const { createMcpIntegration, createMcpIntegrationIsPending } =
    useCreateMcpIntegration(workspaceId)
  const { updateMcpIntegration, updateMcpIntegrationIsPending } =
    useUpdateMcpIntegration(workspaceId)
  const { updateMcpIntegrationToolPolicies } =
    useUpdateMcpIntegrationToolPolicies(workspaceId)
  const { deleteMcpIntegration, deleteMcpIntegrationIsPending } =
    useDeleteMcpIntegration(workspaceId)
  const { integrations, providers, integrationsIsLoading } =
    useIntegrations(workspaceId)
  const { mcpIntegration, mcpIntegrationIsLoading } = useGetMcpIntegration(
    workspaceId,
    mcpIntegrationId ?? null
  )
  const { testMcpConnectionConfig, testMcpConnectionConfigIsPending } =
    useTestMcpConnectionConfig(workspaceId)
  const {
    testMcpIntegrationConnection,
    testMcpIntegrationConnectionIsPending,
  } = useTestMcpIntegrationConnection(workspaceId)
  const testConnectionIsPending =
    testMcpConnectionConfigIsPending || testMcpIntegrationConnectionIsPending
  const canDelete = useScopeCheck("integration:delete") === true
  const canUpdate = useScopeCheck("integration:update") === true
  const [internalOpen, setInternalOpen] = useState(false)
  const [isEditHydrated, setIsEditHydrated] = useState(false)
  const [catalogOAuthClientIsPending, setCatalogOAuthClientIsPending] =
    useState(false)
  // Edit mode never loads stored header values; it records per-header changes
  // here and leaves the `custom_credentials` form field unused.
  const [headerDraft, setHeaderDraft] = useState<McpHeaderDraft>(
    EMPTY_MCP_HEADER_DRAFT
  )
  const [headerDraftError, setHeaderDraftError] = useState<string | null>(null)
  const open = controlledOpen ?? internalOpen
  const { className: triggerClassName, ...restTriggerProps } =
    triggerProps ?? {}

  // Open dialog when mcpIntegrationId is set (edit mode)
  React.useEffect(() => {
    if (mcpIntegrationId && controlledOpen === undefined) {
      setInternalOpen(true)
    }
  }, [mcpIntegrationId, controlledOpen])

  // The Zod schema needs the catalog's url-typed stdio_env keys, but those come
  // from the connection spec (state), not the form data. Hold the active
  // resolver in a ref and read it at validation time so we can swap it when the
  // selected catalog option changes without re-mounting useForm.
  const resolverRef = React.useRef(zodResolver(buildMcpIntegrationFormSchema()))
  const resolver = React.useCallback<Resolver<MCPIntegrationFormValues>>(
    (values, context, options) => resolverRef.current(values, context, options),
    []
  )
  const form = useForm<MCPIntegrationFormValues>({
    resolver,
    defaultValues: MCP_INTEGRATION_FORM_DEFAULTS,
  })
  const {
    fields: stdioArgFields,
    append: appendStdioArg,
    remove: removeStdioArg,
    replace: replaceStdioArgs,
  } = useFieldArray({
    control: form.control,
    name: "stdio_args",
  })

  const serverType = form.watch("server_type")
  const authType = form.watch("auth_type")
  const oauthSetup = form.watch("oauth_setup")
  const connectionOptionId = form.watch("connection_option_id")

  // Switching API key auth to OAuth drops the stored headers on save, so they
  // are not offered as kept in that case.
  const storedHeaderNames =
    mcpIntegration?.server_type === "http" &&
    !(mcpIntegration.auth_type === "CUSTOM" && authType === "OAUTH2")
      ? (mcpIntegration.custom_header_names ?? [])
      : []
  const headerDraftIsDirty = isMcpHeaderDraftDirty(headerDraft)

  function handleHeaderDraftChange(draft: McpHeaderDraft) {
    setHeaderDraft(draft)
    setHeaderDraftError(null)
  }

  /** Validate the edit-mode header draft, surfacing the first problem inline. */
  function checkHeaderDraft(nextAuthType: string): boolean {
    const error = validateMcpHeaderDraft(headerDraft, storedHeaderNames, {
      required: nextAuthType === "CUSTOM",
    })
    setHeaderDraftError(error)
    return error === null
  }

  const dirtyFields = form.formState.dirtyFields
  const stdioConnectionFieldsAreDirty = Boolean(
    dirtyFields.server_type ||
      dirtyFields.connection_option_id ||
      dirtyFields.stdio_command ||
      dirtyFields.stdio_args ||
      dirtyFields.stdio_env ||
      dirtyFields.timeout
  )
  const stdioTestRequiresSave =
    serverType === "stdio" &&
    (!isEditMode || !mcpIntegrationId || stdioConnectionFieldsAreDirty)
  const stdioTestHint = stdioTestRequiresSave
    ? isEditMode
      ? "Save before testing stdio changes."
      : "Save before testing stdio servers."
    : null

  /**
   * Test the connection. Stdio tests always use the saved integration-scoped
   * endpoint; HTTP can still test dirty form values through the config endpoint.
   */
  async function handleTestConnection() {
    const values = form.getValues()
    if (values.server_type === "stdio") {
      if (mcpIntegrationId && !stdioConnectionFieldsAreDirty) {
        await testMcpIntegrationConnection(mcpIntegrationId)
      }
      return
    }

    const serverUri = values.server_uri?.trim()
    if (!serverUri) {
      void form.trigger("server_uri")
      return
    }
    // For a saved integration without unsaved connection edits, test through
    // the integration-scoped endpoint so a successful probe persists the
    // discovered tools and refreshes the Tools list (matching the "test the
    // connection to discover tools" copy). With dirty connection fields, the
    // stored config no longer reflects what would be saved, so test the form
    // values through the ephemeral config-test endpoint instead; it back-fills
    // secrets the form leaves blank from the saved integration.
    const connectionFieldsAreDirty = Boolean(
      dirtyFields.server_type ||
        dirtyFields.connection_option_id ||
        dirtyFields.server_uri ||
        dirtyFields.auth_type ||
        dirtyFields.oauth_setup ||
        dirtyFields.oauth_integration_id ||
        dirtyFields.tunnel_id ||
        dirtyFields.custom_credentials ||
        dirtyFields.timeout ||
        headerDraftIsDirty
    )
    if (isEditMode && mcpIntegrationId && !connectionFieldsAreDirty) {
      await testMcpIntegrationConnection(mcpIntegrationId)
      return
    }
    if (isEditMode) {
      // Stored headers the draft leaves alone are merged in server-side.
      if (values.auth_type !== "NONE" && !checkHeaderDraft(values.auth_type)) {
        return
      }
      await testMcpConnectionConfig({
        mcp_integration_id: mcpIntegrationId ?? null,
        server_type: "http",
        server_uri: serverUri,
        auth_type: values.auth_type,
        oauth_integration_id:
          values.oauth_integration_id ||
          mcpIntegration?.oauth_integration_id ||
          null,
        tunnel_id: values.tunnel_id || null,
        custom_header_patch:
          values.auth_type === "NONE"
            ? null
            : (buildMcpHeaderPatch(headerDraft, storedHeaderNames) ?? null),
        timeout: values.timeout ?? null,
      })
      return
    }
    // Mirror the save path: an edited-but-empty editor means the user cleared
    // the credentials, so send "" (test without headers) rather than null,
    // which the backend back-fills from the stored secret.
    const trimmedCredentials = values.custom_credentials?.trim() ?? ""
    let customCredentials: string | null = trimmedCredentials || null
    if (!trimmedCredentials && dirtyFields.custom_credentials) {
      customCredentials = ""
    }
    await testMcpConnectionConfig({
      mcp_integration_id: mcpIntegrationId ?? null,
      server_type: "http",
      server_uri: serverUri,
      auth_type: values.auth_type,
      oauth_integration_id:
        values.oauth_integration_id ||
        mcpIntegration?.oauth_integration_id ||
        null,
      tunnel_id: values.tunnel_id || null,
      custom_credentials: customCredentials,
      timeout: values.timeout ?? null,
    })
  }

  async function handleToolPolicyChange(
    tool: MCPToolSummary,
    patch: MCPToolPolicyPatch
  ) {
    if (!mcpIntegrationId) {
      return
    }
    // The switch flips optimistically; the mutation hook rolls back the
    // cached integration and surfaces the API error on failure.
    try {
      await updateMcpIntegrationToolPolicies({
        mcpIntegrationId,
        tools: [
          {
            name: tool.name,
            ...patch,
          },
        ],
      })
    } catch {
      // Handled by the mutation hook.
    }
  }

  const selectedCatalogSpec = catalogSpecForOption(
    catalogEntry,
    connectionOptionId
  )

  // Rebuild the resolver when the selected option's url-typed env keys change,
  // then re-validate stdio_env so any existing error clears/updates. Keyed on a
  // sorted string so the effect is stable across re-renders.
  const urlEnvKeysKey = Array.from(urlTypedStdioEnvKeys(selectedCatalogSpec))
    .sort()
    .join(",")
  React.useEffect(() => {
    const urlEnvKeys = new Set(urlEnvKeysKey ? urlEnvKeysKey.split(",") : [])
    resolverRef.current = zodResolver(
      buildMcpIntegrationFormSchema(urlEnvKeys, {
        customCredentialsRequired: !isEditMode,
      })
    )
    if (form.formState.isSubmitted) {
      void form.trigger("stdio_env")
    }
  }, [urlEnvKeysKey, isEditMode, form])

  const hasCatalogOAuthClient = hasOAuthClientConfig(selectedCatalogSpec)
  // The headers editor lives inside Advanced; open it up front when the
  // catalog row cannot connect without a header value.
  const catalogRequiresHttpHeaders = (
    selectedCatalogSpec?.credentials ?? []
  ).some(
    (credential) => credential.target === "http_header" && credential.required
  )
  const [openSections, setOpenSections] = React.useState<string[]>([])
  React.useEffect(() => {
    if (!open || !catalogRequiresHttpHeaders) {
      return
    }
    setOpenSections((sections) =>
      sections.includes("advanced") ? sections : [...sections, "advanced"]
    )
  }, [open, catalogRequiresHttpHeaders])
  const catalogOptions = catalogEntry?.connection_options ?? []
  const connectedOAuthIntegrations =
    integrations?.filter(
      (int) => int.status === "connected" && !isMcpProvider(int.provider_id)
    ) ?? []

  React.useEffect(() => {
    if (!isEditMode) {
      setIsEditHydrated(true)
      return
    }
    if (open) {
      setIsEditHydrated(false)
    }
  }, [isEditMode, open, mcpIntegrationId])

  // Load integration data when in edit mode
  React.useEffect(() => {
    if (isEditMode && mcpIntegration && !mcpIntegrationIsLoading) {
      if (mcpIntegration.id !== mcpIntegrationId) {
        return
      }
      const hydratedStdioArgs =
        mcpIntegration.stdio_args?.map((arg) => ({ value: arg })) || []
      form.reset({
        name: mcpIntegration.name,
        description: mcpIntegration.description || "",
        server_type: mcpIntegration.server_type,
        server_uri: mcpIntegration.server_uri || "",
        auth_type: mcpIntegration.auth_type,
        oauth_setup: mcpIntegration.oauth_integration_id
          ? "existing_integration"
          : "mcp_discovery",
        oauth_integration_id: mcpIntegration.oauth_integration_id || "",
        tunnel_id: mcpIntegration.tunnel_id || "",
        oauth_client_credentials: "",
        custom_credentials: "", // Don't populate for security
        stdio_command: mcpIntegration.stdio_command || "",
        stdio_args: hydratedStdioArgs,
        stdio_env: "", // Env vars are not returned from API for security
        timeout: mcpIntegration.timeout || 30,
        catalog_slug: catalogEntry?.slug || "",
        connection_option_id: catalogOptionIdForIntegration(
          catalogEntry,
          mcpIntegration
        ),
      })
      // Explicitly sync field-array state; reset() can lag on first mount.
      replaceStdioArgs(hydratedStdioArgs)
      setHeaderDraft(EMPTY_MCP_HEADER_DRAFT)
      setHeaderDraftError(null)
      setIsEditHydrated(true)
    }
  }, [
    isEditMode,
    mcpIntegration,
    mcpIntegrationIsLoading,
    mcpIntegrationId,
    catalogEntry,
    form,
    replaceStdioArgs,
  ])

  // Prefill from a catalog entry when opening in create mode. Keyed on the
  // entry slug so re-opening with a different server re-seeds the form.
  React.useEffect(() => {
    if (isEditMode || !open || !catalogEntry) {
      return
    }
    const defaultOptionId = catalogEntry.connection_options?.[0]?.id
    const values = catalogEntryToFormValues(catalogEntry, defaultOptionId)
    form.reset(values)
    replaceStdioArgs(values.stdio_args)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isEditMode, open, catalogEntry?.slug])

  const resetForm = () => {
    setHeaderDraft(EMPTY_MCP_HEADER_DRAFT)
    setHeaderDraftError(null)
    if (
      isEditMode &&
      mcpIntegration &&
      mcpIntegration.id === mcpIntegrationId
    ) {
      const hydratedStdioArgs =
        mcpIntegration.stdio_args?.map((arg) => ({ value: arg })) || []
      form.reset({
        name: mcpIntegration.name,
        description: mcpIntegration.description || "",
        server_type: mcpIntegration.server_type,
        server_uri: mcpIntegration.server_uri || "",
        auth_type: mcpIntegration.auth_type,
        oauth_setup: mcpIntegration.oauth_integration_id
          ? "existing_integration"
          : "mcp_discovery",
        oauth_integration_id: mcpIntegration.oauth_integration_id || "",
        tunnel_id: mcpIntegration.tunnel_id || "",
        oauth_client_credentials: "",
        custom_credentials: "",
        stdio_command: mcpIntegration.stdio_command || "",
        stdio_args: hydratedStdioArgs,
        stdio_env: "", // Env vars are not returned from API for security
        timeout: mcpIntegration.timeout || 30,
        catalog_slug: catalogEntry?.slug || "",
        connection_option_id: catalogOptionIdForIntegration(
          catalogEntry,
          mcpIntegration
        ),
      })
      replaceStdioArgs(hydratedStdioArgs)
      setIsEditHydrated(true)
    } else {
      form.reset(MCP_INTEGRATION_FORM_DEFAULTS)
      replaceStdioArgs([])
      setIsEditHydrated(false)
    }
  }

  const handleOpenChange = (nextOpen: boolean) => {
    if (controlledOpen === undefined) {
      setInternalOpen(nextOpen)
    }
    onOpenChange?.(nextOpen)
    if (!nextOpen) {
      resetForm()
      setIsEditHydrated(false)
    }
  }

  const onSubmit = async (values: MCPIntegrationFormValues) => {
    let hookHandledError = false
    const editsHttpHeaders =
      isEditMode && values.server_type === "http" && values.auth_type !== "NONE"
    if (editsHttpHeaders && !checkHeaderDraft(values.auth_type)) {
      return
    }
    try {
      // Parse stdio_args list to string array
      const stdioArgs = values.stdio_args
        .map((arg) => arg.value.trim())
        .filter(Boolean)

      // Parse stdio_env from JSON string to object (only for stdio-type servers)
      const stdioEnv =
        values.server_type === "stdio" && values.stdio_env?.trim()
          ? (JSON.parse(values.stdio_env) as Record<string, string>)
          : undefined

      const baseParams = {
        name: values.name.trim(),
        description: values.description?.trim() || undefined,
        timeout: values.timeout,
      }
      const createBaseParams = {
        ...baseParams,
        catalog_slug: values.catalog_slug || undefined,
      }
      const trimmedCustomCredentials = values.custom_credentials?.trim() ?? ""
      let customCredentialsForCreate: string | undefined
      if (values.auth_type !== "NONE" && trimmedCustomCredentials !== "") {
        customCredentialsForCreate = trimmedCustomCredentials
      }

      if (isEditMode && mcpIntegrationId) {
        const params: MCPIntegrationUpdate =
          values.server_type === "stdio"
            ? {
                ...baseParams,
                server_type: "stdio",
                stdio_command: values.stdio_command?.trim() ?? "",
                stdio_args: stdioArgs,
                stdio_env: stdioEnv,
              }
            : {
                ...baseParams,
                server_type: "http",
                server_uri: values.server_uri?.trim() ?? "",
                auth_type: values.auth_type,
                oauth_integration_id:
                  values.auth_type === "OAUTH2" &&
                  values.oauth_setup === "existing_integration" &&
                  values.oauth_integration_id
                    ? values.oauth_integration_id
                    : null,
                tunnel_id: values.tunnel_id || null,
                // Headers the draft does not name keep their stored values.
                custom_header_patch: editsHttpHeaders
                  ? buildMcpHeaderPatch(headerDraft, storedHeaderNames)
                  : undefined,
              }
        hookHandledError = true
        await updateMcpIntegration({
          mcpIntegrationId,
          params,
        })
        hookHandledError = false
      } else {
        if (values.server_type === "stdio") {
          const params: MCPStdioIntegrationCreate = {
            ...createBaseParams,
            server_type: "stdio",
            stdio_command: values.stdio_command?.trim() ?? "",
            stdio_args: stdioArgs.length > 0 ? stdioArgs : undefined,
            stdio_env: stdioEnv,
          }
          hookHandledError = true
          await createMcpIntegration(params)
          hookHandledError = false
        } else {
          const params: MCPHttpIntegrationCreate = {
            ...createBaseParams,
            server_type: "http",
            server_uri: values.server_uri?.trim() ?? "",
            auth_type: values.auth_type,
            oauth_integration_id:
              values.auth_type === "OAUTH2" &&
              values.oauth_setup === "existing_integration" &&
              values.oauth_integration_id
                ? values.oauth_integration_id
                : undefined,
            tunnel_id: values.tunnel_id || undefined,
            custom_credentials: customCredentialsForCreate,
          }
          if (
            values.auth_type === "OAUTH2" &&
            values.oauth_setup === "oauth_client"
          ) {
            if (!catalogEntry) {
              throw new Error(
                "Catalog entry is required for OAuth client setup"
              )
            }
            const spec = catalogSpecForOption(
              catalogEntry,
              values.connection_option_id
            )
            if (spec?.server_type !== "http" || spec.auth_type !== "OAUTH2") {
              throw new Error(
                "Catalog OAuth client setup requires an HTTP OAuth option"
              )
            }
            const oauthClientCredentials =
              values.oauth_client_credentials?.trim() ?? ""
            // Block submission when the spec marks OAuth client credentials as
            // required but the pasted JSON still has empty values; otherwise an
            // empty client_secret is silently dropped and the OAuth callback
            // token exchange fails.
            const missingCredentials = missingRequiredOAuthClientCredentials(
              spec,
              oauthClientCredentials
            )
            if (missingCredentials.length > 0) {
              form.setError("oauth_client_credentials", {
                type: "manual",
                message: `Missing required values: ${missingCredentials.join(", ")}`,
              })
              return
            }
            // Rows like Google SecOps also need required headers alongside
            // the OAuth client; those live in the separate headers editor.
            const missingHeaders = missingRequiredHttpHeaderCredentials(
              spec,
              customCredentialsForCreate ?? ""
            )
            if (missingHeaders.length > 0) {
              form.setError("custom_credentials", {
                type: "manual",
                message: `Missing required values: ${missingHeaders.join(", ")}`,
              })
              return
            }
            setCatalogOAuthClientIsPending(true)
            hookHandledError = true
            // custom_credentials stays the headers JSON; the OAuth client
            // travels in its own field so both can be sent together.
            const result = await connectMcpIntegration({
              ...params,
              oauth_client_credentials: oauthClientCredentials,
            })
            hookHandledError = false
            if (result.auth_url) {
              window.location.href = result.auth_url
              return
            }
            setCatalogOAuthClientIsPending(false)
          } else if (
            values.auth_type === "OAUTH2" &&
            values.oauth_setup === "mcp_discovery" &&
            !params.oauth_integration_id
          ) {
            hookHandledError = true
            const result = await connectMcpIntegration(params)
            hookHandledError = false
            if (result.auth_url) {
              window.location.href = result.auth_url
              return
            }
          } else {
            // Reusing an existing OAuth integration skips /connect entirely,
            // so this is the only place a catalog row's required headers get
            // checked before the row is persisted.
            const missingHeaders = selectedCatalogSpec
              ? missingRequiredHttpHeaderCredentials(
                  selectedCatalogSpec,
                  customCredentialsForCreate ?? ""
                )
              : []
            if (missingHeaders.length > 0) {
              form.setError("custom_credentials", {
                type: "manual",
                message: `Missing required values: ${missingHeaders.join(", ")}`,
              })
              return
            }
            hookHandledError = true
            await createMcpIntegration(params)
            hookHandledError = false
          }
        }
      }
      onSaved?.()
      handleOpenChange(false)
    } catch (error) {
      setCatalogOAuthClientIsPending(false)
      // Error is handled by the hook's onError callback
      console.error(
        `Failed to ${isEditMode ? "update" : "create"} MCP integration:`,
        error
      )
      if (!hookHandledError) {
        toast({
          title: `Failed to ${isEditMode ? "update" : "create"} MCP integration`,
          description: getMcpOAuthConnectErrorDetail(error),
          variant: "destructive",
        })
      }
    }
  }

  const isPending =
    catalogOAuthClientIsPending ||
    connectMcpIntegrationIsPending ||
    createMcpIntegrationIsPending ||
    updateMcpIntegrationIsPending

  // Saved configs persist discovered tools. HTTP can test dirty form values;
  // stdio must be saved before testing because verification runs by row ID.
  const connectionActions = canUpdate ? (
    <div className="flex flex-col items-end gap-1">
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="h-8 shrink-0"
        disabled={testConnectionIsPending || stdioTestRequiresSave}
        title={stdioTestHint ?? undefined}
        onClick={() => void handleTestConnection()}
      >
        {testConnectionIsPending ? (
          <Loader2 className="mr-2 size-4 animate-spin" />
        ) : (
          <PlayCircle className="mr-2 size-4" />
        )}
        Test
      </Button>
      {stdioTestHint ? (
        <p className="text-right text-xs text-muted-foreground">
          {stdioTestHint}
        </p>
      ) : null}
    </div>
  ) : null
  const createConnectionActions =
    !catalogEntry && !isEditMode && connectionActions ? (
      <div className="flex justify-end">{connectionActions}</div>
    ) : null
  const availableToolCount =
    mcpIntegration?.tools?.filter((tool) => tool.status !== "missing").length ??
    0
  const dialogTitle = catalogEntry
    ? `Configure ${catalogEntry.name}`
    : isEditMode
      ? "Edit MCP server"
      : "Add MCP server"
  const dialogDescription = catalogEntry
    ? "Review the catalog defaults and fill in any workspace-specific values."
    : isEditMode
      ? "Update how this MCP server connects from this workspace."
      : "Configure a custom MCP server for this workspace."

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      {!isEditMode && !hideTrigger && (
        <DialogTrigger asChild>
          <Button
            size="sm"
            variant="outline"
            className={cn("h-7 bg-background", triggerClassName)}
            {...restTriggerProps}
          >
            <Plus className="mr-1 h-3.5 w-3.5" />
            Add MCP server
          </Button>
        </DialogTrigger>
      )}
      <DialogContent size="xl" className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>{dialogTitle}</DialogTitle>
          <DialogDescription>{dialogDescription}</DialogDescription>
        </DialogHeader>
        <DialogBody>
          {catalogEntry ? (
            <div className="mb-6">
              <CatalogEntrySummary
                entry={catalogEntry}
                actions={connectionActions}
              />
            </div>
          ) : null}
          {!catalogEntry && isEditMode && mcpIntegration ? (
            <div className="mb-6 flex items-start gap-3 rounded-md border bg-muted/30 p-3">
              <ProviderIcon providerId="custom" className="size-9 shrink-0" />
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex min-w-0 items-center gap-2">
                  <div className="truncate text-sm font-medium text-foreground">
                    {mcpIntegration.name}
                  </div>
                  <Badge
                    variant="outline"
                    className="h-4 px-1.5 text-[10px] uppercase tracking-wide"
                  >
                    {mcpIntegration.server_type}
                  </Badge>
                </div>
                <p className="line-clamp-2 text-xs leading-5 text-muted-foreground">
                  {mcpIntegration.server_uri ??
                    mcpIntegration.stdio_command ??
                    "Custom MCP server"}
                </p>
              </div>
              {connectionActions}
            </div>
          ) : null}
          {(integrationsIsLoading ||
            (isEditMode &&
              (!isEditHydrated ||
                mcpIntegrationIsLoading ||
                mcpIntegration?.id !== mcpIntegrationId))) && (
            <div className="flex items-center justify-center py-8">
              <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
            </div>
          )}
          {!integrationsIsLoading &&
            (!isEditMode ||
              (isEditHydrated &&
                !mcpIntegrationIsLoading &&
                mcpIntegration?.id === mcpIntegrationId)) && (
              <Form {...form}>
                <form
                  id={MCP_INTEGRATION_FORM_ID}
                  className="space-y-5"
                  onSubmit={form.handleSubmit(onSubmit)}
                  noValidate
                >
                  {createConnectionActions}

                  {catalogEntry && catalogOptions.length > 1 ? (
                    <FormField
                      control={form.control}
                      name="connection_option_id"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>Connection option</FormLabel>
                          <FormControl>
                            <div className="grid gap-2 sm:grid-cols-2">
                              {catalogOptions.map((option) => {
                                const Icon = optionIcon(option.connection_spec)
                                const selected = field.value === option.id
                                return (
                                  <button
                                    key={option.id}
                                    type="button"
                                    className={cn(
                                      "flex min-h-20 items-start gap-3 rounded-md border bg-background p-3 text-left transition-colors hover:border-foreground/30",
                                      selected &&
                                        "border-blue-500 bg-blue-50/60 ring-1 ring-blue-500 dark:border-blue-400 dark:bg-blue-950/30 dark:ring-blue-400/70"
                                    )}
                                    onClick={() => {
                                      if (selected) {
                                        return
                                      }
                                      const values = catalogEntryToFormValues(
                                        catalogEntry,
                                        option.id
                                      )
                                      if (isEditMode) {
                                        const currentValues = form.getValues()
                                        const nextValues = {
                                          ...values,
                                          name: currentValues.name,
                                          description:
                                            currentValues.description,
                                          timeout: currentValues.timeout,
                                          catalog_slug:
                                            currentValues.catalog_slug ||
                                            values.catalog_slug,
                                        }
                                        // Keep the saved integration as the
                                        // baseline so switching options marks
                                        // connection fields dirty and Test
                                        // probes the form values, not the
                                        // saved config.
                                        form.reset(nextValues, {
                                          keepDefaultValues: true,
                                        })
                                        replaceStdioArgs(nextValues.stdio_args)
                                      } else {
                                        form.reset(values)
                                        replaceStdioArgs(values.stdio_args)
                                      }
                                    }}
                                  >
                                    <span className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-md border bg-muted/40">
                                      <Icon className="size-4 text-muted-foreground" />
                                    </span>
                                    <span className="min-w-0 flex-1">
                                      <span className="flex items-center gap-2">
                                        <span className="text-sm font-medium text-foreground">
                                          {option.label}
                                        </span>
                                        {transportLabel(
                                          option.connection_spec
                                        ) ? (
                                          <Badge
                                            variant="outline"
                                            className="h-4 px-1.5 text-[10px] uppercase tracking-wide"
                                          >
                                            {transportLabel(
                                              option.connection_spec
                                            )}
                                          </Badge>
                                        ) : null}
                                        {selected ? (
                                          <Check className="ml-auto size-4 text-blue-600 dark:text-blue-300" />
                                        ) : null}
                                      </span>
                                      {option.description ? (
                                        <span className="mt-1 block text-xs leading-5 text-muted-foreground">
                                          {option.description}
                                        </span>
                                      ) : null}
                                    </span>
                                  </button>
                                )
                              })}
                            </div>
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  ) : null}

                  <FormField
                    control={form.control}
                    name="name"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Integration name</FormLabel>
                        <FormControl>
                          <Input placeholder="My MCP Server" {...field} />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name="description"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Description</FormLabel>
                        <FormControl>
                          <Textarea
                            placeholder="Optional description for this MCP integration"
                            {...field}
                          />
                        </FormControl>
                        <FormDescription className="text-xs">
                          Appears in the integrations list for this workspace.
                        </FormDescription>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  {!catalogEntry ? (
                    <FormField
                      control={form.control}
                      name="server_type"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>Server type</FormLabel>
                          <FormControl>
                            <Select
                              value={field.value}
                              onValueChange={field.onChange}
                              disabled={isEditMode}
                            >
                              <SelectTrigger>
                                <SelectValue placeholder="Select server type">
                                  {field.value
                                    ? SERVER_TYPES.find(
                                        (opt) => opt.value === field.value
                                      )?.label
                                    : null}
                                </SelectValue>
                              </SelectTrigger>
                              <SelectContent>
                                {SERVER_TYPES.map((option) => (
                                  <SelectItem
                                    key={option.value}
                                    value={option.value}
                                    textValue={option.label}
                                  >
                                    <div className="flex flex-col gap-1">
                                      <span className="text-sm font-medium">
                                        {option.label}
                                      </span>
                                      <span className="text-xs text-muted-foreground">
                                        {option.description}
                                      </span>
                                    </div>
                                  </SelectItem>
                                ))}
                              </SelectContent>
                            </Select>
                          </FormControl>
                          <FormDescription className="text-xs">
                            {isEditMode
                              ? "Server type cannot be changed after creation."
                              : "Choose how to connect to the MCP server."}
                          </FormDescription>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  ) : null}

                  {/* HTTP-type fields */}
                  {serverType === "http" && (
                    <>
                      <FormField
                        control={form.control}
                        name="server_uri"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>Server URI</FormLabel>
                            <FormControl>
                              <Input
                                placeholder="https://mcp.example.com/mcp"
                                {...field}
                              />
                            </FormControl>
                            <FormDescription className="text-xs">
                              The MCP server endpoint URL. Must use HTTPS
                              (localhost allowed with HTTP).
                            </FormDescription>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                      <FormField
                        control={form.control}
                        name="tunnel_id"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>Use tunnel (optional)</FormLabel>
                            <FormControl>
                              <TunnelSelect
                                by="id"
                                value={field.value}
                                onChange={(next) => field.onChange(next ?? "")}
                                noneLabel="None (direct connection)"
                                className="h-9 text-sm"
                              />
                            </FormControl>
                            <FormDescription className="text-xs">
                              Reach a server in your private network. The
                              server&apos;s host and port must be an allowed
                              target of the tunnel.
                            </FormDescription>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                      {!catalogEntry ? (
                        <FormField
                          control={form.control}
                          name="auth_type"
                          render={({ field }) => (
                            <FormItem>
                              <FormLabel>Authentication type</FormLabel>
                              <FormControl>
                                <Select
                                  value={field.value}
                                  onValueChange={field.onChange}
                                >
                                  <SelectTrigger>
                                    <SelectValue placeholder="Select authentication type">
                                      {field.value
                                        ? AUTH_TYPES.find(
                                            (opt) => opt.value === field.value
                                          )?.label
                                        : null}
                                    </SelectValue>
                                  </SelectTrigger>
                                  <SelectContent>
                                    {AUTH_TYPES.map((option) => (
                                      <SelectItem
                                        key={option.value}
                                        value={option.value}
                                        textValue={option.label}
                                      >
                                        <div className="flex flex-col gap-1">
                                          <span className="text-sm font-medium">
                                            {option.label}
                                          </span>
                                          <span className="text-xs text-muted-foreground">
                                            {option.description}
                                          </span>
                                        </div>
                                      </SelectItem>
                                    ))}
                                  </SelectContent>
                                </Select>
                              </FormControl>
                              <FormDescription className="text-xs">
                                Choose how to authenticate with the MCP server.
                              </FormDescription>
                              <FormMessage />
                            </FormItem>
                          )}
                        />
                      ) : null}
                    </>
                  )}

                  {/* Stdio-type fields */}
                  {serverType === "stdio" && (
                    <>
                      <FormField
                        control={form.control}
                        name="stdio_command"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>Stdio command</FormLabel>
                            <FormControl>
                              {(() => {
                                const currentCommand = (
                                  field.value || ""
                                ).trim()
                                const hasLegacyValue =
                                  currentCommand !== "" &&
                                  !isAllowedCommand(currentCommand)
                                const selectedValue = hasLegacyValue
                                  ? "__legacy__"
                                  : currentCommand
                                return (
                                  <Select
                                    value={selectedValue}
                                    onValueChange={(value) =>
                                      field.onChange(
                                        value === "__legacy__"
                                          ? currentCommand
                                          : value
                                      )
                                    }
                                  >
                                    <SelectTrigger>
                                      <SelectValue placeholder="Select stdio command">
                                        {hasLegacyValue
                                          ? `Legacy (${currentCommand})`
                                          : currentCommand || null}
                                      </SelectValue>
                                    </SelectTrigger>
                                    <SelectContent>
                                      {hasLegacyValue && (
                                        <SelectItem value="__legacy__">
                                          Legacy ({currentCommand})
                                        </SelectItem>
                                      )}
                                      {ALLOWED_COMMANDS.map((cmd) => (
                                        <SelectItem key={cmd} value={cmd}>
                                          {cmd}
                                        </SelectItem>
                                      ))}
                                    </SelectContent>
                                  </Select>
                                )
                              })()}
                            </FormControl>
                            <FormDescription className="text-xs">
                              Stdio command to run the MCP server. Only{" "}
                              {ALLOWED_COMMANDS.join(", ")} are allowed.
                            </FormDescription>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                      <FormField
                        control={form.control}
                        name="stdio_args"
                        render={() => (
                          <FormItem>
                            <FormLabel>Stdio arguments</FormLabel>
                            <div className="space-y-2">
                              {stdioArgFields.length === 0 && (
                                <p className="text-xs text-muted-foreground">
                                  No arguments configured.
                                </p>
                              )}
                              {stdioArgFields.map((argField, index) => (
                                <div
                                  key={argField.id}
                                  className="grid grid-cols-[1fr_auto] gap-2"
                                >
                                  <FormField
                                    control={form.control}
                                    name={`stdio_args.${index}.value`}
                                    render={({ field }) => (
                                      <FormItem>
                                        <FormControl>
                                          <Input
                                            {...field}
                                            placeholder={
                                              index === 0
                                                ? "@modelcontextprotocol/server-github"
                                                : "Additional argument"
                                            }
                                            className="font-mono text-xs"
                                          />
                                        </FormControl>
                                        <FormMessage />
                                      </FormItem>
                                    )}
                                  />
                                  <Button
                                    type="button"
                                    variant="ghost"
                                    size="icon"
                                    onClick={() => removeStdioArg(index)}
                                  >
                                    <Trash2 className="size-4" />
                                    <span className="sr-only">
                                      Remove argument
                                    </span>
                                  </Button>
                                </div>
                              ))}
                              <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                onClick={() => appendStdioArg({ value: "" })}
                              >
                                <Plus className="mr-2 size-4" />
                                Add argument
                              </Button>
                            </div>
                            <FormDescription className="text-xs">
                              Add each command argument as a separate list item,
                              in order.
                            </FormDescription>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                      <FormField
                        control={form.control}
                        name="stdio_env"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>Stdio environment variables</FormLabel>
                            <FormControl>
                              <CodeEditor
                                value={field.value || ""}
                                onChange={field.onChange}
                                language="json"
                                className="font-mono text-xs [&_.cm-content]:text-xs [&_.cm-editor]:min-h-[220px]"
                              />
                            </FormControl>
                            <FormDescription className="text-xs">
                              JSON object with environment variables for the
                              stdio command. Template expressions are supported,
                              for example{" "}
                              <code>
                                {
                                  '{"GITHUB_TOKEN": "${{ SECRETS.github.TOKEN }}"}'
                                }
                              </code>
                              .
                            </FormDescription>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                    </>
                  )}

                  {isEditMode && mcpIntegration?.tools == null ? (
                    <p className="text-xs text-muted-foreground">
                      Connection not verified — test the connection to discover
                      tools.
                    </p>
                  ) : null}

                  <Accordion
                    type="multiple"
                    value={openSections}
                    onValueChange={setOpenSections}
                  >
                    {isEditMode && mcpIntegration?.tools != null ? (
                      <AccordionItem value="tools" className="border-t">
                        <AccordionTrigger className="py-3 hover:no-underline">
                          <span className="flex items-center gap-2">
                            Tools ({mcpIntegration.tools.length})
                            {availableToolCount !==
                            mcpIntegration.tools.length ? (
                              <Badge
                                variant="outline"
                                className="h-5 px-1.5 text-[10px]"
                              >
                                {availableToolCount} available
                              </Badge>
                            ) : null}
                          </span>
                        </AccordionTrigger>
                        <AccordionContent>
                          <MCPToolPolicyList
                            tools={mcpIntegration.tools}
                            canUpdate={canUpdate}
                            approvalsSupported={
                              mcpIntegration.server_type !== "stdio"
                            }
                            onPolicyChange={(tool, patch) =>
                              void handleToolPolicyChange(tool, patch)
                            }
                          />
                        </AccordionContent>
                      </AccordionItem>
                    ) : null}
                    <AccordionItem
                      value="advanced"
                      className={cn(
                        "border-b-0",
                        isEditMode && mcpIntegration?.tools != null
                          ? undefined
                          : "border-t"
                      )}
                    >
                      <AccordionTrigger className="py-3 hover:no-underline">
                        Advanced
                      </AccordionTrigger>
                      <AccordionContent className="space-y-5">
                        {serverType === "http" && authType === "OAUTH2" ? (
                          <FormField
                            control={form.control}
                            name="oauth_setup"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>OAuth flow</FormLabel>
                                <FormControl>
                                  <Select
                                    value={field.value}
                                    onValueChange={(value) => {
                                      field.onChange(value)
                                      if (value === "mcp_discovery") {
                                        form.setValue(
                                          "oauth_integration_id",
                                          "",
                                          { shouldDirty: true }
                                        )
                                        form.setValue(
                                          "oauth_client_credentials",
                                          "",
                                          { shouldDirty: true }
                                        )
                                      }
                                    }}
                                  >
                                    <SelectTrigger>
                                      <SelectValue placeholder="Select OAuth flow">
                                        {field.value === "existing_integration"
                                          ? "Tracecat OAuth integration"
                                          : field.value === "oauth_client"
                                            ? "OAuth client credentials"
                                            : "MCP OAuth discovery"}
                                      </SelectValue>
                                    </SelectTrigger>
                                    <SelectContent>
                                      {hasCatalogOAuthClient ? (
                                        <SelectItem
                                          value="oauth_client"
                                          textValue="OAuth client credentials"
                                        >
                                          <div className="flex flex-col gap-1">
                                            <span className="text-sm font-medium">
                                              OAuth client credentials
                                            </span>
                                            <span className="text-xs text-muted-foreground">
                                              Create a Tracecat OAuth
                                              integration from this client ID
                                              and secret.
                                            </span>
                                          </div>
                                        </SelectItem>
                                      ) : null}
                                      <SelectItem
                                        value="mcp_discovery"
                                        textValue="MCP OAuth discovery"
                                      >
                                        <div className="flex flex-col gap-1">
                                          <span className="text-sm font-medium">
                                            MCP OAuth discovery
                                          </span>
                                          <span className="text-xs text-muted-foreground">
                                            Discover endpoints and register a
                                            client from the MCP server.
                                          </span>
                                        </div>
                                      </SelectItem>
                                      <SelectItem
                                        value="existing_integration"
                                        textValue="Tracecat OAuth integration"
                                      >
                                        <div className="flex flex-col gap-1">
                                          <span className="text-sm font-medium">
                                            Tracecat OAuth integration
                                          </span>
                                          <span className="text-xs text-muted-foreground">
                                            Use an OAuth integration with a
                                            known client ID and secret.
                                          </span>
                                        </div>
                                      </SelectItem>
                                    </SelectContent>
                                  </Select>
                                </FormControl>
                                <FormDescription className="text-xs">
                                  Use discovery by default. Switch only when the
                                  MCP server needs a preconfigured OAuth client.
                                </FormDescription>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                        ) : null}

                        {serverType === "http" &&
                        authType === "OAUTH2" &&
                        oauthSetup === "oauth_client" ? (
                          <FormField
                            control={form.control}
                            name="oauth_client_credentials"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>
                                  OAuth client credentials (JSON)
                                </FormLabel>
                                <FormControl>
                                  <CodeEditor
                                    value={field.value || ""}
                                    onChange={field.onChange}
                                    language="json"
                                    className="font-mono text-xs [&_.cm-content]:text-xs [&_.cm-editor]:min-h-[160px]"
                                  />
                                </FormControl>
                                <FormDescription className="text-xs">
                                  Enter the client ID and optional client secret
                                  from the provider OAuth app.
                                </FormDescription>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                        ) : null}

                        {serverType === "http" &&
                        authType === "OAUTH2" &&
                        oauthSetup === "oauth_client" ? (
                          <OAuthRedirectUriField help="Add this redirect URI to the provider OAuth app." />
                        ) : null}

                        {serverType === "http" &&
                        authType === "OAUTH2" &&
                        oauthSetup === "existing_integration" ? (
                          <FormField
                            control={form.control}
                            name="oauth_integration_id"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>OAuth integration</FormLabel>
                                <FormControl>
                                  <Select
                                    value={field.value || ""}
                                    onValueChange={field.onChange}
                                  >
                                    <SelectTrigger>
                                      <SelectValue placeholder="Select OAuth integration" />
                                    </SelectTrigger>
                                    <SelectContent>
                                      {integrationsIsLoading ? (
                                        <div className="px-2 py-1.5 text-xs text-muted-foreground">
                                          Loading integrations...
                                        </div>
                                      ) : connectedOAuthIntegrations.length >
                                        0 ? (
                                        connectedOAuthIntegrations.map(
                                          (integration) => {
                                            const provider =
                                              findProviderForIntegration(
                                                providers,
                                                integration
                                              )
                                            return (
                                              <SelectItem
                                                key={integration.id}
                                                value={integration.id}
                                                textValue={
                                                  provider?.name ||
                                                  integration.provider_id
                                                }
                                              >
                                                <div className="flex items-center gap-2">
                                                  {provider ? (
                                                    <ProviderIcon
                                                      providerId={
                                                        integration.provider_id
                                                      }
                                                      className="size-4 shrink-0 bg-transparent p-0"
                                                    />
                                                  ) : null}
                                                  <span className="text-sm font-medium">
                                                    {provider?.name ||
                                                      integration.provider_id}
                                                  </span>
                                                </div>
                                              </SelectItem>
                                            )
                                          }
                                        )
                                      ) : (
                                        <div className="px-2 py-1.5 text-xs text-muted-foreground">
                                          No OAuth integrations available.
                                        </div>
                                      )}
                                    </SelectContent>
                                  </Select>
                                </FormControl>
                                <FormDescription className="text-xs">
                                  Select a connected OAuth integration from this
                                  workspace.
                                </FormDescription>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                        ) : null}

                        {serverType === "http" &&
                        authType === "OAUTH2" &&
                        isEditMode ? (
                          <div className="space-y-2">
                            <Label>Additional headers</Label>
                            <McpHeadersEditor
                              storedNames={storedHeaderNames}
                              draft={headerDraft}
                              onChange={handleHeaderDraftChange}
                              disabled={!canUpdate}
                            />
                            <p className="text-xs text-muted-foreground">
                              Saved values stay hidden and are kept unless you
                              replace or remove them. Authorization is set from
                              OAuth and cannot be overridden.
                            </p>
                            {headerDraftError ? (
                              <p className="text-xs font-medium text-destructive">
                                {headerDraftError}
                              </p>
                            ) : null}
                          </div>
                        ) : null}
                        {serverType === "http" &&
                        authType === "OAUTH2" &&
                        !isEditMode ? (
                          <FormField
                            control={form.control}
                            name="custom_credentials"
                            render={({ field }) => (
                              <FormItem>
                                <FormLabel>Additional headers (JSON)</FormLabel>
                                <FormControl>
                                  <CodeEditor
                                    value={field.value || ""}
                                    onChange={field.onChange}
                                    language="json"
                                    className="font-mono text-xs [&_.cm-content]:text-xs [&_.cm-editor]:min-h-[220px]"
                                  />
                                </FormControl>
                                <FormDescription className="text-xs">
                                  Authorization is set from OAuth and cannot be
                                  overridden.
                                </FormDescription>
                                <FormMessage />
                              </FormItem>
                            )}
                          />
                        ) : null}

                        <FormField
                          control={form.control}
                          name="timeout"
                          render={({ field }) => (
                            <FormItem>
                              <FormLabel>Timeout (seconds)</FormLabel>
                              <FormControl>
                                <Input
                                  type="number"
                                  min={1}
                                  max={300}
                                  placeholder="30"
                                  {...field}
                                />
                              </FormControl>
                              <FormMessage />
                            </FormItem>
                          )}
                        />
                      </AccordionContent>
                    </AccordionItem>
                  </Accordion>

                  {serverType === "http" &&
                    authType === "CUSTOM" &&
                    isEditMode && (
                      <div className="space-y-2">
                        <Label>Headers / API key</Label>
                        <McpHeadersEditor
                          storedNames={storedHeaderNames}
                          draft={headerDraft}
                          onChange={handleHeaderDraftChange}
                          disabled={!canUpdate}
                        />
                        <p className="text-xs text-muted-foreground">
                          Saved values stay hidden and are kept unless you
                          replace or remove them.
                        </p>
                        {headerDraftError ? (
                          <p className="text-xs font-medium text-destructive">
                            {headerDraftError}
                          </p>
                        ) : null}
                      </div>
                    )}
                  {serverType === "http" &&
                    authType === "CUSTOM" &&
                    !isEditMode && (
                      <FormField
                        control={form.control}
                        name="custom_credentials"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>Headers / API key (JSON)</FormLabel>
                            <FormControl>
                              <CodeEditor
                                value={field.value || ""}
                                onChange={field.onChange}
                                language="json"
                                className="font-mono text-xs [&_.cm-content]:text-xs [&_.cm-editor]:min-h-[220px]"
                              />
                            </FormControl>
                            <FormDescription className="text-xs">
                              Enter headers as a JSON object, for example{" "}
                              <code>{`{"Authorization":"Bearer token123"}`}</code>
                            </FormDescription>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                    )}
                </form>
              </Form>
            )}
        </DialogBody>
        {!integrationsIsLoading &&
          (!isEditMode ||
            (isEditHydrated &&
              !mcpIntegrationIsLoading &&
              mcpIntegration?.id === mcpIntegrationId)) && (
            <DialogFooter className="justify-between">
              <div className="flex items-center gap-2">
                {isEditMode && mcpIntegrationId && canDelete ? (
                  <AlertDialog>
                    <AlertDialogTrigger asChild>
                      <Button
                        size="sm"
                        type="button"
                        variant="outline"
                        className="text-destructive hover:bg-destructive/10 hover:text-destructive"
                        disabled={isPending || deleteMcpIntegrationIsPending}
                      >
                        <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                        Delete
                      </Button>
                    </AlertDialogTrigger>
                    <AlertDialogContent>
                      <AlertDialogHeader>
                        <AlertDialogTitle>Remove MCP server?</AlertDialogTitle>
                        <AlertDialogDescription>
                          Agents will no longer be able to call{" "}
                          <span className="font-medium">
                            {mcpIntegration?.name ?? "this server"}
                          </span>
                          .
                        </AlertDialogDescription>
                      </AlertDialogHeader>
                      <AlertDialogFooter>
                        <AlertDialogCancel>Cancel</AlertDialogCancel>
                        <AlertDialogAction
                          className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                          disabled={deleteMcpIntegrationIsPending}
                          onClick={async (event) => {
                            event.preventDefault()
                            await deleteMcpIntegration(mcpIntegrationId)
                            handleOpenChange(false)
                          }}
                        >
                          {deleteMcpIntegrationIsPending && (
                            <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                          )}
                          Remove
                        </AlertDialogAction>
                      </AlertDialogFooter>
                    </AlertDialogContent>
                  </AlertDialog>
                ) : null}
              </div>
              <div className="flex items-center justify-end gap-2">
                <Button
                  size="sm"
                  type="submit"
                  form={MCP_INTEGRATION_FORM_ID}
                  className="gap-2"
                  disabled={isPending}
                >
                  {isPending && <Loader2 className="h-4 w-4 animate-spin" />}
                  {isEditMode ? "Update" : "Connect"}
                </Button>
              </div>
            </DialogFooter>
          )}
      </DialogContent>
    </Dialog>
  )
}
