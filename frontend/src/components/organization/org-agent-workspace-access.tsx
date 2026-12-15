"use client"

import { useMemo, useState } from "react"
import {
  setAgentProviderKeyWorkspaceFallback,
  updateWorkspaceModelAccess,
  type WorkspaceAgentModelAccessRead,
  type WorkspaceAgentModelCandidate,
  type WorkspaceReadMinimal,
} from "@/client"
import { ProviderIcon } from "@/components/icons"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { WorkspaceProviderKeysDialog } from "@/components/organization/org-agent-provider-key-dialogs"
import {
  type ResolvedKey,
  resolveKey,
} from "@/components/organization/org-agent-provider-keys"
import {
  type ProviderKeyData,
  useProviderKeyData,
} from "@/components/organization/org-agent-provider-keys-panel"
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
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { toast } from "@/components/ui/use-toast"
import {
  PROVIDER_KEY_QUERY_KEYS,
  useAgentProviderKeyWorkspaceFallback,
  useWorkspaceModelAccess,
  workspaceModelAccessQueryKey,
} from "@/hooks/use-agent-provider-keys"
import { useEntitlements } from "@/hooks/use-entitlements"
import { getApiErrorDetail } from "@/lib/errors"
import {
  useModelProvidersStatus,
  useProviderCredentialConfigs,
} from "@/lib/hooks"
import { useQueryClient } from "@/lib/query"
import { cn } from "@/lib/utils"

const ORG_CREDENTIALS = "Organization credentials"

const plural = (count: number, word: string) =>
  `${count} ${word}${count === 1 ? "" : "s"}`

/** One provider's allowed models in a workspace and the key its runs use. */
interface ProviderRoute {
  provider: string
  label: string
  models: string[]
  key: ResolvedKey
  presetKeys: string[]
  /** Preset keys that cannot be decrypted; those presets' runs fail. */
  presetRepairs: number
  missing: boolean
}

function allowedCandidates(
  access: WorkspaceAgentModelAccessRead
): WorkspaceAgentModelCandidate[] {
  if (access.inherit_all) {
    return access.candidates
  }
  const selected = new Set(access.catalog_ids)
  return access.candidates.filter((candidate) => selected.has(candidate.id))
}

/**
 * Per workspace, the models it may use paired with the key its runs would
 * use for each provider. Organization admins only.
 */
export function OrgAgentWorkspaceAccess() {
  const data = useProviderKeyData()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [query, setQuery] = useState("")

  const normalized = query.trim().toLowerCase()
  const visible = data.workspaces.filter(
    (workspace) =>
      !normalized || workspace.name.toLowerCase().includes(normalized)
  )
  const selected =
    data.workspaces.find((workspace) => workspace.id === selectedId) ??
    visible[0]

  if (data.loading) {
    return <CenteredSpinner />
  }
  if (data.error) {
    return (
      <AlertNotification
        level="error"
        message={
          getApiErrorDetail(data.error) ?? "Unable to load workspace access."
        }
      />
    )
  }

  return (
    <div className="grid gap-6 md:grid-cols-[13rem_minmax(0,1fr)]">
      <nav aria-label="Workspaces" className="space-y-2">
        <Input
          value={query}
          placeholder="Find workspace"
          aria-label="Find workspace"
          className="h-8"
          onChange={(event) => setQuery(event.target.value)}
        />
        <div className="space-y-1">
          {visible.map((workspace) => {
            const active = workspace.id === selected?.id
            return (
              <button
                key={workspace.id}
                type="button"
                aria-current={active}
                className={cn(
                  "flex w-full items-center rounded-md px-2 py-1.5 text-left text-sm hover:bg-muted/60",
                  active && "bg-muted font-medium"
                )}
                onClick={() => setSelectedId(workspace.id)}
              >
                <span className="truncate">{workspace.name}</span>
              </button>
            )
          })}
          {!visible.length ? (
            <p className="px-2 text-sm text-muted-foreground">No matches.</p>
          ) : null}
        </div>
      </nav>
      <div className="min-w-0">
        {selected ? (
          <WorkspaceAccessDetail
            key={selected.id}
            workspace={selected}
            data={data}
          />
        ) : null}
      </div>
    </div>
  )
}

