"use client"

import {
  ArrowDownAZIcon,
  Check,
  ChevronDown,
  HashIcon,
  LayersIcon,
  SlidersHorizontalIcon,
} from "lucide-react"
import { useMemo, useState } from "react"
import type {
  AgentProviderKeyBindingRead,
  AgentProviderKeyRead,
  WorkspaceReadMinimal,
} from "@/client"
import { ProviderIcon } from "@/components/icons"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  KeyAssignmentsDialog,
  ProviderKeyDialog,
} from "@/components/organization/org-agent-provider-key-dialogs"
import {
  describeAssignments,
  type TargetNames,
} from "@/components/organization/org-agent-provider-keys"
import { getProviderIconId } from "@/components/organization/org-settings-agent-utils"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  type ListSortOption,
  ListSortSelect,
} from "@/components/views/list-controls"
import {
  useAgentProviderKeyBindings,
  useAgentProviderKeys,
  usePresetsByWorkspace,
} from "@/hooks/use-agent-provider-keys"
import { getApiErrorDetail } from "@/lib/errors"
import { useWorkspaceManager } from "@/lib/hooks"
import { cn } from "@/lib/utils"

const AUTH_METHOD_LABELS: Record<AgentProviderKeyRead["auth_method"], string> =
  {
    api_key: "API key",
    workload_identity: "Workload identity",
  }

/** Keys, bindings and the names their assignments show. */
export interface ProviderKeyData {
  keys: AgentProviderKeyRead[]
  bindings: AgentProviderKeyBindingRead[]
  keysById: ReadonlyMap<string, AgentProviderKeyRead>
  workspaces: WorkspaceReadMinimal[]
  names: TargetNames
  loading: boolean
  error: unknown
}

/** Load the organization's keys, bindings, workspaces and bound preset names. */
export function useProviderKeyData(): ProviderKeyData {
  const { keys, keysLoading, keysError } = useAgentProviderKeys()
  const { bindings, bindingsLoading, bindingsError } =
    useAgentProviderKeyBindings()
  const { workspaces, workspacesLoading, workspacesError } =
    useWorkspaceManager()
  const presetWorkspaceIds = useMemo(
    () =>
      Array.from(
        new Set(
          (bindings ?? [])
            .filter((binding) => binding.preset_id)
            .map((binding) => binding.workspace_id)
        )
      ).sort(),
    [bindings]
  )
  const { presetsByWorkspace } = usePresetsByWorkspace(presetWorkspaceIds)

  const names = useMemo<TargetNames>(
    () => ({
      workspaces: new Map(
        (workspaces ?? []).map((workspace) => [workspace.id, workspace.name])
      ),
      presets: new Map(
        Array.from(presetsByWorkspace.values())
          .flat()
          .map((preset) => [preset.id, preset.name])
      ),
    }),
    [workspaces, presetsByWorkspace]
  )
  const keysById = useMemo(
    () => new Map((keys ?? []).map((key) => [key.id, key])),
    [keys]
  )
  return {
    keys: keys ?? [],
    bindings: bindings ?? [],
    keysById,
    workspaces: workspaces ?? [],
    names,
    loading: keysLoading || bindingsLoading || workspacesLoading,
    error: keysError ?? bindingsError ?? workspacesError,
  }
}

type KeyDialogState =
  | { kind: "create" }
  | { kind: "edit"; key: AgentProviderKeyRead }
  | { kind: "assign"; key: AgentProviderKeyRead }
  | null

function KeyStatus({ providerKey }: { providerKey: AgentProviderKeyRead }) {
  if (!providerKey.is_corrupted) {
    return null
  }
  return (
    <span className="text-xs font-medium text-destructive">Needs repair</span>
  )
}

/**
 * A provider's default key and named keys, with where each is assigned.
 */
// Key rows and delete warnings read assignments, so they wait for every query.
function keyDataNotReady(data: ProviderKeyData) {
  if (data.error) {
    return (
      <AlertNotification
        level="error"
        message={getApiErrorDetail(data.error) ?? "Unable to load keys."}
      />
    )
  }
  return data.loading ? <CenteredSpinner /> : null
}

