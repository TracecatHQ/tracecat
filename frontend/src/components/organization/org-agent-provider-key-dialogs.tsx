"use client"

import { useEffect, useMemo, useState } from "react"
import {
  type AgentPresetReadMinimal,
  type AgentProviderKeyBindingRead,
  type AgentProviderKeyRead,
  createAgentProviderKey,
  deleteAgentProviderKey,
  updateAgentProviderKey,
  type WorkspaceReadMinimal,
} from "@/client"
import {
  AgentCredentialsForm,
  type AgentCredentialsValues,
} from "@/components/organization/org-agent-credentials-dialog"
import {
  BLOCK_DEFAULT,
  findBinding,
  type KeyChoice,
  type KeyTarget,
  keyTargetId,
  resolveKey,
  setTargetKey,
  type TargetNames,
  targetChoice,
  targetName,
} from "@/components/organization/org-agent-provider-keys"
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { toast } from "@/components/ui/use-toast"
import {
  PROVIDER_KEY_QUERY_KEYS,
  usePresetsByWorkspace,
} from "@/hooks/use-agent-provider-keys"
import { getApiErrorDetail } from "@/lib/errors"
import { useQueryClient } from "@/lib/query"
import { cn } from "@/lib/utils"

const ORG_CREDENTIALS = "Organization credentials"
// Select items need a non-empty value; this one stands for "no key".
const NO_KEY = "__none__"

const plural = (count: number, word: string) =>
  `${count} ${word}${count === 1 ? "" : "s"}`

function useRefreshProviderKeys() {
  const queryClient = useQueryClient()
  return async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: PROVIDER_KEY_QUERY_KEYS.keys }),
      queryClient.invalidateQueries({
        queryKey: PROVIDER_KEY_QUERY_KEYS.bindings,
      }),
    ])
  }
}

/** Create, edit or repair a named provider key. */
export function ProviderKeyDialog({
  open,
  onOpenChange,
  provider,
  providerLabel,
  providerKey,
  keyBindings,
  names,
  onSaved,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  provider: string
  providerLabel: string
  /** The key to edit; omit to create one. */
  providerKey?: AgentProviderKeyRead | null
  /** The key's bindings, listed when it is deleted. */
  keyBindings: readonly AgentProviderKeyBindingRead[]
  names: TargetNames
  onSaved?: (key: AgentProviderKeyRead) => void
}) {
  const refresh = useRefreshProviderKeys()
  const [name, setName] = useState(providerKey?.name ?? "")
  const [deleting, setDeleting] = useState(false)

  useEffect(() => {
    if (open) {
      setName(providerKey?.name ?? "")
    }
  }, [open, providerKey])

  const repairing = Boolean(providerKey?.is_corrupted)
  const trimmedName = name.trim()

  async function save({ credentials, authMethod }: AgentCredentialsValues) {
    let saved: AgentProviderKeyRead
    if (!providerKey) {
      saved = await createAgentProviderKey({
        requestBody: {
          provider,
          name: trimmedName,
          auth_method: authMethod,
          credentials,
        },
      })
    } else {
      // Blank values keep the stored ones, so an all-blank form with nothing removed only renames.
      const keepsValues =
        authMethod === providerKey.auth_method &&
        Object.values(credentials).every((value) => !value) &&
        providerKey.credential_keys.every((key) => key in credentials)
      // Unreadable stored values cannot fill blanks, so a repair sends only what was entered.
      const given = repairing
        ? Object.fromEntries(
            Object.entries(credentials).filter(([, value]) => value)
          )
        : credentials
      saved = await updateAgentProviderKey({
        keyId: providerKey.id,
        requestBody: {
          name: trimmedName,
          ...(keepsValues
            ? {}
            : { auth_method: authMethod, credentials: given }),
        },
      })
    }
    await refresh()
    toast({ title: providerKey ? "Key saved" : "Key added" })
    onSaved?.(saved)
    onOpenChange(false)
  }

  let title = `Add ${providerLabel} key`
  let description = "Save the key for your organization before assigning it."
  if (providerKey) {
    title = repairing
      ? `Repair ${providerKey.name}`
      : `Edit ${providerKey.name}`
    description = repairing
      ? `${providerLabel} · Enter replacement credentials to make this key available.`
      : `${providerLabel} · Saved values are never displayed.`
  }

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent size="lg">
          <DialogHeader>
            <DialogTitle>{title}</DialogTitle>
            <DialogDescription>{description}</DialogDescription>
          </DialogHeader>
          {open ? (
            <AgentCredentialsForm
              provider={provider}
              providerConfigured={false}
              onSuccess={() => undefined}
              onSave={save}
              valuesOptional={Boolean(providerKey) && !repairing}
              removableKeys={
                providerKey && !repairing ? providerKey.credential_keys : []
              }
              initialAuthMethod={providerKey?.auth_method}
              submitLabel={providerKey ? "Save changes" : "Add key"}
              submitDisabled={!trimmedName}
              leadingFields={
                <div className="space-y-2">
                  <Label htmlFor="provider-key-name">Key name</Label>
                  <Input
                    id="provider-key-name"
                    value={name}
                    maxLength={255}
                    placeholder="SOC key"
                    onChange={(event) => setName(event.target.value)}
                  />
                </div>
              }
              footerActions={
                providerKey ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="mr-auto text-destructive hover:text-destructive"
                    onClick={() => setDeleting(true)}
                  >
                    Delete key
                  </Button>
                ) : null
              }
            />
          ) : null}
        </DialogContent>
      </Dialog>
      {providerKey ? (
        <DeleteProviderKeyDialog
          open={deleting}
          onOpenChange={setDeleting}
          providerKey={providerKey}
          providerLabel={providerLabel}
          keyBindings={keyBindings}
          names={names}
          onDeleted={() => onOpenChange(false)}
        />
      ) : null}
    </>
  )
}