type RouteDialog = { provider: string; label: string; models: string[] } | null

function WorkspaceAccessDetail({
  workspace,
  data,
}: {
  workspace: WorkspaceReadMinimal
  data: ProviderKeyData
}) {
  const { modelAccess, modelAccessLoading, modelAccessError } =
    useWorkspaceModelAccess(workspace.id)
  const { fallback, fallbackLoading, fallbackError } =
    useAgentProviderKeyWorkspaceFallback(workspace.id)
  const { providersStatus } = useModelProvidersStatus()
  const { providerConfigs } = useProviderCredentialConfigs()
  const [expanded, setExpanded] = useState<string[]>([])
  const [routeDialog, setRouteDialog] = useState<RouteDialog>(null)
  const [editingModels, setEditingModels] = useState(false)
  const { hasEntitlement } = useEntitlements()
  // Workspace model subsets are a paid add-on; the backend checks scopes only.
  const canEditModels = hasEntitlement("agent_addons")
  const [confirmingFallback, setConfirmingFallback] = useState(false)

  const allowsDefault = fallback?.allow_default_provider_credentials ?? true
  const labels = useMemo(
    () =>
      new Map(
        (providerConfigs ?? []).map((config) => [config.provider, config.label])
      ),
    [providerConfigs]
  )
  const labelOf = (provider: string) => labels.get(provider) ?? provider

  const allowed = modelAccess ? allowedCandidates(modelAccess) : []
  const customModels = allowed.filter((model) => model.custom_provider_id)

  const builtIn = new Map<string, string[]>()
  for (const model of allowed) {
    if (!model.custom_provider_id) {
      builtIn.set(model.model_provider, [
        ...(builtIn.get(model.model_provider) ?? []),
        model.model_name,
      ])
    }
  }
  for (const binding of data.bindings) {
    if (
      binding.workspace_id === workspace.id &&
      !builtIn.has(binding.provider)
    ) {
      builtIn.set(binding.provider, [])
    }
  }
  const routes: ProviderRoute[] = Array.from(builtIn.entries())
    .map(([provider, models]) => {
      const key = resolveKey({
        bindings: data.bindings,
        keysById: data.keysById,
        target: { workspaceId: workspace.id, presetId: null },
        provider,
        allowsDefault,
        defaultConfigured: providersStatus?.[provider] ?? false,
      })
      const presetBound = data.bindings
        .filter(
          (binding) =>
            binding.workspace_id === workspace.id &&
            binding.provider === provider &&
            binding.preset_id
        )
        .map((binding) => data.keysById.get(binding.key_id))
      const presetKeys = presetBound.map((key) => key?.name ?? "")
      const presetRepairs = presetBound.filter(
        (key) => key?.is_corrupted
      ).length
      return {
        provider,
        label: labelOf(provider),
        models,
        key,
        presetKeys,
        presetRepairs,
        missing: models.length > 0 && key.source === "missing",
      }
    })
    .sort((a, b) => a.label.localeCompare(b.label))

  if (modelAccessLoading || fallbackLoading) {
    return <CenteredSpinner />
  }
  const error = modelAccessError ?? fallbackError
  if (error || !modelAccess) {
    return (
      <AlertNotification
        level="error"
        message={
          getApiErrorDetail(error) ?? "Unable to load this workspace's access."
        }
      />
    )
  }

  const gap = routes
    .filter((route) => route.missing)
    .reduce((sum, route) => sum + route.models.length, 0)
  const collapsible = (route: ProviderRoute) =>
    route.key.source === "default" && !route.presetKeys.length
  const defaultsCollapsed = !expanded.includes("defaults")
  const sourcesCollapsed = !expanded.includes("sources")
  const repairs = routes.reduce(
    (sum, route) =>
      sum + route.presetRepairs + (route.key.source === "repair" ? 1 : 0),
    0
  )
  const shown = routes.filter(
    (route) => !(defaultsCollapsed && collapsible(route))
  )
  const defaultRoutes = routes.filter(collapsible)
  const sourceNames = Array.from(
    new Set(customModels.map((model) => model.custom_provider_name ?? "Custom"))
  ).sort()

  const total = modelAccess.candidates.length
  const summary = modelAccess.inherit_all
    ? `All ${plural(total, "model")}, including future additions`
    : `${allowed.length} of ${plural(total, "model")} allowed`

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <h3 className="text-lg font-semibold tracking-tight">
            {workspace.name}
          </h3>
          <p className="text-sm text-muted-foreground">{summary}</p>
          {gap ? (
            <p className="text-xs font-medium text-amber-700 dark:text-amber-400">
              {plural(gap, "model")} {gap === 1 ? "needs" : "need"} a key
            </p>
          ) : null}
          {repairs ? (
            <p className="text-xs font-medium text-destructive">
              {plural(repairs, "key")} {repairs === 1 ? "needs" : "need"} repair
            </p>
          ) : null}
        </div>
        {canEditModels ? (
          <Button
            size="sm"
            variant="outline"
            onClick={() => setEditingModels(true)}
          >
            Edit models
          </Button>
        ) : null}
      </div>

      <div className="flex items-center justify-between gap-4 rounded-md border px-3 py-2.5">
        <div className="space-y-0.5">
          <Label htmlFor="allow-default-keys">Allow default keys</Label>
          <p className="text-xs text-muted-foreground">
            {allowsDefault
              ? "Providers without a workspace or preset key use the organization's credentials."
              : "Runs without a workspace or preset key fail. Custom sources use their own credentials."}
          </p>
        </div>
        <Switch
          id="allow-default-keys"
          checked={allowsDefault}
          onCheckedChange={() => setConfirmingFallback(true)}
        />
      </div>

      <div className="divide-y rounded-md border">
        <div className="grid grid-cols-[minmax(0,1fr)_6rem_minmax(0,1fr)_minmax(0,9rem)] gap-3 px-3 py-2 text-xs text-muted-foreground">
          <span>Provider</span>
          <span>Models</span>
          <span>Workspace key</span>
          <span>Preset keys</span>
        </div>
        {shown.map((route) => (
          <button
            key={route.provider}
            type="button"
            className="grid w-full grid-cols-[minmax(0,1fr)_6rem_minmax(0,1fr)_minmax(0,9rem)] items-center gap-3 px-3 py-2 text-left hover:bg-muted/40"
            onClick={() =>
              setRouteDialog({
                provider: route.provider,
                label: route.label,
                models: route.models,
              })
            }
          >
            <span className="flex min-w-0 items-center gap-2 text-sm">
              <ProviderIcon
                className="size-4 shrink-0 rounded-sm"
                providerId={getProviderIconId(route.provider)}
              />
              <span className="truncate">{route.label}</span>
            </span>
            <span className="text-xs text-muted-foreground">
              {route.models.length}
            </span>
            <RouteKey route={route} />
            <PresetKeys route={route} />
          </button>
        ))}
        {defaultsCollapsed && defaultRoutes.length ? (
          <button
            type="button"
            className="grid w-full grid-cols-[minmax(0,1fr)_6rem_minmax(0,1fr)_minmax(0,9rem)] items-center gap-3 px-3 py-2 text-left hover:bg-muted/40"
            onClick={() => setExpanded((current) => [...current, "defaults"])}
          >
            <span className="text-sm">
              {plural(
                defaultRoutes.length,
                shown.length ? "other provider" : "provider"
              )}
            </span>
            <span className="text-xs text-muted-foreground">
              {defaultRoutes.reduce(
                (sum, route) => sum + route.models.length,
                0
              )}
            </span>
            <span className="text-xs text-muted-foreground">
              Provider defaults
            </span>
            <span className="text-xs text-muted-foreground">—</span>
          </button>
        ) : null}
        {customModels.length && sourcesCollapsed ? (
          <button
            type="button"
            className="grid w-full grid-cols-[minmax(0,1fr)_6rem_minmax(0,1fr)_minmax(0,9rem)] items-center gap-3 px-3 py-2 text-left hover:bg-muted/40"
            onClick={() => setExpanded((current) => [...current, "sources"])}
          >
            <span className="text-sm">
              {plural(sourceNames.length, "custom source")}
            </span>
            <span className="text-xs text-muted-foreground">
              {customModels.length}
            </span>
            <span className="text-xs text-muted-foreground">
              Source credentials
            </span>
            <span className="text-xs text-muted-foreground">—</span>
          </button>
        ) : null}
        {sourcesCollapsed
          ? null
          : sourceNames.map((name) => (
              <div
                key={name}
                className="grid grid-cols-[minmax(0,1fr)_6rem_minmax(0,1fr)_minmax(0,9rem)] items-center gap-3 px-3 py-2"
              >
                <span className="flex min-w-0 items-center gap-2 text-sm">
                  <ProviderIcon
                    className="size-4 shrink-0 rounded-sm"
                    providerId="custom"
                  />
                  <span className="truncate">{name}</span>
                </span>
                <span className="text-xs text-muted-foreground">
                  {
                    customModels.filter(
                      (model) =>
                        (model.custom_provider_name ?? "Custom") === name
                    ).length
                  }
                </span>
                <span className="text-xs text-muted-foreground">
                  Source credentials
                </span>
                <span className="text-xs text-muted-foreground">—</span>
              </div>
            ))}
        {!routes.length && !customModels.length ? (
          <p className="px-3 py-4 text-sm text-muted-foreground">
            No models allowed. Choose models to get started.
          </p>
        ) : null}
      </div>
      <div className="flex items-center justify-between gap-4">
        <p className="text-xs text-muted-foreground">
          Select a provider to edit its workspace and preset keys.
        </p>
        {expanded.length ? (
          <Button size="sm" variant="ghost" onClick={() => setExpanded([])}>
            Collapse groups
          </Button>
        ) : null}
      </div>

      {routeDialog ? (
        <WorkspaceProviderKeysDialog
          open
          onOpenChange={(open) => !open && setRouteDialog(null)}
          workspace={workspace}
          provider={routeDialog.provider}
          providerLabel={routeDialog.label}
          allowedModels={routeDialog.models}
          bindings={data.bindings}
          keys={data.keys.filter(
            (key) => key.provider === routeDialog.provider
          )}
          keysById={data.keysById}
          allowsDefault={allowsDefault}
          defaultConfigured={providersStatus?.[routeDialog.provider] ?? false}
        />
      ) : null}
      {editingModels && canEditModels ? (
        <WorkspaceModelsDialog
          open
          onOpenChange={setEditingModels}
          workspace={workspace}
          access={modelAccess}
          labelOf={labelOf}
        />
      ) : null}
      <FallbackConfirmDialog
        open={confirmingFallback}
        onOpenChange={setConfirmingFallback}
        workspace={workspace}
        allowsDefault={allowsDefault}
        affected={routes.filter(
          (route) =>
            route.models.length &&
            route.key.source !== "workspace" &&
            route.key.source !== "repair"
        )}
      />
    </div>
  )
}