export function ProviderKeysSection({
  provider,
  providerLabel,
  orgCredentialsConfigured,
  onEditOrgCredentials,
  data,
}: {
  provider: string
  providerLabel: string
  orgCredentialsConfigured: boolean
  onEditOrgCredentials: () => void
  data: ProviderKeyData
}) {
  const [dialog, setDialog] = useState<KeyDialogState>(null)
  const keys = data.keys.filter((key) => key.provider === provider)
  const bindingsOf = (key: AgentProviderKeyRead) =>
    data.bindings.filter((binding) => binding.key_id === key.id)
  const dialogKey = dialog && dialog.kind !== "create" ? dialog.key : null

  const notReady = keyDataNotReady(data)
  if (notReady) {
    return notReady
  }
  return (
    <section className="space-y-3">
      <div className="flex items-start justify-between gap-4">
        <div className="space-y-1">
          <h4 className="text-sm font-semibold">Keys</h4>
          <p className="text-xs text-muted-foreground">
            The default key is used by workspaces and presets that have no key
            assigned and are not set to None.
          </p>
        </div>
        <Button
          size="sm"
          variant="outline"
          onClick={() => setDialog({ kind: "create" })}
        >
          Add key
        </Button>
      </div>
      <div className="divide-y rounded-md border">
        <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_5rem] gap-3 px-3 py-2 text-xs text-muted-foreground">
          <span>Credentials</span>
          <span>Assigned to</span>
          <span />
        </div>
        <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_5rem] items-center gap-3 px-3 py-2">
          <div className="min-w-0 space-y-0.5">
            <div className="flex items-center gap-2">
              <span className="truncate text-sm">Organization credentials</span>
              <Badge variant="secondary" className="text-[10px]">
                Default
              </Badge>
            </div>
            <span className="text-xs text-muted-foreground">
              {orgCredentialsConfigured ? "Configured" : "Not configured"}
            </span>
          </div>
          <span className="text-xs text-muted-foreground">—</span>
          <Button
            size="sm"
            variant="ghost"
            className="justify-self-end"
            onClick={onEditOrgCredentials}
          >
            {orgCredentialsConfigured ? "Edit" : "Set up"}
          </Button>
        </div>
        {keys.map((key) => (
          <div
            key={key.id}
            className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_5rem] items-center gap-3 px-3 py-2"
          >
            <div className="min-w-0 space-y-0.5">
              <span className="block truncate text-sm">{key.name}</span>
              <span className="flex items-center gap-2 text-xs text-muted-foreground">
                {AUTH_METHOD_LABELS[key.auth_method]}
                <KeyStatus providerKey={key} />
              </span>
            </div>
            {key.is_corrupted ? (
              <span className="truncate text-xs text-muted-foreground">
                {describeAssignments(bindingsOf(key), data.names)}
              </span>
            ) : (
              <button
                type="button"
                className="min-w-0 truncate text-left text-xs underline-offset-2 hover:underline"
                aria-label={`Edit assignments for ${key.name}`}
                onClick={() => setDialog({ kind: "assign", key })}
              >
                {describeAssignments(bindingsOf(key), data.names)}
              </button>
            )}
            <Button
              size="sm"
              variant={key.is_corrupted ? "outline" : "ghost"}
              className={cn(
                "justify-self-end",
                key.is_corrupted && "text-destructive hover:text-destructive"
              )}
              onClick={() => setDialog({ kind: "edit", key })}
            >
              {key.is_corrupted ? "Repair" : "Edit"}
            </Button>
          </div>
        ))}
      </div>
      <p className="text-xs text-muted-foreground">
        {keys.length
          ? "Select an assignment to change which workspaces and presets use a named key."
          : "Add a named key to give a workspace or preset different credentials."}
      </p>

      <ProviderKeyDialog
        open={dialog?.kind === "create" || dialog?.kind === "edit"}
        onOpenChange={(open) => !open && setDialog(null)}
        provider={provider}
        providerLabel={providerLabel}
        providerKey={dialog?.kind === "edit" ? dialog.key : null}
        keyBindings={dialogKey ? bindingsOf(dialogKey) : []}
        names={data.names}
      />
      {dialog?.kind === "assign" ? (
        <KeyAssignmentsDialog
          open
          onOpenChange={(open) => !open && setDialog(null)}
          providerKey={dialog.key}
          providerLabel={providerLabel}
          bindings={data.bindings}
          keysById={data.keysById}
          workspaces={data.workspaces}
        />
      ) : null}
    </section>
  )
}

type AllKeysSort = "name" | "provider" | "assignments"
type AllKeysGroup = "none" | "provider" | "status"

const ALL_KEYS_SORTS: ListSortOption<AllKeysSort>[] = [
  {
    value: "name",
    label: "Name",
    icon: <ArrowDownAZIcon className="size-3.5" />,
  },
  {
    value: "provider",
    label: "Provider",
    icon: <LayersIcon className="size-3.5" />,
  },
  {
    value: "assignments",
    label: "Assignments",
    icon: <HashIcon className="size-3.5" />,
  },
]