/** Confirm deleting a key, listing every workspace and preset it is assigned to. */
export function DeleteProviderKeyDialog({
  open,
  onOpenChange,
  providerKey,
  providerLabel,
  keyBindings,
  names,
  onDeleted,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  providerKey: AgentProviderKeyRead
  providerLabel: string
  keyBindings: readonly AgentProviderKeyBindingRead[]
  names: TargetNames
  onDeleted: () => void
}) {
  const refresh = useRefreshProviderKeys()
  const [pending, setPending] = useState(false)

  async function handleDelete() {
    setPending(true)
    try {
      await deleteAgentProviderKey({ keyId: providerKey.id })
      await refresh()
      toast({ title: "Key deleted" })
      onOpenChange(false)
      onDeleted()
    } catch (error) {
      toast({
        title: `Failed to delete ${providerKey.name}`,
        description: getApiErrorDetail(error) ?? "Unable to delete the key.",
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
          <AlertDialogTitle>Delete {providerKey.name}?</AlertDialogTitle>
          <AlertDialogDescription>
            {keyBindings.length
              ? `Deleting this key leaves the ${keyBindings.length} workspaces and agent presets bound to it blocked for ${providerLabel}. Agents there will fail until an organization admin binds another key. They won't fall back to the organization's default credentials.`
              : "This key is not bound to any workspace or agent preset."}
          </AlertDialogDescription>
        </AlertDialogHeader>
        {keyBindings.length ? (
          <ul className="max-h-48 space-y-1 overflow-auto rounded-md border p-2 text-sm">
            {keyBindings.map((binding) => (
              <li key={binding.id} className="flex justify-between gap-4">
                <span className="truncate">{targetName(binding, names)}</span>
                <span className="shrink-0 text-xs text-muted-foreground">
                  {binding.preset_id
                    ? `Preset in ${names.workspaces.get(binding.workspace_id) ?? "workspace"}`
                    : "Workspace"}
                </span>
              </li>
            ))}
          </ul>
        ) : null}
        <AlertDialogFooter>
          <AlertDialogCancel disabled={pending}>Cancel</AlertDialogCancel>
          <AlertDialogAction
            variant="destructive"
            disabled={pending}
            onClick={(event) => {
              event.preventDefault()
              void handleDelete()
            }}
          >
            Delete key
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

async function saveTargetKeys(
  bindings: readonly AgentProviderKeyBindingRead[],
  provider: string,
  changes: readonly { target: KeyTarget; choice: KeyChoice }[]
): Promise<void> {
  for (const { target, choice } of changes) {
    await setTargetKey(bindings, target, provider, choice)
  }
}

/** Choose which workspaces and presets use one key. */
export function KeyAssignmentsDialog({
  open,
  onOpenChange,
  providerKey,
  providerLabel,
  bindings,
  keysById,
  workspaces,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  providerKey: AgentProviderKeyRead
  providerLabel: string
  bindings: readonly AgentProviderKeyBindingRead[]
  keysById: ReadonlyMap<string, AgentProviderKeyRead>
  workspaces: readonly WorkspaceReadMinimal[]
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>Assign {providerKey.name}</DialogTitle>
          <DialogDescription>
            {providerLabel} · Preset keys take priority over workspace keys.
          </DialogDescription>
        </DialogHeader>
        {open ? (
          <KeyAssignmentsForm
            providerKey={providerKey}
            bindings={bindings}
            keysById={keysById}
            workspaces={workspaces}
            onDone={() => onOpenChange(false)}
          />
        ) : null}
      </DialogContent>
    </Dialog>
  )
}

function KeyAssignmentsForm({
  providerKey,
  bindings,
  keysById,
  workspaces,
  onDone,
}: {
  providerKey: AgentProviderKeyRead
  bindings: readonly AgentProviderKeyBindingRead[]
  keysById: ReadonlyMap<string, AgentProviderKeyRead>
  workspaces: readonly WorkspaceReadMinimal[]
  onDone: () => void
}) {
  const refresh = useRefreshProviderKeys()
  const provider = providerKey.provider
  const workspaceIds = useMemo(() => workspaces.map((w) => w.id), [workspaces])
  const { presetsByWorkspace, presetsLoading } =
    usePresetsByWorkspace(workspaceIds)
  const [query, setQuery] = useState("")
  const [onlySelected, setOnlySelected] = useState(false)
  // Target ID → whether it should use this key, for targets the user toggled.
  const [picks, setPicks] = useState<Record<string, boolean>>({})
  const [pending, setPending] = useState(false)

  const targets = useMemo(
    () =>
      workspaces.flatMap((workspace) => [
        {
          target: { workspaceId: workspace.id, presetId: null },
          name: workspace.name,
          detail: "Workspace",
        },
        ...(presetsByWorkspace.get(workspace.id) ?? []).map(
          (preset: AgentPresetReadMinimal) => ({
            target: { workspaceId: workspace.id, presetId: preset.id },
            name: preset.name,
            detail: `Preset in ${workspace.name}`,
          })
        ),
      ]),
    [workspaces, presetsByWorkspace]
  )

  const assignedNow = (target: KeyTarget) =>
    findBinding(bindings, target, provider)?.key_id === providerKey.id
  const isPicked = (target: KeyTarget) =>
    picks[keyTargetId(target)] ?? assignedNow(target)
  const changes = targets.filter(
    ({ target }) => isPicked(target) !== assignedNow(target)
  )
  const pickedCount = targets.filter(({ target }) => isPicked(target)).length
  const normalized = query.trim().toLowerCase()
  const visible = targets.filter(
    ({ target, name, detail }) =>
      (!onlySelected || isPicked(target)) &&
      (!normalized || `${name} ${detail}`.toLowerCase().includes(normalized))
  )

  function currentKeyLabel(target: KeyTarget): string {
    const binding = findBinding(bindings, target, provider)
    if (binding && !binding.key_id) {
      return "Default blocked"
    }
    const key = binding?.key_id ? keysById.get(binding.key_id) : undefined
    if (key) {
      return key.name
    }
    return target.presetId ? "Follows workspace" : "No key"
  }

  async function handleSave() {
    setPending(true)
    try {
      await saveTargetKeys(
        bindings,
        provider,
        changes.map(({ target }) => ({
          target,
          choice: isPicked(target) ? providerKey.id : null,
        }))
      )
      toast({ title: "Assignments saved" })
      onDone()
    } catch (error) {
      toast({
        title: "Failed to save assignments",
        description:
          getApiErrorDetail(error) ?? "Some assignments were not saved.",
        variant: "destructive",
      })
    } finally {
      await refresh()
      setPending(false)
    }
  }

  return (
    <>
      <DialogBody>
        <div className="flex items-center gap-2">
          <Input
            value={query}
            placeholder="Find a workspace or preset"
            aria-label="Find a workspace or preset"
            onChange={(event) => setQuery(event.target.value)}
          />
          <Button
            type="button"
            size="sm"
            variant={onlySelected ? "secondary" : "ghost"}
            onClick={() => setOnlySelected((value) => !value)}
          >
            Selected ({pickedCount})
          </Button>
        </div>
        <div className="divide-y rounded-md border">
          <div className="grid grid-cols-[1.5rem_minmax(0,1fr)_minmax(0,12rem)] gap-3 px-3 py-2 text-xs text-muted-foreground">
            <span />
            <span>Workspace or preset</span>
            <span>Key used now</span>
          </div>
          {visible.map(({ target, name, detail }) => {
            const id = keyTargetId(target)
            const checkboxId = `assign-${id}`
            return (
              <div
                key={id}
                className="grid grid-cols-[1.5rem_minmax(0,1fr)_minmax(0,12rem)] items-center gap-3 px-3 py-2"
              >
                <Checkbox
                  id={checkboxId}
                  checked={isPicked(target)}
                  onCheckedChange={(checked) =>
                    setPicks((current) => ({
                      ...current,
                      [id]: checked === true,
                    }))
                  }
                />
                <label
                  htmlFor={checkboxId}
                  className={cn(
                    "min-w-0 cursor-pointer",
                    target.presetId && "pl-4"
                  )}
                >
                  <span className="block truncate text-sm">{name}</span>
                  <span className="block truncate text-xs text-muted-foreground">
                    {detail}
                  </span>
                </label>
                <span className="truncate text-xs text-muted-foreground">
                  {currentKeyLabel(target)}
                </span>
              </div>
            )
          })}
          {!visible.length ? (
            <p className="px-3 py-4 text-sm text-muted-foreground">
              {presetsLoading ? "Loading…" : "No matches."}
            </p>
          ) : null}
        </div>
        <p className="text-xs text-muted-foreground">
          Each workspace or preset has at most one key per provider. Saving
          replaces its previous key.
        </p>
      </DialogBody>
      <DialogFooter>
        <span className="mr-auto text-xs text-muted-foreground">
          {plural(changes.length, "assignment")} changed
        </span>
        <Button
          size="sm"
          disabled={!changes.length || pending}
          onClick={() => void handleSave()}
        >
          Save assignments
        </Button>
      </DialogFooter>
    </>
  )
}

/** Choose the key a workspace, and each of its presets, uses for one provider. */
export function WorkspaceProviderKeysDialog({
  open,
  onOpenChange,
  workspace,
  provider,
  providerLabel,
  allowedModels,
  bindings,
  keys,
  keysById,
  defaultConfigured,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspace: WorkspaceReadMinimal
  provider: string
  providerLabel: string
  allowedModels: readonly string[]
  bindings: readonly AgentProviderKeyBindingRead[]
  /** The provider's named keys. */
  keys: readonly AgentProviderKeyRead[]
  keysById: ReadonlyMap<string, AgentProviderKeyRead>
  defaultConfigured: boolean
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>{providerLabel} keys</DialogTitle>
          <DialogDescription>
            {workspace.name} · Changes apply only to this workspace.
          </DialogDescription>
        </DialogHeader>
        {open ? (
          <WorkspaceProviderKeysForm
            workspace={workspace}
            provider={provider}
            allowedModels={allowedModels}
            bindings={bindings}
            keys={keys}
            keysById={keysById}
            defaultConfigured={defaultConfigured}
            onDone={() => onOpenChange(false)}
          />
        ) : null}
      </DialogContent>
    </Dialog>
  )
}

function WorkspaceProviderKeysForm({
  workspace,
  provider,
  allowedModels,
  bindings,
  keys,
  keysById,
  defaultConfigured,
  onDone,
}: {
  workspace: WorkspaceReadMinimal
  provider: string
  allowedModels: readonly string[]
  bindings: readonly AgentProviderKeyBindingRead[]
  keys: readonly AgentProviderKeyRead[]
  keysById: ReadonlyMap<string, AgentProviderKeyRead>
  defaultConfigured: boolean
  onDone: () => void
}) {
  const refresh = useRefreshProviderKeys()
  const workspaceIds = useMemo(() => [workspace.id], [workspace.id])
  const { presetsByWorkspace, presetsLoading } =
    usePresetsByWorkspace(workspaceIds)
  const presets = presetsByWorkspace.get(workspace.id) ?? []
  // Target ID → chosen key ID, BLOCK_DEFAULT or NO_KEY, for targets the user changed.
  const [picks, setPicks] = useState<Record<string, string>>({})
  const [pending, setPending] = useState(false)
  const usableKeys = keys.filter((key) => !key.is_corrupted)

  const workspaceTarget: KeyTarget = {
    workspaceId: workspace.id,
    presetId: null,
  }
  const targets: KeyTarget[] = [
    workspaceTarget,
    ...presets.map((preset) => ({
      workspaceId: workspace.id,
      presetId: preset.id,
    })),
  ]
  const savedChoice = (target: KeyTarget) =>
    targetChoice(bindings, target, provider) ?? NO_KEY
  const choice = (target: KeyTarget) =>
    picks[keyTargetId(target)] ?? savedChoice(target)
  const changes = targets.filter(
    (target) => choice(target) !== savedChoice(target)
  )

  // The bindings as they would be after saving, to preview what runs use.
  const after: AgentProviderKeyBindingRead[] = [
    ...bindings.filter(
      (binding) =>
        binding.provider !== provider || binding.workspace_id !== workspace.id
    ),
    ...targets.flatMap((target) => {
      const picked = choice(target)
      return picked === NO_KEY
        ? []
        : [
            {
              id: keyTargetId(target),
              key_id: picked === BLOCK_DEFAULT ? null : picked,
              provider,
              preset_id: target.presetId,
              workspace_id: target.workspaceId,
              created_at: "",
            },
          ]
    }),
  ]
  const workspaceKey = resolveKey({
    bindings: after,
    keysById,
    target: workspaceTarget,
    provider,
    defaultConfigured,
  })

  const fallbackLabel = defaultConfigured
    ? `Use default · ${ORG_CREDENTIALS}`
    : "Unset · no organization credentials"
  let inheritLabel = "Unset · runs fail"
  if (workspaceKey.source === "workspace" && workspaceKey.key) {
    inheritLabel = `Workspace · ${workspaceKey.key.name}`
  } else if (workspaceKey.source === "default") {
    inheritLabel = `Default · ${ORG_CREDENTIALS}`
  } else if (workspaceKey.source === "blocked") {
    inheritLabel = "Workspace blocks default · runs fail"
  }

  let preview: string
  if (!allowedModels.length) {
    preview = "No models allowed. Assigning a key does not grant model access."
  } else if (workspaceKey.source === "workspace" && workspaceKey.key) {
    preview = `Runs use ${workspaceKey.key.name} from the workspace.`
  } else if (workspaceKey.source === "default") {
    preview = `Runs use ${ORG_CREDENTIALS} by default.`
  } else if (workspaceKey.source === "blocked") {
    preview =
      "The workspace blocks the organization's credentials. Runs without a preset key fail."
  } else {
    preview = "Runs without a preset key fail."
  }
  const missing =
    allowedModels.length > 0 &&
    (workspaceKey.source === "missing" || workspaceKey.source === "blocked")

  function keySelect(
    target: KeyTarget,
    noneLabel: string,
    blockLabel: string,
    label: string
  ) {
    const id = keyTargetId(target)
    return (
      <Select
        value={choice(target)}
        onValueChange={(value) =>
          setPicks((current) => ({ ...current, [id]: value }))
        }
      >
        <SelectTrigger aria-label={label} className="h-8 text-xs">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={NO_KEY}>{noneLabel}</SelectItem>
          <SelectItem value={BLOCK_DEFAULT}>{blockLabel}</SelectItem>
          {usableKeys.map((key) => (
            <SelectItem key={key.id} value={key.id}>
              {key.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    )
  }

  async function handleSave() {
    setPending(true)
    try {
      await saveTargetKeys(
        bindings,
        provider,
        changes.map((target) => {
          const picked = choice(target)
          return { target, choice: picked === NO_KEY ? null : picked }
        })
      )
      toast({ title: "Keys saved" })
      onDone()
    } catch (error) {
      toast({
        title: "Failed to save keys",
        description: getApiErrorDetail(error) ?? "Some keys were not saved.",
        variant: "destructive",
      })
    } finally {
      await refresh()
      setPending(false)
    }
  }

  return (
    <>
      <DialogBody>
        <div className="space-y-1">
          <p className="text-sm font-medium">
            {plural(allowedModels.length, "model")} allowed
          </p>
          <p className="text-xs text-muted-foreground">
            {allowedModels.length
              ? allowedModels.join(", ")
              : "Allow models in Edit models."}
          </p>
        </div>
        <div className="space-y-2">
          <Label>Workspace key</Label>
          {keySelect(
            workspaceTarget,
            fallbackLabel,
            `Block ${ORG_CREDENTIALS.toLowerCase()}`,
            "Workspace key"
          )}
          <p className="text-xs text-muted-foreground">
            {usableKeys.length
              ? `${plural(usableKeys.length, "named key")} available.`
              : "No named keys available. Add one in Providers & keys."}
          </p>
        </div>
        <div className="space-y-2">
          <div className="space-y-0.5">
            <Label>Preset keys</Label>
            <p className="text-xs text-muted-foreground">
              A key set here takes priority for that preset only.
            </p>
          </div>
          {presets.length ? (
            <div className="divide-y rounded-md border">
              {presets.map((preset) => {
                const target = {
                  workspaceId: workspace.id,
                  presetId: preset.id,
                }
                return (
                  <div
                    key={preset.id}
                    className="grid grid-cols-[minmax(0,1fr)_14rem] items-center gap-3 px-3 py-2"
                  >
                    <span className="truncate text-sm">{preset.name}</span>
                    {keySelect(
                      target,
                      inheritLabel,
                      "Block workspace and default keys",
                      `Key for ${preset.name}`
                    )}
                  </div>
                )
              })}
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">
              {presetsLoading ? "Loading…" : "This workspace has no presets."}
            </p>
          )}
        </div>
        <p
          className={cn(
            "rounded-md border px-3 py-2 text-xs",
            missing
              ? "border-amber-500/40 text-amber-700 dark:text-amber-400"
              : "text-muted-foreground"
          )}
        >
          {preview}
        </p>
      </DialogBody>
      <DialogFooter>
        <Button
          size="sm"
          disabled={!changes.length || pending}
          onClick={() => void handleSave()}
        >
          Save changes
        </Button>
      </DialogFooter>
    </>
  )
}