function PresetKeys({ route }: { route: ProviderRoute }) {
  if (route.presetRepairs) {
    return (
      <span className="truncate text-xs font-medium text-destructive">
        {route.presetRepairs === route.presetKeys.length
          ? `${presetKeysLabel(route.presetKeys)} · Needs repair`
          : `${route.presetRepairs} of ${plural(route.presetKeys.length, "preset")} need repair`}
      </span>
    )
  }
  return (
    <span className="truncate text-xs text-muted-foreground">
      {presetKeysLabel(route.presetKeys)}
    </span>
  )
}

function presetKeysLabel(presetKeys: readonly string[]): string {
  if (!presetKeys.length) {
    return "—"
  }
  const [only] = presetKeys
  return presetKeys.length === 1 && only
    ? only
    : plural(presetKeys.length, "preset")
}

function RouteKey({ route }: { route: ProviderRoute }) {
  const { key } = route
  if (key.source === "repair") {
    return (
      <span className="truncate text-xs font-medium text-destructive">
        {key.key?.name} · Needs repair
      </span>
    )
  }
  if (route.missing) {
    return (
      <span className="truncate text-xs font-medium text-amber-700 dark:text-amber-400">
        {route.presetKeys.length ? "Preset keys only" : "Missing key"}
      </span>
    )
  }
  if (key.source === "workspace" && key.key) {
    return <span className="truncate text-xs font-medium">{key.key.name}</span>
  }
  if (key.source === "default") {
    return (
      <span className="truncate text-xs text-muted-foreground">
        {ORG_CREDENTIALS} · Provider default
      </span>
    )
  }
  return <span className="text-xs text-muted-foreground">Unset</span>
}