const ALL_KEYS_GROUPS: [AllKeysGroup, string][] = [
  ["none", "No grouping"],
  ["provider", "Provider"],
  ["status", "Key status"],
]

const STATUS_ORDER = ["Needs repair", "Assigned", "Unset"]

/** Group by as the Display button's menu. */
function GroupByMenu({
  groupBy,
  onChange,
}: {
  groupBy: AllKeysGroup
  onChange: (groupBy: AllKeysGroup) => void
}) {
  const [open, setOpen] = useState(false)
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className={cn(
            "flex h-6 items-center gap-1.5 rounded-md border border-input bg-transparent px-2 text-xs font-medium transition-colors hover:bg-muted/50",
            groupBy !== "none" && "border-primary/50 bg-primary/5"
          )}
        >
          <SlidersHorizontalIcon className="size-3.5 text-muted-foreground" />
          <span>Display</span>
          <ChevronDown className="size-3 opacity-50" />
        </button>
      </PopoverTrigger>
      <PopoverContent className="w-56 p-0 shadow-sm" align="end" sideOffset={4}>
        <div className="space-y-1.5 px-3 py-2.5">
          <p className="text-xs text-muted-foreground">Group by</p>
          <div role="menu" aria-label="Group by" className="space-y-0.5">
            {ALL_KEYS_GROUPS.map(([value, label]) => (
              <button
                key={value}
                type="button"
                role="menuitemradio"
                aria-checked={groupBy === value}
                className="flex h-7 w-full items-center justify-between rounded-sm px-2 text-xs font-medium hover:bg-muted"
                onClick={() => {
                  onChange(value)
                  setOpen(false)
                }}
              >
                {label}
                {groupBy === value ? <Check className="size-3.5" /> : null}
              </button>
            ))}
          </div>
        </div>
      </PopoverContent>
    </Popover>
  )
}

interface AllKeysRow {
  key: AgentProviderKeyRead
  providerLabel: string
  status: string
  assignments: number
  where: string
}

