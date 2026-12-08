"use client"

import {
  AlertTriangleIcon,
  ChevronLeftIcon,
  CircleCheckIcon,
  FlagIcon,
  KeyRoundIcon,
  MessageSquareIcon,
  RefreshCwIcon,
} from "lucide-react"
import Link from "next/link"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useEffect, useMemo, useState } from "react"
import {
  type ConnectionAuthRead,
  type ConnectionRead,
  type ConnectionTestRead,
  type ContentPackRead,
  getWorkspaceModels,
  type ModelUnavailableReason,
} from "@/client"
import { getModelLifecycleLabel } from "@/components/agents/agent-model-combobox"
import { ProviderIcon } from "@/components/icons"
import { Spinner } from "@/components/loading/spinner"
import { VendorAvatar } from "@/components/onboarding/builtin-resource-rows"
import {
  affectedOnlineWorkflows,
  authLabel,
  categoryName,
  connectionById,
  contentPackCounts,
  pickPreferredDefaultModel,
  pluralize,
  type TurnsOnItem,
  turnsOn,
} from "@/components/onboarding/setup-tracecat-model"
import { AgentCredentialsForm } from "@/components/organization/org-agent-credentials-dialog"
import { getProviderIconId } from "@/components/organization/org-settings-agent-utils"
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
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { toast } from "@/components/ui/use-toast"
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"
import {
  CONNECT_PARAM,
  isSetupStep,
  SETUP_PARAM,
  type SetupStep,
  useContentPack,
  useDisconnectConnection,
  useSaveConnection,
  useTestConnection,
} from "@/hooks/use-content-pack"
import { useConnectProvider } from "@/hooks/use-integration-actions"
import { getApiErrorDetail } from "@/lib/errors"
import {
  useAgentDefaultModel,
  useModelProvidersStatus,
  useProviderCredentialConfigs,
  useUserScopes,
  useWorkspaceAgentModels,
} from "@/lib/hooks"
import { useQueryClient } from "@/lib/query"
import { hasGrantedScope } from "@/lib/scopes"
import { cn } from "@/lib/utils"

/** Design sizes: 28px buttons with 12px text, 32px inputs with 13px text. */
const BTN = "h-7 px-2.5 text-xs"
const INPUT = "h-8 text-[13px]"

const MODEL_REASON: Record<ModelUnavailableReason, string> = {
  no_default: "Your organization has no default model yet.",
  not_enabled: "The default model isn't enabled for this workspace.",
  no_credentials: "The default model's provider has no credentials.",
}

const STEPS: { id: SetupStep; label: string }[] = [
  { id: "model", label: "Choose a model" },
  { id: "tools", label: "Connect tools" },
  { id: "done", label: "Review activated resources" },
]

/** Open and close the dialog through the `?setup=` and `?connect=` params. */
export function useSetupTracecat() {
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const value = searchParams?.get(SETUP_PARAM) ?? null
  const step = isSetupStep(value) ? value : null
  const connectId =
    step === "tools" ? (searchParams?.get(CONNECT_PARAM) ?? null) : null

  function open(next: SetupStep | null, connectionId?: string) {
    const params = new URLSearchParams(searchParams?.toString())
    params.delete(CONNECT_PARAM)
    if (next) params.set(SETUP_PARAM, next)
    else params.delete(SETUP_PARAM)
    if (next === "tools" && connectionId)
      params.set(CONNECT_PARAM, connectionId)
    const query = params.toString()
    router.replace(query ? `${pathname}?${query}` : (pathname ?? "/"), {
      scroll: false,
    })
  }
  return { step, connectId, open, close: () => open(null) }
}

