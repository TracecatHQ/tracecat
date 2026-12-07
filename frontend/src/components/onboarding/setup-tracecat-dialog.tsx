"use client"

import {
  AlertTriangleIcon,
  CheckIcon,
  ChevronDownIcon,
  ChevronLeftIcon,
  ClockIcon,
  FlagIcon,
  KeyRoundIcon,
  MessageSquareIcon,
  RefreshCwIcon,
  SearchIcon,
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
import {
  AgentRow,
  ContentPackCollisionBanner,
  SectionHeader,
  SkillRow,
  VendorAvatar,
  WorkflowRow,
} from "@/components/onboarding/builtin-resource-rows"
import {
  actionCountLabel,
  affectedOnlineWorkflows,
  authLabel,
  categoryName,
  connectionById,
  contentPackCounts,
  formatScheduleCadence,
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
import {
  CONNECT_PARAM,
  isSetupStep,
  SETUP_PARAM,
  type SetupStep,
  useContentPack,
  useDisconnectConnection,
  useInstallContentPack,
  useSaveConnection,
  useSetWorkflowScheduleStatus,
  useTestConnection,
} from "@/hooks/use-content-pack"
import { useConnectProvider } from "@/hooks/use-integration-actions"
import { getApiErrorDetail } from "@/lib/errors"
import {
  useAgentDefaultModel,
  useAppInfo,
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
  const { appInfo, appInfoIsLoading } = useAppInfo()
  const ossSetupEnabled =
    !appInfoIsLoading && appInfo?.ee_multi_tenant === false
  const { contentPack: bundle } = useContentPack(workspaceId, {
    enabled: ossSetupEnabled,
  })
  const { installContentPack, installPending, installError } =
    useInstallContentPack(workspaceId)
  const { userScopes: workspaceUserScopes, isLoading: workspaceScopesLoading } =
    useUserScopes(workspaceId)
  const grantedWorkspaceScopes = useMemo(
    () => new Set(workspaceUserScopes?.scopes ?? []),
    [workspaceUserScopes?.scopes]
  )
  const canInstallResources =
    !workspaceScopesLoading &&
    hasGrantedScope("agent:create", grantedWorkspaceScopes) &&
    hasGrantedScope("agent:update", grantedWorkspaceScopes) &&
    hasGrantedScope("table:create", grantedWorkspaceScopes) &&
    hasGrantedScope("workflow:create", grantedWorkspaceScopes)
  const canUpdateSchedules =
    !workspaceScopesLoading &&
    hasGrantedScope("schedule:update", grantedWorkspaceScopes)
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
      (!bundle.install.can_auto_install && !bundle.install.installed) ||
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

  const collisions = bundle.install.collisions ?? []
  const hasManagedTarget = bundle.install.has_managed_target === true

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
        title="Set up Tracecat"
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
            {ossSetupEnabled && !hasManagedTarget && collisions.length > 0 && (
              <ContentPackCollisionBanner
                workspaceId={workspaceId}
                collisions={collisions}
                canRetry={canInstallResources}
                retryPending={installPending}
                retryError={installError}
                onRetry={() => void installContentPack()}
              />
            )}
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
              <DoneStep
                workspaceId={workspaceId}
                bundle={bundle}
                canInstall={
                  ossSetupEnabled &&
                  !hasManagedTarget &&
                  collisions.length === 0 &&
                  canInstallResources
                }
                canUpdateSchedules={canUpdateSchedules}
                installPending={installPending}
                installError={installError}
                onInstall={() => void installContentPack()}
                onConnect={connectTo}
                onMoreTools={() => open("tools")}
              />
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
          <span className="shrink-0">Set up Tracecat</span>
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
                  <span
                    className={cn(
                      "flex size-4 items-center justify-center rounded-full border text-[10px]",
                      current && "border-indigo-500 bg-indigo-500 text-white",
                      done && "border-emerald-600 bg-emerald-600 text-white"
                    )}
                  >
                    {done ? <CheckIcon className="size-2.5" /> : index + 1}
                  </span>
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

function Footer({
  note,
  children,
}: {
  note: React.ReactNode
  children: React.ReactNode
}) {
  return (
    <DialogFooter>
      <p className="mr-auto text-[11px] text-muted-foreground">{note}</p>
      {children}
    </DialogFooter>
  )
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
  let modelStatusDescription = "Not ready."
  if (model.ready) {
    modelStatusDescription =
      "Organization default · enabled for this workspace · credentials set"
  } else if (model.reason) {
    modelStatusDescription = MODEL_REASON[model.reason]
  }
  let modelFooterNote =
    "Agents stay unavailable until a default model is ready."
  if (model.ready) {
    modelFooterNote = canConfigureOrgModel
      ? "Default model ready. You can change it anytime in organization settings."
      : "Default model ready."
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
      <div className="space-y-1.5 rounded-md border bg-muted/20 px-4 py-3 text-xs">
        <p className="font-medium text-foreground">
          Organization admin permission required
        </p>
        <p className="text-muted-foreground">{adminModelAsk(model)}</p>
        <p className="text-muted-foreground">
          You can still connect your security tools now — agents will activate
          as soon as the default model is ready.
        </p>
      </div>
    )
  }

  return (
    <>
      <DialogBody className="text-[13px]">
        <div>
          <h2 className="text-sm font-semibold">
            Choose the model your agents use
          </h2>
          <p className="text-xs text-muted-foreground">
            Built-in agents use your organization&apos;s default model.{" "}
            {canConfigureOrgModel
              ? "Connect a provider below or choose from your enabled models."
              : "Your organization admin manages model providers and the default model."}
          </p>
        </div>

        <div className="flex items-center gap-3 rounded-md border px-4 py-3">
          <span
            className={cn(
              "flex size-6 shrink-0 items-center justify-center rounded-full border",
              model.ready && "border-emerald-600 bg-emerald-600 text-white"
            )}
          >
            {model.ready ? (
              <CheckIcon className="size-3.5" />
            ) : (
              <KeyRoundIcon className="size-3.5" />
            )}
          </span>
          <div className="min-w-0 flex-1">
            <p className="text-sm font-medium">
              {model.ready
                ? `${model.model_provider} / ${model.model_name}`
                : "No usable default model"}
            </p>
            <p className="text-xs text-muted-foreground">
              {modelStatusDescription}
            </p>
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
      <Footer note={modelFooterNote}>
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

function lastTestDisplay(lastTest: ConnectionTestRead | null | undefined): {
  label: string
  badgeClassName: string
  dotClassName: string
  bannerClassName: string
} {
  if (!lastTest) {
    return {
      label: "Not tested",
      badgeClassName: "border-border text-muted-foreground",
      dotClassName: "bg-muted-foreground/60",
      bannerClassName: "border-border bg-muted/30 text-muted-foreground",
    }
  }
  if (lastTest.outcome === "ok") {
    return {
      label: "Passed",
      badgeClassName:
        "border-emerald-700/60 bg-emerald-950/60 text-emerald-400",
      dotClassName: "bg-emerald-400",
      bannerClassName: "border-emerald-900 bg-emerald-950/60 text-emerald-300",
    }
  }
  if (lastTest.outcome === "auth_failed") {
    return {
      label: "Auth failed",
      badgeClassName: "border-rose-700/60 bg-rose-950/60 text-rose-300",
      dotClassName: "bg-rose-400",
      bannerClassName: "border-rose-900 bg-rose-950/50 text-rose-200",
    }
  }
  if (lastTest.outcome === "error") {
    return {
      label: "Error",
      badgeClassName: "border-amber-700/60 bg-amber-950/60 text-amber-300",
      dotClassName: "bg-amber-400",
      bannerClassName: "border-amber-800/70 bg-amber-950/40 text-amber-200",
    }
  }
  return {
    label: "Not configured",
    badgeClassName: "border-border text-muted-foreground",
    dotClassName: "bg-muted-foreground/60",
    bannerClassName: "border-border bg-muted/30 text-muted-foreground",
  }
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

function authChoiceDescription(auth: ConnectionAuthRead): string {
  if (auth.kind === "oauth") {
    return "Sign in with your account. Actions run with your permissions."
  }
  const noun = auth.keys?.length === 1 ? "a key" : "keys"
  return `Paste ${noun} from the vendor's console.`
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
                    <span className="rounded border border-emerald-700/60 bg-emerald-950/60 px-1 text-[10px] text-emerald-400">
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
                        <span className="text-[10px] text-amber-500">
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
        <div className="space-y-3 rounded-md border p-4">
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
  const [query, setQuery] = useState("")
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set())
  const counts = contentPackCounts(bundle)
  const needle = query.trim().toLowerCase()
  const visible = bundle.connections.filter(
    (c) =>
      !needle ||
      c.name.toLowerCase().includes(needle) ||
      categoryName(bundle, c.category).toLowerCase().includes(needle)
  )

  return (
    <>
      <div className="flex items-start gap-6 border-b px-4 py-3">
        <div className="flex-1">
          <h2 className="text-sm font-semibold">
            Connect the tools your team runs
          </h2>
          <p className="text-xs text-muted-foreground">
            Each connection makes that vendor&apos;s actions available and
            activates the built-in skills and agents that use them.
          </p>
        </div>
        <div className="flex shrink-0 gap-4 pt-0.5 text-xs text-muted-foreground">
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
      <div className="flex items-center gap-2 border-b px-4 py-2">
        <SearchIcon className="size-3.5 text-muted-foreground" />
        <input
          aria-label="Search vendors"
          className="flex-1 bg-transparent text-sm outline-none placeholder:text-muted-foreground"
          placeholder="Search vendors..."
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        <span className="text-xs text-muted-foreground">
          {pluralize(bundle.connections.length, "vendor")} · {counts.connected}{" "}
          connected
        </span>
      </div>
      <DialogBody className="gap-0 p-0 text-[13px]">
        {bundle.categories.map((category) => {
          const all = bundle.connections.filter(
            (c) => c.category === category.id
          )
          const rows = visible.filter((c) => c.category === category.id)
          if (rows.length === 0) return null
          const isCollapsed = collapsed.has(category.id)
          const connected = all.filter((c) => c.status === "connected").length
          return (
            <div key={category.id}>
              <button
                type="button"
                className="flex w-full items-center gap-2 border-b px-4 py-1.5 text-left text-xs"
                onClick={() =>
                  setCollapsed((current) => {
                    const next = new Set(current)
                    if (next.has(category.id)) next.delete(category.id)
                    else next.add(category.id)
                    return next
                  })
                }
              >
                <ChevronDownIcon
                  className={cn(
                    "size-3 text-muted-foreground transition-transform",
                    isCollapsed && "-rotate-90"
                  )}
                />
                <span className="font-medium">{category.name}</span>
                <span className="text-muted-foreground">
                  {connected}/{all.length} connected
                </span>
              </button>
              {!isCollapsed &&
                rows.map((connection) => (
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
      <Footer note="Reopen any time from Set up Tracecat at the bottom of the sidebar.">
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
  const actions = actionCountLabel(connection)
  let state = "Not configured"
  if (connection.status === "connected") {
    state = "Configured · default environment"
  } else if (connection.status === "incomplete") {
    state = "Incomplete"
  }
  const lastTest = connection.last_test ?? null
  const lastTestInfo = lastTestDisplay(lastTest)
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
              ? "text-amber-500"
              : "text-muted-foreground"
          )}
        >
          {[state, actions].filter(Boolean).join(" · ")}
        </p>
      </div>
      <div className="flex flex-wrap items-center justify-end gap-1.5">
        {connection.status === "connected" && (
          <span className="flex items-center gap-1 rounded border border-emerald-700/60 bg-emerald-950/60 px-1.5 py-px text-[11px] text-emerald-400">
            <span className="size-1.5 rounded-full bg-emerald-400" />
            Configured
          </span>
        )}
        {showLastTest && (
          <span
            title={lastTest?.message ?? "No advisory connection test run yet."}
            className={cn(
              "flex items-center gap-1 rounded border px-1.5 py-px text-[11px]",
              lastTestInfo.badgeClassName
            )}
          >
            <span
              className={cn("size-1.5 rounded-full", lastTestInfo.dotClassName)}
            />
            Last test: {lastTestInfo.label}
          </span>
        )}
      </div>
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
  const activeTestInfo = lastTestDisplay(activeTest)
  const activeTestTimestamp = formatTestTimestamp(activeTest?.tested_at)
  const showStatusCard =
    connection.status === "connected" ||
    connection.status === "incomplete" ||
    activeTest !== null
  const busySaving = savePending || saveInFlight
  const meta = [
    categoryName(bundle, connection.category),
    auth.kind === "oauth" ? "OAuth" : auth.name,
    actionCountLabel(connection),
  ]
    .filter(Boolean)
    .join(" · ")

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
      let recordedTest = probe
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
            ? `${pluralize(impactedWorkflows.length, "online built-in workflow")} will stop before running actions until reconnected.`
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
    const savedTestInfo = savedTest ? lastTestDisplay(savedTest) : null
    return (
      <>
        <DialogBody className="gap-0 p-0 text-[13px]">
          <div className="flex max-w-[560px] flex-col gap-3 px-4 py-4">
            <BackLink onBack={onBack} />
            <div className="flex items-center gap-2.5">
              <span className="flex size-6 shrink-0 items-center justify-center rounded-full bg-emerald-700 text-white">
                <CheckIcon className="size-3.5" />
              </span>
              <div>
                <p className="font-semibold">{connection.name} configured</p>
                {connection.action_count != null && (
                  <p className="text-xs text-muted-foreground">
                    {connection.action_count} actions are now available.
                  </p>
                )}
              </div>
            </div>
            {savedTest && savedTestInfo && (
              <div
                className={cn(
                  "rounded-md border px-2.5 py-2 text-xs",
                  savedTestInfo.bannerClassName
                )}
              >
                <span className="font-medium">
                  Last test: {savedTestInfo.label}
                </span>
                {" — "}
                {savedTest.message}
              </div>
            )}
            {skills.length > 0 && (
              <p className="rounded-md border border-emerald-900 bg-emerald-950/60 px-2.5 py-2 text-xs text-emerald-300">
                Activated:{" "}
                <span className="font-mono">
                  {skills
                    .map((i) => (i.kind === "skill" ? i.skill.slug : ""))
                    .join(", ")}
                </span>
              </p>
            )}
            {(agents.length > 0 || workflows.length > 0) && (
              <p className="rounded-md border border-emerald-900 bg-emerald-950/60 px-2.5 py-2 text-xs text-emerald-300">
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
        <Footer note="Stored like any credential: you can edit it later in Credentials.">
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
        <div className="flex max-w-[560px] flex-col gap-3.5 px-4 py-3.5">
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
            <div className="space-y-2 rounded-md border bg-muted/20 px-3 py-2.5 text-xs">
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5">
                <div className="flex items-center gap-1.5">
                  <span className="text-muted-foreground">Configured:</span>
                  <span
                    className={cn(
                      "font-medium",
                      connection.status === "connected"
                        ? "text-emerald-400"
                        : "text-foreground"
                    )}
                  >
                    {configuredStatusLabel(connection.status)}
                  </span>
                </div>
                <div className="flex items-center gap-1.5">
                  <span className="text-muted-foreground">Last test:</span>
                  <span
                    className={cn(
                      "inline-flex items-center gap-1 rounded border px-1.5 py-px text-[11px]",
                      activeTestInfo.badgeClassName
                    )}
                  >
                    <span
                      className={cn(
                        "size-1.5 rounded-full",
                        activeTestInfo.dotClassName
                      )}
                    />
                    {activeTestInfo.label}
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
                <p
                  className={cn(
                    "rounded border px-2 py-1.5 text-[11.5px]",
                    activeTestInfo.bannerClassName
                  )}
                >
                  {activeTest.message}
                </p>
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
          {auth.kind === "secret" ? (
            <>
              <Field
                label="Name"
                hint={`Fixed by the ${connection.name} template.`}
              >
                <Input className={INPUT} value={auth.secret ?? ""} disabled />
              </Field>
              <Field
                label="Environment"
                hint="Built-in skills and agents read the default environment."
              >
                <Input className={INPUT} value="default" disabled />
              </Field>
            </>
          ) : (
            <p className="rounded-md border px-3 py-2 text-xs text-muted-foreground">
              Signing in leaves Tracecat for {auth.provider_id}. Its OAuth app
              must be configured in Integrations first. After signing in, reopen
              setup from the sidebar.
            </p>
          )}
          {settings.map((setting) => (
            <Field
              key={setting.key}
              label={setting.name}
              badge={setting.is_set ? undefined : "new"}
              optional={!setting.required}
              hint={`Saved as the workspace variable ${connection.settings_variable}.${setting.key}, which ${connection.name} actions read.`}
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
                    <p className="font-mono text-[11px] text-zinc-300">{key}</p>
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
          <TurnsOnBox items={preview} />
        </div>
      </DialogBody>
      {auth.kind === "secret" ? (
        <Footer note="Stored like any credential: you can edit it later in Credentials.">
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
        <Footer note={`Saved as the integration ${auth.provider_id}.`}>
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
              <AlertTriangleIcon className="size-4 text-amber-500" />
              Save anyway?
            </AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="space-y-2 text-xs text-muted-foreground">
                <p className="text-foreground">{pendingSaveProbe?.message}</p>
                <p>
                  Connection tests are advisory. Saving anyway marks{" "}
                  {connection.name} as <strong>Configured</strong> with{" "}
                  <strong>Last test: Auth failed</strong>, and you can update or
                  re-test credentials anytime.
                </p>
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
                  <div className="rounded-md border border-amber-700/50 bg-amber-950/30 p-2.5 text-foreground">
                    <p className="font-medium">
                      Online built-in workflows that will become unavailable:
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
                      Their schedules will stay enabled, and scheduled runs will
                      end before executing any actions until you reconnect.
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
            <span className="rounded border border-indigo-800 bg-indigo-950 px-1.5 text-[11px] font-normal leading-[18px] text-indigo-200">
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
      className={cn(
        "flex w-full items-start gap-2.5 rounded-md border px-2.5 py-2 text-left",
        selected && "border-indigo-500"
      )}
    >
      <span
        className={cn(
          "mt-0.5 flex size-3.5 items-center justify-center rounded-full border",
          selected && "border-indigo-500"
        )}
      >
        {selected && <span className="size-1.5 rounded-full bg-indigo-400" />}
      </span>
      <span>
        <span className="block text-[13px] font-medium">
          {auth.kind === "oauth" ? "OAuth" : auth.name}
          {auth.satisfied && (
            <span className="ml-2 text-xs font-normal text-emerald-400">
              connected
            </span>
          )}
        </span>
        <span className="block text-xs text-muted-foreground">
          {authChoiceDescription(auth)}
        </span>
      </span>
    </button>
  )
}

function turnsOnItemKey(item: TurnsOnItem): string {
  if (item.kind === "skill") return `skill:${item.skill.slug}`
  if (item.kind === "workflow") return `workflow:${item.workflow.alias}`
  return `agent:${item.agent.slug}`
}

function turnsOnItemLabel(item: TurnsOnItem): string {
  if (item.kind === "skill") return item.skill.slug
  if (item.kind === "workflow") return item.workflow.title
  return item.agent.name
}

function TurnsOnBox({ items }: { items: TurnsOnItem[] }) {
  if (items.length === 0) return null
  return (
    <div className="overflow-hidden rounded-md border">
      <p className="bg-muted/30 px-2.5 py-1.5 text-[11px] text-muted-foreground">
        Activates
      </p>
      {items.map((item) => {
        const key = turnsOnItemKey(item)
        const needs = item.kind === "skill" ? [] : item.alsoNeeds
        return (
          <div
            key={key}
            className="flex items-center justify-between gap-2 border-t px-2.5 py-1.5"
          >
            <span
              className={cn(
                item.kind === "skill"
                  ? "font-mono text-[11.5px]"
                  : "text-xs font-medium"
              )}
            >
              {turnsOnItemLabel(item)}
            </span>
            {needs.length === 0 ? (
              <span className="rounded border border-emerald-700/60 bg-emerald-950/60 px-1.5 py-px text-[11px] text-emerald-400">
                {item.kind === "skill" ? "activates" : "ready"}
              </span>
            ) : (
              <span className="rounded border px-1.5 py-px text-[11px] text-muted-foreground">
                also needs {needs.join(" and ")}
              </span>
            )}
          </div>
        )
      })}
    </div>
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
  canInstall,
  canUpdateSchedules,
  installPending,
  installError,
  onInstall,
  onConnect,
  onMoreTools,
}: {
  workspaceId: string
  bundle: ContentPackRead
  canInstall: boolean
  canUpdateSchedules: boolean
  installPending: boolean
  installError: unknown
  onInstall: () => void
  onConnect: (connectionId: string) => void
  onMoreTools: () => void
}) {
  const counts = contentPackCounts(bundle)
  const { setWorkflowScheduleStatus, schedulePending } =
    useSetWorkflowScheduleStatus(workspaceId)
  const installErrorDetail = installError
    ? getApiErrorDetail(installError)
    : null
  const connected = bundle.connections.filter((c) => c.status === "connected")
  const skillsActive = bundle.skills.filter((s) => s.active)
  const skillsInactive = bundle.skills.filter((s) => !s.active)
  const agentsReady = bundle.agents.filter((a) => a.ready)
  const agentsNotReady = bundle.agents.filter((a) => !a.ready)
  const workflowsReady = bundle.workflows.filter((w) => w.ready === true)
  const workflowsNotReady = bundle.workflows.filter((w) => w.ready !== true)
  const readyOfflineSchedules = workflowsReady.flatMap((workflow) => {
    const offline = (workflow.schedules ?? []).find(
      (s) => s.status === "offline"
    )
    return offline ? [{ workflow, schedule: offline }] : []
  })
  const readyTryableAgents = agentsReady.flatMap((agent) => {
    const agentId = bundle.install.agent_ids?.[agent.slug]
    return agentId ? [{ agent, agentId }] : []
  })
  const idle = connected.filter(
    (c) =>
      !bundle.skills.some((s) => s.connection === c.id) &&
      !bundle.workflows.some((w) => (w.requires ?? []).includes(c.id))
  )
  const activeTotal =
    skillsActive.length + agentsReady.length + workflowsReady.length
  const inactiveTotal =
    skillsInactive.length + agentsNotReady.length + workflowsNotReady.length

  const summaryParts = [
    `${pluralize(counts.skillsActive, "skill")} active`,
    `${pluralize(counts.agentsReady, "agent")} ready`,
    ...(bundle.workflows.length > 0
      ? [`${pluralize(counts.workflowsReady, "workflow")} ready`]
      : []),
  ]
  const activeDetailParts = [
    pluralize(skillsActive.length, "skill"),
    pluralize(agentsReady.length, "agent"),
    ...(workflowsReady.length > 0
      ? [pluralize(workflowsReady.length, "workflow")]
      : []),
  ]
  const handleToggleSchedule = async (
    scheduleId: string,
    nextStatus: "online" | "offline"
  ) => {
    try {
      await setWorkflowScheduleStatus({ scheduleId, status: nextStatus })
    } catch (error) {
      toast({
        title: "Could not update schedule",
        description:
          getApiErrorDetail(error) ??
          (error instanceof Error ? error.message : String(error)),
        variant: "destructive",
      })
    }
  }
  const onToggleSchedule = canUpdateSchedules
    ? (scheduleId: string, nextStatus: "online" | "offline") =>
        void handleToggleSchedule(scheduleId, nextStatus)
    : undefined

  return (
    <>
      <div className="border-b px-4 py-3">
        <h2 className="text-sm font-semibold">{summaryParts.join(" · ")}</h2>
        <p className="text-xs text-muted-foreground">
          {connected.length > 0
            ? `Connected: ${connected.map((c) => c.name).join(", ")}. Agents can use these skills now.`
            : "Nothing connected yet. Connect a tool to activate its skills and agents."}
        </p>
        {readyTryableAgents.length > 0 && (
          <div className="mt-2.5 flex flex-wrap items-center gap-2">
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
        {readyOfflineSchedules.length > 0 && canUpdateSchedules && (
          <div className="mt-2.5 space-y-1.5 rounded-md border bg-muted/20 px-3 py-2 text-xs">
            <div className="flex items-center gap-1.5 font-medium text-foreground">
              <ClockIcon className="size-3.5 text-muted-foreground" />
              <span>Enable inventory schedules</span>
            </div>
            <p className="text-muted-foreground">
              Built-in inventory schedules ship paused. Turn them on to keep
              workspace tables fresh automatically.
            </p>
            <div className="flex flex-wrap items-center gap-2 pt-0.5">
              {readyOfflineSchedules.map(({ workflow, schedule }) => (
                <Button
                  key={schedule.id}
                  size="sm"
                  variant="outline"
                  className={BTN}
                  disabled={schedulePending}
                  onClick={() =>
                    void handleToggleSchedule(schedule.id, "online")
                  }
                >
                  Enable {workflow.title} ({formatScheduleCadence(schedule)})
                </Button>
              ))}
            </div>
          </div>
        )}
        {!bundle.install.installed && canInstall && (
          <div className="mt-2.5 flex items-center gap-3 rounded-md border bg-indigo-950/30 px-3 py-2 text-xs">
            <p className="flex-1 text-muted-foreground">
              Built-in resources aren&apos;t installed in this workspace yet.
              {installErrorDetail && (
                <span className="block text-destructive">
                  {installErrorDetail}
                </span>
              )}
            </p>
            <Button
              size="sm"
              className={BTN}
              disabled={installPending}
              onClick={onInstall}
            >
              {installPending ? "Installing..." : "Install built-in resources"}
            </Button>
          </div>
        )}
      </div>
      <DialogBody className="gap-0 p-0 text-[13px]">
        {activeTotal > 0 && (
          <>
            <SectionHeader
              title="Active"
              detail={activeDetailParts.join(" · ")}
            />
            {agentsReady.map((agent) => (
              <AgentRow
                key={agent.slug}
                workspaceId={workspaceId}
                bundle={bundle}
                agent={agent}
                onConnect={onConnect}
              />
            ))}
            {workflowsReady.map((workflow) => (
              <WorkflowRow
                key={workflow.alias}
                workspaceId={workspaceId}
                bundle={bundle}
                workflow={workflow}
                onConnect={onConnect}
                onToggleSchedule={onToggleSchedule}
                schedulePending={schedulePending}
              />
            ))}
            {skillsActive.map((skill) => (
              <SkillRow
                key={skill.slug}
                workspaceId={workspaceId}
                bundle={bundle}
                skill={skill}
                onConnect={onConnect}
              />
            ))}
          </>
        )}
        {inactiveTotal > 0 && (
          <>
            <SectionHeader
              title="Not active yet"
              detail={`${pluralize(inactiveTotal, "resource")} · connect a tool to activate`}
            />
            {agentsNotReady.map((agent) => (
              <AgentRow
                key={agent.slug}
                workspaceId={workspaceId}
                bundle={bundle}
                agent={agent}
                onConnect={onConnect}
              />
            ))}
            {workflowsNotReady.map((workflow) => (
              <WorkflowRow
                key={workflow.alias}
                workspaceId={workspaceId}
                bundle={bundle}
                workflow={workflow}
                onConnect={onConnect}
              />
            ))}
            {skillsInactive.map((skill) => (
              <SkillRow
                key={skill.slug}
                workspaceId={workspaceId}
                bundle={bundle}
                skill={skill}
                onConnect={onConnect}
              />
            ))}
          </>
        )}
        {idle.length > 0 && (
          <>
            <SectionHeader
              title="Connected with no built-in content"
              detail={pluralize(idle.length, "tool")}
            />
            {idle.map((connection) => (
              <div
                key={connection.id}
                className="flex items-center gap-3 px-4 py-2"
              >
                <VendorAvatar connection={connection} />
                <p className="text-xs text-muted-foreground">
                  <span className="text-sm font-medium text-foreground">
                    {connection.name}
                  </span>{" "}
                  Connected, but no built-in skill uses it yet. Its actions are
                  available to your own agents and workflows.
                </p>
              </div>
            ))}
          </>
        )}
      </DialogBody>
      <Footer note="All of this lives on the Resources page.">
        <Button
          size="sm"
          variant="outline"
          className={BTN}
          onClick={onMoreTools}
        >
          Connect more tools
        </Button>
        <Button size="sm" className={BTN} asChild>
          <Link href={`/workspaces/${workspaceId}/resources`}>
            Open Resources
          </Link>
        </Button>
      </Footer>
    </>
  )
}