function FallbackConfirmDialog({
  open,
  onOpenChange,
  workspace,
  allowsDefault,
  affected,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspace: WorkspaceReadMinimal
  allowsDefault: boolean
  affected: readonly ProviderRoute[]
}) {
  const queryClient = useQueryClient()
  const [pending, setPending] = useState(false)
  const next = !allowsDefault

  async function handleConfirm() {
    setPending(true)
    try {
      await setAgentProviderKeyWorkspaceFallback({
        workspaceId: workspace.id,
        requestBody: { allow_default_provider_credentials: next },
      })
      await queryClient.invalidateQueries({
        queryKey: [...PROVIDER_KEY_QUERY_KEYS.fallback, workspace.id],
      })
      toast({ title: next ? "Default keys allowed" : "Default keys off" })
      onOpenChange(false)
    } catch (error) {
      toast({
        title: "Failed to update default keys",
        description: getApiErrorDetail(error) ?? "Unable to save the setting.",
        variant: "destructive",
      })
    } finally {
      setPending(false)
    }
  }

  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>
            {next ? "Allow" : "Turn off"} default keys in {workspace.name}?
          </AlertDialogTitle>
          <AlertDialogDescription>
            {next
              ? "Providers without a workspace or preset key will use the organization's credentials."
              : "Runs on providers without a workspace or preset key will fail. Assigned keys, custom source credentials and model access stay the same."}
          </AlertDialogDescription>
        </AlertDialogHeader>
        {affected.length ? (
          <ul className="max-h-48 space-y-1 overflow-auto rounded-md border p-2 text-sm">
            {affected.map((route) => (
              <li key={route.provider} className="flex justify-between gap-4">
                <span className="truncate">{route.label}</span>
                <span
                  className={cn(
                    "shrink-0 text-xs",
                    next
                      ? "text-muted-foreground"
                      : "text-amber-700 dark:text-amber-400"
                  )}
                >
                  {next ? ORG_CREDENTIALS : "No workspace key"}
                </span>
              </li>
            ))}
          </ul>
        ) : null}
        <AlertDialogFooter>
          <AlertDialogCancel disabled={pending}>Cancel</AlertDialogCancel>
          <AlertDialogAction
            disabled={pending}
            onClick={(event) => {
              event.preventDefault()
              void handleConfirm()
            }}
          >
            {next ? "Allow defaults" : "Turn off defaults"}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

function WorkspaceModelsDialog({
  open,
  onOpenChange,
  workspace,
  access,
  labelOf,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspace: WorkspaceReadMinimal
  access: WorkspaceAgentModelAccessRead
  labelOf: (provider: string) => string
}) {
  const queryClient = useQueryClient()
  const [inheritAll, setInheritAll] = useState(access.inherit_all)
  // Models the organization since disabled are dropped: they cannot be shown or saved.
  const [selected, setSelected] = useState<Set<string>>(() => {
    const candidateIds = access.candidates.map((candidate) => candidate.id)
    if (access.inherit_all) {
      return new Set(candidateIds)
    }
    const saved = new Set(access.catalog_ids)
    return new Set(candidateIds.filter((id) => saved.has(id)))
  })
  const [query, setQuery] = useState("")
  const [pending, setPending] = useState(false)

  const sourceOf = (candidate: WorkspaceAgentModelCandidate) =>
    candidate.custom_provider_id
      ? (candidate.custom_provider_name ?? "Custom")
      : labelOf(candidate.model_provider)
  const normalized = query.trim().toLowerCase()
  const visible = access.candidates
    .filter(
      (candidate) =>
        !normalized ||
        `${candidate.model_name} ${sourceOf(candidate)}`
          .toLowerCase()
          .includes(normalized)
    )
    .sort(
      (a, b) =>
        sourceOf(a).localeCompare(sourceOf(b)) ||
        a.model_name.localeCompare(b.model_name)
    )
  const noneSelected = !inheritAll && selected.size === 0

  async function handleSave() {
    setPending(true)
    try {
      await updateWorkspaceModelAccess({
        workspaceId: workspace.id,
        requestBody: {
          inherit_all: inheritAll,
          catalog_ids: inheritAll ? [] : Array.from(selected),
        },
      })
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: workspaceModelAccessQueryKey(workspace.id),
        }),
        queryClient.invalidateQueries({
          queryKey: ["workspace", workspace.id, "agent-models"],
        }),
      ])
      toast({ title: "Access saved" })
      onOpenChange(false)
    } catch (error) {
      toast({
        title: "Failed to save model access",
        description:
          getApiErrorDetail(error) ??
          "Unable to update workspace model access.",
        variant: "destructive",
      })
    } finally {
      setPending(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>{workspace.name} model access</DialogTitle>
          <DialogDescription>
            Choose from models enabled by your organization.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <Tabs
            value={inheritAll ? "all" : "custom"}
            onValueChange={(value) => setInheritAll(value === "all")}
          >
            <TabsList className="grid w-full grid-cols-2">
              <TabsTrigger value="all" disableUnderline>
                All enabled models
              </TabsTrigger>
              <TabsTrigger value="custom" disableUnderline>
                Custom selection
              </TabsTrigger>
            </TabsList>
          </Tabs>
          <p className="text-xs text-muted-foreground">
            {inheritAll
              ? "Includes models the organization enables later. Choose Custom selection to edit."
              : "Only selected models are allowed. Future models stay off."}
          </p>
          <Input
            value={query}
            placeholder="Search enabled models or providers"
            aria-label="Search enabled models or providers"
            onChange={(event) => setQuery(event.target.value)}
          />
          <div className="divide-y rounded-md border">
            {visible.map((candidate) => {
              const id = `model-${candidate.id}`
              return (
                <div
                  key={candidate.id}
                  className="flex items-center gap-3 px-3 py-2"
                >
                  <Checkbox
                    id={id}
                    disabled={inheritAll}
                    checked={inheritAll || selected.has(candidate.id)}
                    onCheckedChange={(checked) =>
                      setSelected((current) => {
                        const nextSelected = new Set(current)
                        if (checked === true) {
                          nextSelected.add(candidate.id)
                        } else {
                          nextSelected.delete(candidate.id)
                        }
                        return nextSelected
                      })
                    }
                  />
                  <label htmlFor={id} className="min-w-0 flex-1 cursor-pointer">
                    <span className="block truncate text-sm">
                      {candidate.model_name}
                    </span>
                    <span className="block truncate text-xs text-muted-foreground">
                      {sourceOf(candidate)}
                    </span>
                  </label>
                </div>
              )
            })}
            {!visible.length ? (
              <p className="px-3 py-4 text-sm text-muted-foreground">
                {access.candidates.length
                  ? "No matching models."
                  : "No models enabled in the organization."}
              </p>
            ) : null}
          </div>
        </DialogBody>
        <DialogFooter>
          <span
            className={cn(
              "mr-auto text-xs",
              noneSelected ? "text-destructive" : "text-muted-foreground"
            )}
          >
            {noneSelected
              ? "Select at least one model"
              : `${inheritAll ? access.candidates.length : selected.size} of ${access.candidates.length} allowed`}
          </span>
          <Button
            size="sm"
            disabled={noneSelected || pending}
            onClick={() => void handleSave()}
          >
            Save access
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