/** Guided onboarding dialog for configuring a default model and connecting tools. */
export function SetupTracecatDialog({ workspaceId }: { workspaceId: string }) {
  const pathname = usePathname()
  const { step, connectId, open, close } = useSetupTracecat()
  const ossSetupEnabled = useBuiltinContentPackEnabled()
  const { contentPack: bundle } = useContentPack(workspaceId, {
    enabled: ossSetupEnabled,
  })
  const { userScopes: workspaceUserScopes, isLoading: workspaceScopesLoading } =
    useUserScopes(workspaceId)
  const grantedWorkspaceScopes = useMemo(
    () => new Set(workspaceUserScopes?.scopes ?? []),
    [workspaceUserScopes?.scopes]
  )
  const canDisconnectConnections =
    !workspaceScopesLoading &&
    (hasGrantedScope("secret:delete", grantedWorkspaceScopes) ||
      hasGrantedScope("integration:update", grantedWorkspaceScopes))
  const canAutoOpenSetup =
    !workspaceScopesLoading &&
    (hasGrantedScope("agent:update", grantedWorkspaceScopes) ||
      (hasGrantedScope("secret:create", grantedWorkspaceScopes) &&
        hasGrantedScope("variable:create", grantedWorkspaceScopes)))
  const isWorkspaceIndexRoute =
    pathname === `/workspaces/${workspaceId}` ||
    pathname === `/workspaces/${workspaceId}/` ||
    pathname === `/workspaces/${workspaceId}/resources`

  // Record the workspace as seen only after `?setup=` is actually observed in
  // the URL, so a concurrent redirect can never swallow the first-run dialog.
  useEffect(() => {
    if (!ossSetupEnabled || !step) return
    window.localStorage.setItem(`tracecat:setup-seen:${workspaceId}`, "1")
  }, [ossSetupEnabled, step, workspaceId])

  // Open once for a fresh OSS workspace with no connections yet, after the
  // workspace index route has finished redirecting to its landing page.
  useEffect(() => {
    if (
      !ossSetupEnabled ||
      !canAutoOpenSetup ||
      !bundle ||
      bundle.install.has_managed_target ||
      !bundle.install.installed ||
      step ||
      isWorkspaceIndexRoute
    ) {
      return
    }
    const key = `tracecat:setup-seen:${workspaceId}`
    if (window.localStorage.getItem(key)) return
    const untouched = bundle.connections.every(
      (c) => c.status === "not_connected"
    )
    if (untouched) {
      open(bundle.model.ready ? "tools" : "model")
    }
  }, [
    ossSetupEnabled,
    canAutoOpenSetup,
    bundle,
    step,
    isWorkspaceIndexRoute,
    workspaceId,
    open,
  ])

  if (!bundle) return null
  const connecting = connectId ? connectionById(bundle, connectId) : undefined
  const connectTo = (id: string) => open("tools", id)
  let crumb: string | undefined
  if (connecting) {
    crumb = `Connect ${connecting.name}`
  } else if (step === "done") {
    crumb = "Activated resources"
  }

  return (
    <Dialog
      open={step !== null}
      onOpenChange={(isOpen) => {
        if (!isOpen) close()
      }}
    >
      <DialogContent
        size="lg"
        className="max-w-[800px] text-[13px]"
        title="Getting started"
        onOpenAutoFocus={(event) => event.preventDefault()}
      >
        {step && (
          <>
            <DialogHeaderBar
              step={step}
              crumb={crumb}
              bundle={bundle}
              onStep={(next) => open(next)}
            />
            {step === "model" && (
              <ModelStep
                workspaceId={workspaceId}
                bundle={bundle}
                onContinue={() => open("tools")}
              />
            )}
            {step === "tools" && !connecting && (
              <ToolsStep
                bundle={bundle}
                onConnect={connectTo}
                onContinue={() => open("done")}
              />
            )}
            {step === "tools" && connecting && (
              <ConnectView
                key={connecting.id}
                workspaceId={workspaceId}
                bundle={bundle}
                connection={connecting}
                canDisconnect={canDisconnectConnections}
                onBack={() => open("tools")}
                onContinue={() => open("done")}
              />
            )}
            {step === "done" && (
              <DoneStep workspaceId={workspaceId} bundle={bundle} />
            )}
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}

/* ── Header and stepper ────────────────────────────────────────────────── */

function stepDone(bundle: ContentPackRead, step: SetupStep): boolean {
  if (step === "model") return bundle.model.ready
  if (step === "tools") return contentPackCounts(bundle).connected > 0
  return false
}

function DialogHeaderBar({
  step,
  crumb,
  bundle,
  onStep,
}: {
  step: SetupStep
  crumb: string | undefined
  bundle: ContentPackRead
  onStep: (step: SetupStep) => void
}) {
  return (
    <>
      <DialogHeader>
        <DialogTitle className="flex min-w-0 items-center gap-2">
          <FlagIcon className="size-4 shrink-0" />
          <span className="shrink-0">Getting started</span>
          {crumb && (
            <span className="truncate font-medium">
              <span className="text-muted-foreground">/</span> {crumb}
            </span>
          )}
        </DialogTitle>
      </DialogHeader>
      <nav aria-label="Setup steps" className="shrink-0 border-b px-4 py-2">
        <ol className="flex flex-wrap items-center gap-2 text-xs">
          {STEPS.map((item, index) => {
            const current = item.id === step
            const done = !current && stepDone(bundle, item.id)
            return (
              <li key={item.id} className="flex items-center gap-2">
                {index > 0 && <span className="h-px w-4 bg-border" />}
                <button
                  type="button"
                  className={cn(
                    "flex items-center gap-1.5",
                    current ? "text-foreground" : "text-muted-foreground"
                  )}
                  onClick={() => onStep(item.id)}
                >
                  {done ? (
                    <CircleCheckIcon className="size-4 text-green-600" />
                  ) : (
                    <span
                      className={cn(
                        "flex size-4 items-center justify-center rounded-full border text-[10px]",
                        current && "border-foreground"
                      )}
                    >
                      {index + 1}
                    </span>
                  )}
                  {item.label}
                </button>
              </li>
            )
          })}
        </ol>
      </nav>
    </>
  )
}

function Footer({ children }: { children: React.ReactNode }) {
  return <DialogFooter>{children}</DialogFooter>
}

/* ── Step 1: model provider ────────────────────────────────────────────── */

function adminModelAsk(model: ContentPackRead["model"]): string {
  const modelLabel =
    model.model_provider && model.model_name
      ? `${model.model_provider} / ${model.model_name}`
      : "the organization's default model"
  switch (model.reason) {
    case "not_enabled":
      return `Ask an organization admin to enable ${modelLabel} for this workspace in Organization settings → Agent.`
    case "no_credentials":
      return `Ask an organization admin to add provider credentials for ${model.model_provider ?? "the default model"} in Organization settings → Agent.`
    default:
      return "Ask an organization admin to add model provider credentials (for example OpenAI or Anthropic) and choose a default model in Organization settings → Agent."
  }
}

function ModelStep({
  workspaceId,
  bundle,
  onContinue,
}: {
  workspaceId: string
  bundle: ContentPackRead
  onContinue: () => void
}) {
  const { refetchContentPack: refetchBundle } = useContentPack(workspaceId)
  const { userScopes: orgUserScopes, isLoading: orgScopesLoading } =
    useUserScopes(undefined)
  const canConfigureOrgModel =
    !orgScopesLoading &&
    hasGrantedScope("agent:update", new Set(orgUserScopes?.scopes ?? []))
  const { model } = bundle

  const [showProviderForm, setShowProviderForm] = useState(!model.ready)
  let modelStatusDescription: string | null = null
  if (!model.ready) {
    modelStatusDescription = model.reason
      ? MODEL_REASON[model.reason]
      : "Not ready."
  }

  let modelConfigBody: React.ReactNode = null
  if (orgScopesLoading) {
    modelConfigBody = (
      <div className="flex items-center justify-center py-6">
        <Spinner className="size-5" />
      </div>
    )
  } else if (canConfigureOrgModel) {
    modelConfigBody = (
      <OrgModelConfigSection
        workspaceId={workspaceId}
        model={model}
        showProviderForm={showProviderForm}
        onProviderFormChange={setShowProviderForm}
      />
    )
  } else if (!model.ready) {
    modelConfigBody = (
      <div className="space-y-1 text-xs">
        <p className="font-medium text-foreground">
          Organization admin permission required
        </p>
        <p className="text-muted-foreground">{adminModelAsk(model)}</p>
      </div>
    )
  }

  return (
    <>
      <DialogBody className="text-[13px]">
        <div className="flex items-center gap-3">
          <div className="min-w-0 flex-1">
            <p className="text-sm font-medium">
              {model.ready
                ? `${model.model_provider} / ${model.model_name}`
                : "No usable default model"}
            </p>
            {modelStatusDescription && (
              <p className="text-xs text-muted-foreground">
                {modelStatusDescription}
              </p>
            )}
          </div>
          {model.ready && canConfigureOrgModel && (
            <Button
              size="sm"
              className={BTN}
              variant="outline"
              type="button"
              onClick={() => setShowProviderForm((open) => !open)}
            >
              {showProviderForm ? "Hide provider" : "Change provider"}
            </Button>
          )}
          {!model.ready && !orgScopesLoading && !canConfigureOrgModel && (
            <Button
              size="sm"
              variant="outline"
              className={BTN}
              type="button"
              onClick={() => void refetchBundle()}
            >
              Check again
            </Button>
          )}
        </div>

        {modelConfigBody}
      </DialogBody>
      <Footer>
        <Button size="sm" className={BTN} onClick={onContinue}>
          Continue
        </Button>
      </Footer>
    </>
  )
}

function getCredentialSaveLabel(
  savePending: boolean,
  secretExists: boolean
): string {
  if (savePending) return "Saving..."
  if (secretExists) return "Update credential"
  return "Create credential"
}

function configuredStatusLabel(status: ConnectionRead["status"]): string {
  if (status === "connected") return "Configured"
  if (status === "incomplete") return "Incomplete"
  return "Not configured"
}

function lastTestLabel(
  lastTest: ConnectionTestRead | null | undefined
): string {
  // No result, or a probe that could not run (outcome "not_configured"), both
  // mean no live test has run yet.
  if (lastTest?.outcome === "ok") return "Passed"
  if (lastTest?.outcome === "auth_failed") return "Auth failed"
  if (lastTest?.outcome === "error") return "Error"
  return "Not run"
}

function formatTestTimestamp(testedAt: string | undefined): string | null {
  if (!testedAt) return null
  const parsed = new Date(testedAt)
  if (Number.isNaN(parsed.getTime())) return null
  return parsed.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  })
}

function OrgModelConfigSection({
  workspaceId,
  model,
  showProviderForm,
  onProviderFormChange,
}: {
  workspaceId: string
  model: ContentPackRead["model"]
  showProviderForm: boolean
  onProviderFormChange: (open: boolean) => void
}) {
  const queryClient = useQueryClient()
  const { refetchContentPack: refetchBundle } = useContentPack(workspaceId)
  const { providerConfigs, providerConfigsLoading } =
    useProviderCredentialConfigs()
  const { providersStatus } = useModelProvidersStatus()
  const { models, defaultCatalogId } = useWorkspaceAgentModels(workspaceId)
  const { updateDefaultModel, isUpdating } = useAgentDefaultModel()

  const [selectedProvider, setSelectedProvider] = useState<string>(
    model.model_provider ?? ""
  )
  const [needsManualModelSetup, setNeedsManualModelSetup] = useState(false)

  useEffect(() => {
    if (!providerConfigs?.length) return
    if (
      selectedProvider &&
      providerConfigs.some((cfg) => cfg.provider === selectedProvider)
    ) {
      return
    }
    const preferred =
      (model.model_provider &&
        providerConfigs.find((cfg) => cfg.provider === model.model_provider)
          ?.provider) ||
      providerConfigs[0].provider
    setSelectedProvider(preferred)
  }, [providerConfigs, selectedProvider, model.model_provider])

  const sortedModels = useMemo(
    () =>
      [...(models ?? [])].sort((a, b) =>
        a.model_name.localeCompare(b.model_name)
      ),
    [models]
  )

  const selectedProviderConfigured = Boolean(
    selectedProvider && providersStatus?.[selectedProvider]
  )

  async function handleDefaultModelChange(catalogId: string) {
    if (!catalogId || catalogId === defaultCatalogId) return
    try {
      await updateDefaultModel(catalogId)
      await refetchBundle()
      setNeedsManualModelSetup(false)
      toast({ title: "Default model updated" })
    } catch (error) {
      toast({
        title: "Could not update default model",
        description:
          getApiErrorDetail(error) ?? "Unable to update the default model.",
        variant: "destructive",
      })
    }
  }

  async function handleCredentialsSaved() {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["agent-providers-status"] }),
      queryClient.invalidateQueries({
        queryKey: ["organization", "agent-model-access"],
      }),
      queryClient.invalidateQueries({ queryKey: ["agent-default-model"] }),
      queryClient.invalidateQueries({
        queryKey: ["agent-default-model-selection"],
      }),
    ])
    try {
      const workspaceModels = await getWorkspaceModels({ workspaceId })
      queryClient.setQueryData(
        ["workspace", workspaceId, "agent-models"],
        workspaceModels
      )
      if (
        !workspaceModels.default_catalog_id &&
        !workspaceModels.has_org_default
      ) {
        const preferred = pickPreferredDefaultModel(
          workspaceModels.items,
          selectedProvider
        )
        if (preferred) {
          await updateDefaultModel(preferred.id)
          setNeedsManualModelSetup(false)
        } else {
          setNeedsManualModelSetup(true)
        }
      }
    } catch {
      // Refresh bundle status below even if workspace model lookup fails.
    }
    const refreshed = (await refetchBundle()).data
    if (refreshed?.model.ready) {
      onProviderFormChange(false)
      toast({
        title: "Model provider configured",
        description: `${refreshed.model.model_provider} / ${refreshed.model.model_name} is ready.`,
      })
    } else {
      toast({ title: "Credentials saved" })
    }
  }

  let providerSectionBody: React.ReactNode
  if (providerConfigsLoading) {
    providerSectionBody = (
      <div className="flex items-center justify-center py-6">
        <Spinner className="size-5" />
      </div>
    )
  } else if (providerConfigs && providerConfigs.length > 0) {
    providerSectionBody = (
      <>
        <Select
          value={selectedProvider}
          onValueChange={(value) => {
            setSelectedProvider(value)
            setNeedsManualModelSetup(false)
          }}
        >
          <SelectTrigger className="h-9 text-xs">
            <SelectValue placeholder="Select a model provider" />
          </SelectTrigger>
          <SelectContent>
            {providerConfigs.map((cfg) => (
              <SelectItem key={cfg.provider} value={cfg.provider}>
                <div className="flex items-center gap-2">
                  <ProviderIcon
                    className="size-4 shrink-0 rounded-sm"
                    providerId={getProviderIconId(cfg.provider)}
                  />
                  <span>{cfg.label}</span>
                  {providersStatus?.[cfg.provider] && (
                    <span className="text-[10px] text-muted-foreground">
                      Configured
                    </span>
                  )}
                </div>
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {selectedProvider && (
          <AgentCredentialsForm
            key={selectedProvider}
            layout="inline"
            provider={selectedProvider}
            providerConfigured={selectedProviderConfigured}
            submitLabel={
              selectedProviderConfigured
                ? "Update credentials"
                : "Save credentials"
            }
            submitClassName={BTN}
            onSuccess={handleCredentialsSaved}
          />
        )}
      </>
    )
  } else {
    providerSectionBody = (
      <p className="text-xs text-muted-foreground">
        No model providers are available. Configure one in{" "}
        <Link
          href="/organization/settings/agent"
          target="_blank"
          className="underline"
        >
          Organization settings
        </Link>
        .
      </p>
    )
  }

  return (
    <>
      {sortedModels.length > 0 && (
        <div className="space-y-1.5">
          <p className="text-xs font-medium">Default model</p>
          <Select
            value={defaultCatalogId ?? ""}
            disabled={isUpdating}
            onValueChange={(value) => void handleDefaultModelChange(value)}
          >
            <SelectTrigger className="h-9 text-xs">
              <SelectValue placeholder="Choose a default model" />
            </SelectTrigger>
            <SelectContent>
              {sortedModels.map((entry) => {
                const lifecycleLabel = getModelLifecycleLabel(entry.lifecycle)
                return (
                  <SelectItem key={entry.id} value={entry.id}>
                    <div className="flex items-center gap-2">
                      <ProviderIcon
                        className="size-4 shrink-0 rounded-sm"
                        providerId={getProviderIconId(entry.model_provider)}
                      />
                      <span>{entry.model_name}</span>
                      <span className="text-muted-foreground">
                        ({entry.custom_provider_name ?? entry.model_provider})
                      </span>
                      {lifecycleLabel && (
                        <span className="text-[10px] text-muted-foreground">
                          {lifecycleLabel}
                        </span>
                      )}
                    </div>
                  </SelectItem>
                )
              })}
            </SelectContent>
          </Select>
        </div>
      )}

      {(!model.ready || showProviderForm) && (
        <div className="space-y-3">
          <div className="flex items-center justify-between gap-2">
            <p className="text-xs font-medium">Model provider</p>
            <Link
              href="/organization/settings/agent"
              target="_blank"
              className="text-[11px] text-muted-foreground underline-offset-2 hover:underline"
            >
              Advanced settings
            </Link>
          </div>
          {providerSectionBody}
          {needsManualModelSetup && (
            <p className="text-xs text-muted-foreground">
              Credentials saved. Add a model for this provider in{" "}
              <Link
                href="/organization/settings/agent"
                target="_blank"
                className="underline"
              >
                Organization settings
              </Link>{" "}
              to set it as default.
            </p>
          )}
        </div>
      )}
    </>
  )
}

/* ── Step 2: connect tools ─────────────────────────────────────────────── */

function ToolsStep({
  bundle,
  onConnect,
  onContinue,
}: {
  bundle: ContentPackRead
  onConnect: (connectionId: string) => void
  onContinue: () => void
}) {
  const counts = contentPackCounts(bundle)

  return (
    <>
      <div className="flex justify-end border-b px-4 py-2">
        <div className="flex shrink-0 gap-4 text-xs text-muted-foreground">
          <span>
            <b className="text-foreground">{counts.skillsActive}</b>{" "}
            {counts.skillsActive === 1 ? "skill" : "skills"} active
          </span>
          <span>
            <b className="text-foreground">{counts.agentsReady}</b>{" "}
            {counts.agentsReady === 1 ? "agent" : "agents"} ready
          </span>
          <span>
            <b className="text-foreground">{counts.skillsInactive}</b> inactive
          </span>
        </div>
      </div>
      <DialogBody className="gap-0 p-0 text-[13px]">
        {bundle.categories.map((category) => {
          const rows = bundle.connections.filter(
            (c) => c.category === category.id
          )
          if (rows.length === 0) return null
          const connected = rows.filter((c) => c.status === "connected").length
          return (
            <div key={category.id}>
              <div className="flex items-center gap-2 border-b px-4 py-1.5 text-xs">
                <span className="font-medium">{category.name}</span>
                <span className="text-muted-foreground">
                  {connected}/{rows.length} connected
                </span>
              </div>
              {rows.map((connection) => (
                <VendorRow
                  key={connection.id}
                  connection={connection}
                  onConnect={() => onConnect(connection.id)}
                />
              ))}
            </div>
          )
        })}
      </DialogBody>
      <Footer>
        <Button size="sm" className={BTN} onClick={onContinue}>
          Continue
        </Button>
      </Footer>
    </>
  )
}

function VendorRow({
  connection,
  onConnect,
}: {
  connection: ConnectionRead
  onConnect: () => void
}) {
  const state = configuredStatusLabel(connection.status)
  const lastTest = connection.last_test ?? null
  const showLastTest = connection.status === "connected" || lastTest !== null
  return (
    <div className="flex items-center gap-3 border-b px-4 py-2">
      <VendorAvatar connection={connection} />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="text-sm font-medium">{connection.name}</span>
          <span className="rounded border px-1.5 py-px text-[11px] text-muted-foreground">
            {authLabel(connection)}
          </span>
        </div>
        <p
          className={cn(
            "text-xs",
            connection.status === "incomplete"
              ? "text-foreground"
              : "text-muted-foreground"
          )}
        >
          {state}
        </p>
      </div>
      {showLastTest && (
        <span
          title={lastTest?.message ?? undefined}
          className="text-[11px] text-muted-foreground"
        >
          Last test: {lastTestLabel(lastTest)}
        </span>
      )}
      <Button size="sm" variant="outline" className={BTN} onClick={onConnect}>
        {connection.status === "connected" ? "Configure" : "Connect"}
      </Button>
    </div>
  )
}

/* ── Connect one tool ──────────────────────────────────────────────────── */

function ConnectView({
  workspaceId,
  bundle,
  connection,
  canDisconnect,
  onBack,
  onContinue,
}: {
  workspaceId: string
  bundle: ContentPackRead
  connection: ConnectionRead
  canDisconnect: boolean
  onBack: () => void
  onContinue: () => void
}) {
  const { saveConnection, savePending } = useSaveConnection(workspaceId)
  const { disconnectConnection, disconnectPending } =
    useDisconnectConnection(workspaceId)
  const { testConnection, testPending } = useTestConnection(workspaceId)
  const { refetchContentPack: refetchBundle } = useContentPack(workspaceId)
  const connectProvider = useConnectProvider(workspaceId)
  const [disconnectOpen, setDisconnectOpen] = useState(false)
  const [authId, setAuthId] = useState(
    (connection.auth.find((a) => a.satisfied) ?? connection.auth[0]).id
  )
  const [secretValues, setSecretValues] = useState<Record<string, string>>({})
  const [settingValues, setSettingValues] = useState<Record<string, string>>({})
  const [liveTest, setLiveTest] = useState<{
    result: ConnectionTestRead
    isDraft: boolean
  } | null>(null)
  const [pendingSaveProbe, setPendingSaveProbe] =
    useState<ConnectionTestRead | null>(null)
  const [savedTest, setSavedTest] = useState<ConnectionTestRead | null>(null)
  const [saveInFlight, setSaveInFlight] = useState(false)
  // What this connection activates, captured before saving so the success
  // view can say what changed.
  const preview = useMemo(
    () => turnsOn(bundle, connection),
    [bundle, connection]
  )
  const impactedWorkflows = useMemo(
    () => affectedOnlineWorkflows(bundle, connection.id),
    [bundle, connection.id]
  )
  const [result, setResult] = useState<TurnsOnItem[] | null>(null)

  const auth =
    connection.auth.find((a) => a.id === authId) ?? connection.auth[0]
  const settings = connection.settings ?? []
  const keys = auth.keys ?? []
  const missingKeys = new Set(auth.missing_keys ?? [])
  const secretExists = auth.kind === "secret" && auth.satisfied
  const secretComplete = secretExists
    ? true
    : keys.every((k) => {
        const isMissing = missingKeys.size > 0 ? missingKeys.has(k) : true
        return !isMissing || (secretValues[k] ?? "").trim() !== ""
      })
  const settingsComplete = settings
    .filter((s) => s.required && !s.is_set)
    .every((s) => (settingValues[s.key] ?? "").trim() !== "")
  const hasDraftEdits =
    Object.values(secretValues).some((v) => v.trim() !== "") ||
    Object.values(settingValues).some((v) => v.trim() !== "")
  const canTestConnection =
    auth.kind === "secret"
      ? secretComplete && settingsComplete
      : auth.satisfied && settingsComplete
  const activeTest = liveTest?.result ?? connection.last_test ?? null
  const activeTestTimestamp = formatTestTimestamp(activeTest?.tested_at)
  const showStatusCard =
    connection.status === "connected" ||
    connection.status === "incomplete" ||
    activeTest !== null
  const busySaving = savePending || saveInFlight
  const meta = [
    categoryName(bundle, connection.category),
    auth.kind === "oauth" ? "OAuth" : auth.name,
  ].join(" · ")

  async function onTestConnection() {
    const persist = !hasDraftEdits && connection.status === "connected"
    try {
      const testResult = await testConnection({
        connectionId: connection.id,
        requestBody: {
          auth_id: auth.id,
          secret_values: secretValues,
          setting_values: settingValues,
          persist,
        },
      })
      setLiveTest({ result: testResult, isDraft: !persist })
      if (persist) {
        await refetchBundle()
      }
    } catch (error) {
      toast({
        title: `Could not test ${connection.name}`,
        description:
          getApiErrorDetail(error) ??
          (error instanceof Error ? error.message : String(error)),
        variant: "destructive",
      })
    }
  }

  async function commitSave(probe: ConnectionTestRead | null) {
    setSaveInFlight(true)
    setPendingSaveProbe(null)
    try {
      await saveConnection({ connection, auth, secretValues, settingValues })
      // A "not_configured" probe means no live test ran, so it is not a result.
      let recordedTest = probe?.outcome === "not_configured" ? null : probe
      if (
        probe &&
        probe.outcome !== "not_configured" &&
        probe.http_status != null
      ) {
        try {
          const persisted = await testConnection({
            connectionId: connection.id,
            requestBody: {
              auth_id: auth.id,
              persist: true,
            },
          })
          if (persisted) {
            recordedTest = persisted
            setLiveTest({ result: persisted, isDraft: false })
          }
        } catch {
          // Advisory persistence must never block saving credentials.
        }
      }
      const refreshed = (await refetchBundle()).data
      const now = refreshed
        ? connectionById(refreshed, connection.id)
        : undefined
      if (now?.status === "connected") {
        const turnedOn = preview.filter((item) => {
          if (item.kind === "skill") {
            return refreshed?.skills.find((s) => s.slug === item.skill.slug)
              ?.active
          }
          if (item.kind === "workflow") {
            return refreshed?.workflows.find(
              (w) => w.alias === item.workflow.alias
            )?.ready
          }
          return refreshed?.agents.find((a) => a.slug === item.agent.slug)
            ?.ready
        })
        setSavedTest(recordedTest ?? now.last_test ?? null)
        setResult(turnedOn)
      } else {
        toast({
          title: `Saved ${connection.name}`,
          description: "Some required values are still missing.",
        })
      }
    } catch (error) {
      toast({
        title: `Could not save ${connection.name}`,
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    } finally {
      setSaveInFlight(false)
    }
  }

  async function onSave() {
    setSaveInFlight(true)
    let probe: ConnectionTestRead | null = null
    try {
      probe = await testConnection({
        connectionId: connection.id,
        requestBody: {
          auth_id: auth.id,
          secret_values: secretValues,
          setting_values: settingValues,
          persist: false,
        },
      })
      if (probe) {
        setLiveTest({ result: probe, isDraft: true })
      }
    } catch {
      // Connection tests are strictly advisory and never block saving.
    }
    if (probe?.definitive_auth_failure) {
      setSaveInFlight(false)
      setPendingSaveProbe(probe)
      return
    }
    await commitSave(probe)
  }

  async function onConfirmDisconnect() {
    try {
      await disconnectConnection(connection)
      await refetchBundle()
      setDisconnectOpen(false)
      toast({
        title: `Disconnected ${connection.name}`,
        description:
          impactedWorkflows.length > 0
            ? `${pluralize(impactedWorkflows.length, "online built-in workflow")} will fail on their first ${connection.name} action until reconnected.`
            : "Credentials removed from the default environment.",
      })
      onBack()
    } catch (error) {
      toast({
        title: `Could not disconnect ${connection.name}`,
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  if (result) {
    const skills = result.filter((i) => i.kind === "skill")
    const agents = result.filter((i) => i.kind === "agent")
    const workflows = result.filter((i) => i.kind === "workflow")
    return (
      <>
        <DialogBody className="gap-0 p-0 text-[13px]">
          <div className="flex flex-col gap-3 px-4 py-4">
            <BackLink onBack={onBack} />
            <p className="font-semibold">{connection.name} configured</p>
            {savedTest && (
              <p className="text-xs text-muted-foreground">
                <span className="font-medium text-foreground">
                  Last test: {lastTestLabel(savedTest)}
                </span>
                {" — "}
                {savedTest.message}
              </p>
            )}
            {skills.length > 0 && (
              <p className="text-xs">
                Activated:{" "}
                <span className="font-mono">
                  {skills
                    .map((i) => (i.kind === "skill" ? i.skill.slug : ""))
                    .join(", ")}
                </span>
              </p>
            )}
            {(agents.length > 0 || workflows.length > 0) && (
              <p className="text-xs">
                Now ready:{" "}
                {[
                  ...agents.map((i) =>
                    i.kind === "agent" ? i.agent.name : ""
                  ),
                  ...workflows.map((i) =>
                    i.kind === "workflow" ? i.workflow.title : ""
                  ),
                ].join(", ")}
              </p>
            )}
          </div>
        </DialogBody>
        <Footer>
          <Button size="sm" variant="outline" className={BTN} onClick={onBack}>
            Back to tools
          </Button>
          <Button size="sm" className={BTN} onClick={onContinue}>
            Continue
          </Button>
        </Footer>
      </>
    )
  }

  return (
    <>
      <DialogBody className="gap-0 p-0 text-[13px]">
        <div className="flex flex-col gap-3.5 px-4 py-3.5">
          <BackLink onBack={onBack} />
          <div className="flex items-center gap-2.5">
            <VendorAvatar connection={connection} size="lg" />
            <div>
              <h2 className="text-sm font-semibold">
                Connect {connection.name}
              </h2>
              <p className="text-xs text-muted-foreground">{meta}</p>
            </div>
          </div>
          {showStatusCard && (
            <div className="space-y-1 text-xs">
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                <div className="flex items-center gap-1.5">
                  <span className="text-muted-foreground">Configured:</span>
                  <span className="font-medium">
                    {configuredStatusLabel(connection.status)}
                  </span>
                </div>
                <div className="flex items-center gap-1.5">
                  <span className="text-muted-foreground">Last test:</span>
                  <span className="font-medium">
                    {lastTestLabel(activeTest)}
                  </span>
                  {activeTestTimestamp && !liveTest?.isDraft && (
                    <span className="text-[11px] text-muted-foreground">
                      {activeTestTimestamp}
                    </span>
                  )}
                  {liveTest?.isDraft && (
                    <span className="text-[11px] text-muted-foreground">
                      (unsaved draft)
                    </span>
                  )}
                </div>
              </div>
              {activeTest && (
                <p className="text-muted-foreground">{activeTest.message}</p>
              )}
            </div>
          )}
          {connection.auth.length > 1 && (
            <Field label="Authentication">
              <div className="space-y-2">
                {connection.auth.map((alternative) => (
                  <AuthChoice
                    key={alternative.id}
                    auth={alternative}
                    selected={alternative.id === auth.id}
                    onSelect={() => {
                      setAuthId(alternative.id)
                      setLiveTest(null)
                    }}
                  />
                ))}
              </div>
            </Field>
          )}
          {auth.kind === "secret" && (
            <>
              <Field label="Name">
                <Input className={INPUT} value={auth.secret ?? ""} disabled />
              </Field>
              <Field label="Environment">
                <Input className={INPUT} value="default" disabled />
              </Field>
            </>
          )}
          {settings.map((setting) => (
            <Field
              key={setting.key}
              label={setting.name}
              badge={setting.is_set ? undefined : "new"}
              optional={!setting.required}
            >
              <Input
                className={INPUT}
                placeholder={
                  setting.is_set
                    ? "Leave blank to keep the current value"
                    : (setting.placeholder ?? "")
                }
                value={settingValues[setting.key] ?? ""}
                onChange={(event) =>
                  setSettingValues((current) => ({
                    ...current,
                    [setting.key]: event.target.value,
                  }))
                }
              />
            </Field>
          ))}
          {auth.kind === "secret" && (
            <Field label="Keys">
              <div className="space-y-1.5">
                {keys.map((key) => (
                  <div key={key} className="space-y-0.5">
                    <p className="font-mono text-[11px] text-muted-foreground">
                      {key}
                    </p>
                    <SecretInput
                      value={secretValues[key] ?? ""}
                      placeholder={
                        secretExists
                          ? "Leave blank to keep the current value"
                          : "Value"
                      }
                      onChange={(value) =>
                        setSecretValues((current) => ({
                          ...current,
                          [key]: value,
                        }))
                      }
                    />
                  </div>
                ))}
              </div>
            </Field>
          )}
        </div>
      </DialogBody>
      {auth.kind === "secret" ? (
        <Footer>
          {connection.status === "connected" && canDisconnect && (
            <Button
              size="sm"
              variant="outline"
              className={cn(BTN, "text-destructive hover:text-destructive")}
              disabled={disconnectPending}
              onClick={() => setDisconnectOpen(true)}
            >
              Disconnect
            </Button>
          )}
          <Button size="sm" variant="outline" className={BTN} onClick={onBack}>
            Back
          </Button>
          <Button
            size="sm"
            variant="outline"
            className={BTN}
            disabled={testPending || busySaving || !canTestConnection}
            onClick={() => void onTestConnection()}
          >
            <RefreshCwIcon
              className={cn("mr-1.5 size-3.5", testPending && "animate-spin")}
            />
            {testPending ? "Testing..." : "Test connection"}
          </Button>
          <Button
            size="sm"
            className={BTN}
            disabled={
              busySaving || testPending || !secretComplete || !settingsComplete
            }
            onClick={() => void onSave()}
          >
            <KeyRoundIcon className="mr-1.5 size-3.5" />
            {getCredentialSaveLabel(busySaving, secretExists)}
          </Button>
        </Footer>
      ) : (
        <Footer>
          {connection.status === "connected" && canDisconnect && (
            <Button
              size="sm"
              variant="outline"
              className={cn(BTN, "text-destructive hover:text-destructive")}
              disabled={disconnectPending}
              onClick={() => setDisconnectOpen(true)}
            >
              Disconnect
            </Button>
          )}
          <Button size="sm" variant="outline" className={BTN} onClick={onBack}>
            Back
          </Button>
          {auth.satisfied && (
            <Button
              size="sm"
              variant="outline"
              className={BTN}
              disabled={testPending || !canTestConnection}
              onClick={() => void onTestConnection()}
            >
              <RefreshCwIcon
                className={cn("mr-1.5 size-3.5", testPending && "animate-spin")}
              />
              {testPending ? "Testing..." : "Test connection"}
            </Button>
          )}
          <Button
            size="sm"
            className={BTN}
            disabled={connectProvider.isPending || !settingsComplete}
            onClick={async () => {
              try {
                // Save settings first, so the base URL is in place after sign-in.
                if (Object.values(settingValues).some((v) => v.trim())) {
                  await saveConnection({
                    connection,
                    auth,
                    secretValues: {},
                    settingValues,
                  })
                }
                connectProvider.mutate({ providerId: auth.provider_id ?? "" })
              } catch (error) {
                toast({
                  title: `Could not save ${connection.name} settings`,
                  description:
                    getApiErrorDetail(error) ??
                    (error instanceof Error ? error.message : String(error)),
                  variant: "destructive",
                })
              }
            }}
          >
            Sign in with {connection.name}
          </Button>
        </Footer>
      )}
      <AlertDialog
        open={pendingSaveProbe !== null}
        onOpenChange={(open) => {
          if (!open) setPendingSaveProbe(null)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle className="flex items-center gap-2">
              <AlertTriangleIcon className="size-4" />
              Save anyway?
            </AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="space-y-2 text-xs text-muted-foreground">
                <p className="text-foreground">{pendingSaveProbe?.message}</p>
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Edit credentials</AlertDialogCancel>
            <AlertDialogAction
              disabled={busySaving}
              onClick={() => void commitSave(pendingSaveProbe)}
            >
              {busySaving ? "Saving..." : "Save anyway"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <AlertDialog open={disconnectOpen} onOpenChange={setDisconnectOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Disconnect {connection.name}?</AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="space-y-2 text-xs text-muted-foreground">
                <p>
                  This removes {connection.name} credentials from the default
                  environment. Built-in skills and agents that depend on{" "}
                  {connection.name} will become inactive until you reconnect.
                </p>
                {impactedWorkflows.length > 0 && (
                  <div className="text-foreground">
                    <p className="font-medium">
                      Online built-in workflows that use {connection.name}:
                    </p>
                    <ul className="mt-1 list-disc space-y-0.5 pl-4 text-xs">
                      {impactedWorkflows.map((wf) => (
                        <li key={wf.alias}>
                          {wf.title}{" "}
                          <span className="font-mono text-muted-foreground">
                            ({wf.alias})
                          </span>
                        </li>
                      ))}
                    </ul>
                    <p className="mt-1.5 text-[11px] text-muted-foreground">
                      Their schedules stay enabled, and scheduled runs will fail
                      on their first {connection.name} action until you
                      reconnect.
                    </p>
                  </div>
                )}
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={disconnectPending}
              onClick={() => void onConfirmDisconnect()}
            >
              {disconnectPending ? "Disconnecting..." : "Disconnect"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

function BackLink({ onBack }: { onBack: () => void }) {
  return (
    <button
      type="button"
      className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
      onClick={onBack}
    >
      <ChevronLeftIcon className="size-3.5" />
      Back to tools
    </button>
  )
}

function Field({
  label,
  hint,
  badge,
  optional,
  children,
}: {
  label: string
  hint?: string
  badge?: string
  optional?: boolean
  children: React.ReactNode
}) {
  return (
    <div className="space-y-1">
      <div className="space-y-0.5">
        <p className="flex items-center gap-1.5 text-[13px] font-semibold">
          {label}
          {optional && (
            <span className="text-xs font-normal text-muted-foreground">
              (optional)
            </span>
          )}
          {badge && (
            <span className="rounded border px-1.5 text-[11px] font-normal leading-[18px] text-muted-foreground">
              {badge}
            </span>
          )}
        </p>
        {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
      </div>
      {children}
    </div>
  )
}

function SecretInput({
  value,
  placeholder,
  onChange,
}: {
  value: string
  placeholder: string
  onChange: (value: string) => void
}) {
  // The shared Input adds its own show/hide toggle for passwords.
  return (
    <Input
      className="[&_input]:h-8 [&_input]:text-[13px]"
      type="password"
      autoComplete="off"
      value={value}
      placeholder={placeholder}
      onChange={(event) => onChange(event.target.value)}
    />
  )
}

function AuthChoice({
  auth,
  selected,
  onSelect,
}: {
  auth: ConnectionAuthRead
  selected: boolean
  onSelect: () => void
}) {
  return (
    <button
      type="button"
      onClick={onSelect}
      className="flex w-full items-center gap-2.5 py-1 text-left"
    >
      <span
        className={cn(
          "flex size-3.5 items-center justify-center rounded-full border",
          selected && "border-foreground"
        )}
      >
        {selected && <span className="size-1.5 rounded-full bg-foreground" />}
      </span>
      <span className="text-[13px] font-medium">
        {auth.kind === "oauth" ? "OAuth" : auth.name}
        {auth.satisfied && (
          <span className="ml-2 text-xs font-normal text-muted-foreground">
            connected
          </span>
        )}
      </span>
    </button>
  )
}

/* ── Step 3: activated resources ───────────────────────────────────────── */

function tryAgentHref(
  workspaceId: string,
  agentId: string,
  starterPrompt?: string
): string {
  const params = new URLSearchParams({ preset: agentId })
  if (starterPrompt?.trim()) {
    params.set("prompt", starterPrompt.trim())
  }
  return `/workspaces/${workspaceId}/chat?${params.toString()}`
}

function DoneStep({
  workspaceId,
  bundle,
}: {
  workspaceId: string
  bundle: ContentPackRead
}) {
  const counts = contentPackCounts(bundle)
  const connected = bundle.connections.filter((c) => c.status === "connected")
  const readyTryableAgents = bundle.agents.flatMap((agent) => {
    const agentId = bundle.install.agent_ids?.[agent.slug]
    return agent.ready && agentId ? [{ agent, agentId }] : []
  })
  const summaryParts = [
    `${pluralize(counts.skillsActive, "skill")} active`,
    `${pluralize(counts.agentsReady, "agent")} ready`,
    ...(bundle.workflows.length > 0
      ? [`${pluralize(counts.workflowsReady, "workflow")} ready`]
      : []),
  ]

  return (
    <>
      <DialogBody className="gap-2.5 px-4 py-3 text-[13px]">
        <div>
          <h2 className="text-sm font-semibold">{summaryParts.join(" · ")}</h2>
          <p className="text-xs text-muted-foreground">
            {connected.length > 0
              ? `Connected: ${connected.map((c) => c.name).join(", ")}`
              : "Nothing connected yet."}
          </p>
          {!bundle.install.installed && (
            <p className="mt-1 text-xs text-muted-foreground">
              Built-in resources aren&apos;t installed in this workspace yet.
              Install them from the Resources page.
            </p>
          )}
        </div>
        {readyTryableAgents.length > 0 && (
          <div className="flex flex-wrap items-center gap-2">
            {readyTryableAgents.map(({ agent, agentId }) => (
              <Button key={agent.slug} size="sm" className={BTN} asChild>
                <Link
                  href={tryAgentHref(
                    workspaceId,
                    agentId,
                    agent.starter_prompt
                  )}
                >
                  <MessageSquareIcon className="mr-1.5 size-3.5" />
                  Try {agent.name}
                </Link>
              </Button>
            ))}
          </div>
        )}
      </DialogBody>
      <Footer>
        <Button size="sm" className={BTN} asChild>
          <Link href={`/workspaces/${workspaceId}/resources`}>
            Open Resources
          </Link>
        </Button>
      </Footer>
    </>
  )
}