/** Every named key across providers, sortable and groupable. */
export function AllKeysView({
  data,
  providerLabel,
  onOpenProvider,
}: {
  data: ProviderKeyData
  providerLabel: (provider: string) => string
  onOpenProvider: (provider: string) => void
}) {
  const [query, setQuery] = useState("")
  const [sort, setSort] = useState<AllKeysSort>("name")
  const [direction, setDirection] = useState<"asc" | "desc">("asc")
  const [groupBy, setGroupBy] = useState<AllKeysGroup>("none")
  const [dialog, setDialog] = useState<KeyDialogState>(null)

  const rows = useMemo<AllKeysRow[]>(
    () =>
      data.keys.map((key) => {
        const keyBindings = data.bindings.filter(
          (binding) => binding.key_id === key.id
        )
        let status = keyBindings.length ? "Assigned" : "Unset"
        if (key.is_corrupted) {
          status = "Needs repair"
        }
        return {
          key,
          providerLabel: providerLabel(key.provider),
          status,
          assignments: keyBindings.length,
          where: describeAssignments(keyBindings, data.names),
        }
      }),
    [data, providerLabel]
  )

  const sections = useMemo(() => {
    const normalized = query.trim().toLowerCase()
    const visible = rows.filter(
      (row) =>
        !normalized ||
        `${row.key.name} ${row.providerLabel}`
          .toLowerCase()
          .includes(normalized)
    )
    const compare = (a: AllKeysRow, b: AllKeysRow) => {
      let primary: number
      if (sort === "assignments") {
        primary = a.assignments - b.assignments
      } else if (sort === "provider") {
        primary = a.providerLabel.localeCompare(b.providerLabel)
      } else {
        primary = a.key.name.localeCompare(b.key.name)
      }
      const signed = direction === "asc" ? primary : -primary
      return signed || a.key.name.localeCompare(b.key.name)
    }
    const groups = new Map<string, AllKeysRow[]>()
    for (const row of visible) {
      let group = ""
      if (groupBy === "provider") {
        group = row.providerLabel
      } else if (groupBy === "status") {
        group = row.status
      }
      groups.set(group, [...(groups.get(group) ?? []), row])
    }
    return Array.from(groups.entries())
      .sort(([a], [b]) =>
        groupBy === "status"
          ? STATUS_ORDER.indexOf(a) - STATUS_ORDER.indexOf(b)
          : a.localeCompare(b)
      )
      .map(([name, items]) => ({ name, items: [...items].sort(compare) }))
  }, [rows, query, sort, direction, groupBy])

  const dialogKey = dialog && dialog.kind !== "create" ? dialog.key : null
  const dialogBindings = dialogKey
    ? data.bindings.filter((binding) => binding.key_id === dialogKey.id)
    : []

  const notReady = keyDataNotReady(data)
  if (notReady) {
    return notReady
  }
  return (
    <div className="space-y-4">
      <div className="space-y-1">
        <h3 className="text-lg font-semibold tracking-tight">All keys</h3>
        <p className="text-sm text-muted-foreground">
          {data.keys.length} named {data.keys.length === 1 ? "key" : "keys"}{" "}
          across providers. Counts include direct workspace and preset
          assignments.
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          value={query}
          placeholder="Find provider or key"
          aria-label="Find provider or key"
          className="h-8 max-w-xs"
          onChange={(event) => setQuery(event.target.value)}
        />
        <div className="ml-auto flex items-center gap-2">
          <ListSortSelect
            options={ALL_KEYS_SORTS}
            field={sort}
            direction={direction}
            onChange={(field, nextDirection) => {
              setSort(field)
              setDirection(nextDirection)
            }}
          />
          <GroupByMenu groupBy={groupBy} onChange={setGroupBy} />
        </div>
      </div>
      <div className="divide-y rounded-md border">
        <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,10rem)_minmax(0,1fr)_5rem] gap-3 px-3 py-2 text-xs text-muted-foreground">
          <span>Credentials</span>
          <span>Provider</span>
          <span>Assigned to</span>
          <span />
        </div>
        {sections.map((section) => (
          <div key={section.name || "all"} className="divide-y">
            {section.name ? (
              <div className="bg-muted/40 px-3 py-1.5 text-xs font-medium">
                {section.name}{" "}
                <span className="text-muted-foreground">
                  {section.items.length}
                </span>
              </div>
            ) : null}
            {section.items.map((row) => (
              <div
                key={row.key.id}
                className="grid grid-cols-[minmax(0,1fr)_minmax(0,10rem)_minmax(0,1fr)_5rem] items-center gap-3 px-3 py-2"
              >
                <div className="min-w-0 space-y-0.5">
                  <span className="block truncate text-sm">{row.key.name}</span>
                  <span className="flex items-center gap-2 text-xs text-muted-foreground">
                    {AUTH_METHOD_LABELS[row.key.auth_method]}
                    <KeyStatus providerKey={row.key} />
                  </span>
                </div>
                <button
                  type="button"
                  className="flex min-w-0 items-center gap-2 text-left text-xs hover:underline"
                  onClick={() => onOpenProvider(row.key.provider)}
                >
                  <ProviderIcon
                    className="size-4 shrink-0 rounded-sm"
                    providerId={getProviderIconId(row.key.provider)}
                  />
                  <span className="truncate">{row.providerLabel}</span>
                </button>
                {row.key.is_corrupted ? (
                  <span className="truncate text-xs text-muted-foreground">
                    {row.where}
                  </span>
                ) : (
                  <button
                    type="button"
                    className="min-w-0 truncate text-left text-xs underline-offset-2 hover:underline"
                    aria-label={`Edit assignments for ${row.key.name}`}
                    onClick={() => setDialog({ kind: "assign", key: row.key })}
                  >
                    {row.where}
                  </button>
                )}
                <Button
                  size="sm"
                  variant={row.key.is_corrupted ? "outline" : "ghost"}
                  className={cn(
                    "justify-self-end",
                    row.key.is_corrupted &&
                      "text-destructive hover:text-destructive"
                  )}
                  onClick={() => setDialog({ kind: "edit", key: row.key })}
                >
                  {row.key.is_corrupted ? "Repair" : "Edit"}
                </Button>
              </div>
            ))}
          </div>
        ))}
        {!sections.length ? (
          <p className="px-3 py-4 text-sm text-muted-foreground">
            {data.keys.length ? "No matching keys." : "No named keys yet."}
          </p>
        ) : null}
      </div>

      {dialog?.kind === "edit" ? (
        <ProviderKeyDialog
          open
          onOpenChange={(open) => !open && setDialog(null)}
          provider={dialog.key.provider}
          providerLabel={providerLabel(dialog.key.provider)}
          providerKey={dialog.key}
          keyBindings={dialogBindings}
          names={data.names}
        />
      ) : null}
      {dialog?.kind === "assign" ? (
        <KeyAssignmentsDialog
          open
          onOpenChange={(open) => !open && setDialog(null)}
          providerKey={dialog.key}
          providerLabel={providerLabel(dialog.key.provider)}
          bindings={data.bindings}
          keysById={data.keysById}
          workspaces={data.workspaces}
        />
      ) : null}
    </div>
  )
}
