"use client"

import { CheckCircle2Icon, CircleDashedIcon, CircleIcon } from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type {
  AgentStatusRead,
  BuiltinBundleRead,
  ConnectionAuthRead,
  ConnectionRead,
  ConnectionStatus,
  ModelUnavailableReason,
} from "@/client"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { toast } from "@/components/ui/use-toast"
import {
  useBuiltinBundle,
  useInstallBuiltinBundle,
  useSaveConnection,
} from "@/hooks/use-builtin-bundle"
import { cn } from "@/lib/utils"

const STATUS_LABEL: Record<ConnectionStatus, string> = {
  connected: "Connected",
  incomplete: "Incomplete",
  not_connected: "Not connected",
}

const MODEL_REASON: Record<ModelUnavailableReason, string> = {
  no_default: "Your organization has no default model yet.",
  not_enabled: "The default model isn't enabled for this workspace.",
  no_credentials: "The default model's provider has no credentials.",
}

export function BuiltinBundleOnboarding({
  workspaceId,
}: {
  workspaceId: string
}) {
  const { bundle, bundleLoading, bundleError, refetchBundle } =
    useBuiltinBundle(workspaceId)

  if (bundleLoading) {
    return <CenteredSpinner />
  }
  if (bundleError || !bundle) {
    return (
      <div className="container max-w-4xl py-8">
        <AlertNotification
          level="error"
          message="Could not load the builtin bundle."
        />
      </div>
    )
  }

  return (
    <div className="container flex max-w-4xl flex-col gap-10 py-8">
      <header className="space-y-1">
        <h1 className="text-xl font-semibold">Set up your SOC</h1>
        <p className="text-sm text-muted-foreground">
          Connect the tools you use. Each connection unlocks builtin skills, and
          an agent is ready once every required slot has one.
        </p>
      </header>
      <ConnectStep workspaceId={workspaceId} bundle={bundle} />
      <ModelStep bundle={bundle} onRecheck={() => refetchBundle()} />
      <InstallStep workspaceId={workspaceId} bundle={bundle} />
      <ReviewStep workspaceId={workspaceId} bundle={bundle} />
    </div>
  )
}

function Step({
  number,
  title,
  done,
  description,
  children,
}: {
  number: number
  title: string
  done: boolean
  description: string
  children: React.ReactNode
}) {
  return (
    <section className="space-y-4">
      <div className="flex items-start gap-3">
        <div
          className={cn(
            "flex size-6 shrink-0 items-center justify-center rounded-full border text-xs",
            done && "border-emerald-500 bg-emerald-500 text-white"
          )}
        >
          {done ? <CheckCircle2Icon className="size-4" /> : number}
        </div>
        <div className="space-y-0.5">
          <h2 className="text-sm font-semibold">{title}</h2>
          <p className="text-xs text-muted-foreground">{description}</p>
        </div>
      </div>
      <div className="pl-9">{children}</div>
    </section>
  )
}

function StatusBadge({ status }: { status: ConnectionStatus }) {
  return (
    <Badge
      variant={status === "connected" ? "default" : "outline"}
      className={cn(
        "font-normal",
        status === "connected" && "bg-emerald-600 hover:bg-emerald-600",
        status === "incomplete" && "border-amber-500 text-amber-600"
      )}
    >
      {STATUS_LABEL[status]}
    </Badge>
  )
}

/* ── Step 1: connections ───────────────────────────────────────────────── */

function ConnectStep({
  workspaceId,
  bundle,
}: {
  workspaceId: string
  bundle: BuiltinBundleRead
}) {
  const connected = bundle.connections.filter((c) => c.status === "connected")
  return (
    <Step
      number={1}
      title="Connect your tools"
      done={connected.length > 0}
      description={`${connected.length} of ${bundle.connections.length} connected. Credentials and settings are saved to the default environment.`}
    >
      <div className="space-y-6">
        {bundle.categories.map((category) => {
          const connections = bundle.connections.filter(
            (c) => c.category === category.id
          )
          if (connections.length === 0) return null
          return (
            <div key={category.id} className="space-y-2">
              <h3 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                {category.name}
              </h3>
              <div className="divide-y rounded-md border">
                {connections.map((connection) => (
                  <ConnectionRow
                    key={connection.id}
                    workspaceId={workspaceId}
                    connection={connection}
                  />
                ))}
              </div>
            </div>
          )
        })}
      </div>
    </Step>
  )
}

function ConnectionRow({
  workspaceId,
  connection,
}: {
  workspaceId: string
  connection: ConnectionRead
}) {
  const [open, setOpen] = useState(false)
  return (
    <div className="px-4 py-3">
      <div className="flex items-center justify-between gap-4">
        <div className="min-w-0 space-y-0.5">
          <div className="flex items-center gap-2">
            <span className="text-sm font-medium">{connection.name}</span>
            <StatusBadge status={connection.status} />
          </div>
          <p className="truncate text-xs text-muted-foreground">
            Unlocks {(connection.unlocks_skills ?? []).join(", ") || "nothing"}
          </p>
        </div>
        <Button
          size="sm"
          variant={connection.status === "connected" ? "outline" : "default"}
          onClick={() => setOpen((value) => !value)}
        >
          {open
            ? "Close"
            : connection.status === "connected"
              ? "Edit"
              : "Connect"}
        </Button>
      </div>
      {open && (
        <ConnectionForm
          workspaceId={workspaceId}
          connection={connection}
          onSaved={() => setOpen(false)}
        />
      )}
    </div>
  )
}

function ConnectionForm({
  workspaceId,
  connection,
  onSaved,
}: {
  workspaceId: string
  connection: ConnectionRead
  onSaved: () => void
}) {
  const { saveConnection, savePending } = useSaveConnection(workspaceId)
  const [authId, setAuthId] = useState(
    (connection.auth.find((a) => a.satisfied) ?? connection.auth[0]).id
  )
  const [secretValues, setSecretValues] = useState<Record<string, string>>({})
  const [settingValues, setSettingValues] = useState<Record<string, string>>({})
  const auth =
    connection.auth.find((a) => a.id === authId) ?? connection.auth[0]
  const settings = connection.settings ?? []

  // A secret is written whole, so a new secret needs every key; an existing
  // one may keep its keys by leaving them all blank.
  const enteredKeys = (auth.keys ?? []).filter(
    (key) => (secretValues[key] ?? "").trim() !== ""
  )
  const partialSecret =
    auth.kind === "secret" &&
    enteredKeys.length > 0 &&
    enteredKeys.length < (auth.keys ?? []).length

  async function onSave() {
    try {
      await saveConnection({ connection, auth, secretValues, settingValues })
      toast({ title: `Saved ${connection.name}` })
      onSaved()
    } catch (error) {
      toast({
        title: `Could not save ${connection.name}`,
        description: error instanceof Error ? error.message : String(error),
        variant: "destructive",
      })
    }
  }

  return (
    <div className="mt-4 space-y-4 rounded-md bg-muted/40 p-4">
      {connection.auth.length > 1 && (
        <div className="flex flex-wrap gap-2">
          {connection.auth.map((alternative) => (
            <Button
              key={alternative.id}
              size="sm"
              variant={alternative.id === auth.id ? "secondary" : "ghost"}
              onClick={() => setAuthId(alternative.id)}
            >
              {alternative.name}
              {alternative.satisfied && (
                <CheckCircle2Icon className="ml-1 size-3 text-emerald-600" />
              )}
            </Button>
          ))}
        </div>
      )}
      <AuthFields
        workspaceId={workspaceId}
        auth={auth}
        values={secretValues}
        onChange={(key, value) =>
          setSecretValues((current) => ({ ...current, [key]: value }))
        }
      />
      {settings.length > 0 && (
        <div className="space-y-3">
          <p className="text-xs text-muted-foreground">
            Settings, saved to the variable{" "}
            <code className="text-xs">{connection.settings_variable}</code>
          </p>
          {settings.map((setting) => (
            <div key={setting.key} className="space-y-1">
              <Label className="text-xs">
                {setting.name}
                {setting.required ? " *" : " (optional)"}
                {setting.is_set && (
                  <span className="ml-2 text-muted-foreground">set</span>
                )}
              </Label>
              <Input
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
            </div>
          ))}
        </div>
      )}
      {partialSecret && (
        <p className="text-xs text-amber-600">
          Enter every key: the secret is saved whole.
        </p>
      )}
      <Button
        size="sm"
        disabled={savePending || partialSecret}
        onClick={onSave}
      >
        {savePending ? "Saving..." : "Save"}
      </Button>
    </div>
  )
}

function AuthFields({
  workspaceId,
  auth,
  values,
  onChange,
}: {
  workspaceId: string
  auth: ConnectionAuthRead
  values: Record<string, string>
  onChange: (key: string, value: string) => void
}) {
  if (auth.kind === "oauth") {
    return (
      <p className="text-xs">
        {auth.satisfied ? "Connected with OAuth. " : ""}
        <Link
          className="underline"
          href={`/workspaces/${workspaceId}/integrations`}
        >
          {auth.satisfied ? "Manage" : "Connect"} {auth.provider_id} in
          Integrations
        </Link>
      </p>
    )
  }
  const missing = new Set(auth.missing_keys ?? [])
  return (
    <div className="space-y-3">
      <p className="text-xs text-muted-foreground">
        Saved to the secret <code className="text-xs">{auth.secret}</code>
      </p>
      {(auth.keys ?? []).map((key) => (
        <div key={key} className="space-y-1">
          <Label className="text-xs">
            {key}
            {!missing.has(key) && (
              <span className="ml-2 text-muted-foreground">set</span>
            )}
          </Label>
          <Input
            type="password"
            autoComplete="off"
            placeholder={
              missing.has(key) ? "" : "Leave blank to keep the current value"
            }
            value={values[key] ?? ""}
            onChange={(event) => onChange(key, event.target.value)}
          />
        </div>
      ))}
    </div>
  )
}

/* ── Step 2: default model ─────────────────────────────────────────────── */

function ModelStep({
  bundle,
  onRecheck,
}: {
  bundle: BuiltinBundleRead
  onRecheck: () => void
}) {
  const { model } = bundle
  return (
    <Step
      number={2}
      title="Choose a default model"
      done={model.ready}
      description="Builtin agents use your organization's default model."
    >
      {model.ready ? (
        <p className="text-sm">
          Using{" "}
          <span className="font-medium">
            {model.model_provider}/{model.model_name}
          </span>
        </p>
      ) : (
        <div className="space-y-3">
          <p className="text-sm">
            {model.reason ? MODEL_REASON[model.reason] : "Not ready."} Builtin
            agents are unavailable until this is fixed.
          </p>
          <div className="flex gap-2">
            <Button size="sm" asChild>
              <Link href="/organization/settings/agent" target="_blank">
                Open agent settings
              </Link>
            </Button>
            <Button size="sm" variant="outline" onClick={onRecheck}>
              Check again
            </Button>
          </div>
        </div>
      )}
    </Step>
  )
}

/* ── Step 3: install ───────────────────────────────────────────────────── */

function InstallStep({
  workspaceId,
  bundle,
}: {
  workspaceId: string
  bundle: BuiltinBundleRead
}) {
  const { installBundle, installPending, installError } =
    useInstallBuiltinBundle(workspaceId)
  const { install } = bundle
  const counts = `${bundle.skills.length} skills, ${bundle.agents.length} agents and ${bundle.tables.length} tables`
  return (
    <Step
      number={3}
      title="Install the builtin bundle"
      done={install.installed}
      description={`Adds ${counts} to this workspace. Installing again only adds what's missing.`}
    >
      <div className="space-y-2">
        <Button
          size="sm"
          variant={install.installed ? "outline" : "default"}
          disabled={installPending || bundle.model.reason === "no_default"}
          onClick={() => installBundle()}
        >
          {installPending
            ? "Installing..."
            : install.installed
              ? "Reinstall missing parts"
              : "Install"}
        </Button>
        {bundle.model.reason === "no_default" && (
          <p className="text-xs text-muted-foreground">
            Choose a default model first.
          </p>
        )}
        {installError && (
          <p className="text-xs text-destructive">{installError.message}</p>
        )}
      </div>
    </Step>
  )
}

/* ── Step 4: review ────────────────────────────────────────────────────── */

function ReviewStep({
  workspaceId,
  bundle,
}: {
  workspaceId: string
  bundle: BuiltinBundleRead
}) {
  const ready = bundle.agents.filter((agent) => agent.ready)
  return (
    <Step
      number={4}
      title="Review your agents and tables"
      done={ready.length > 0 && bundle.install.installed}
      description={`${ready.length} of ${bundle.agents.length} agents ready.`}
    >
      <div className="space-y-6">
        <div className="divide-y rounded-md border">
          {bundle.agents.map((agent) => (
            <AgentRow
              key={agent.slug}
              workspaceId={workspaceId}
              agent={agent}
              agentId={bundle.install.agent_ids?.[agent.slug]}
            />
          ))}
        </div>
        <div className="space-y-2">
          <h3 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
            Tables
          </h3>
          <div className="divide-y rounded-md border">
            {bundle.tables.map((table) => {
              const tableId = bundle.install.table_ids?.[table.name]
              return (
                <div key={table.name} className="space-y-0.5 px-4 py-3">
                  <div className="flex items-center gap-2 text-sm font-medium">
                    {tableId ? (
                      <Link
                        className="hover:underline"
                        href={`/workspaces/${workspaceId}/tables/${tableId}`}
                      >
                        {table.name}
                      </Link>
                    ) : (
                      table.name
                    )}
                    {!tableId && (
                      <Badge variant="outline" className="font-normal">
                        Not installed
                      </Badge>
                    )}
                  </div>
                  <p className="text-xs text-muted-foreground">
                    {table.description} Empty until inventory workflows fill it.
                  </p>
                </div>
              )
            })}
          </div>
        </div>
      </div>
    </Step>
  )
}

function AgentRow({
  workspaceId,
  agent,
  agentId,
}: {
  workspaceId: string
  agent: AgentStatusRead
  agentId: string | undefined
}) {
  return (
    <div className="space-y-2 px-4 py-3">
      <div className="flex items-center justify-between gap-4">
        <div className="flex items-center gap-2">
          {agentId ? (
            <Link
              className="text-sm font-medium hover:underline"
              href={`/workspaces/${workspaceId}/agents/${agentId}`}
            >
              {agent.name}
            </Link>
          ) : (
            <span className="text-sm font-medium">{agent.name}</span>
          )}
          <Badge
            variant={agent.ready ? "default" : "outline"}
            className={cn(
              "font-normal",
              agent.ready && "bg-emerald-600 hover:bg-emerald-600"
            )}
          >
            {agent.ready ? "Ready" : "Unavailable"}
          </Badge>
          {!agentId && (
            <Badge variant="outline" className="font-normal">
              Not installed
            </Badge>
          )}
        </div>
      </div>
      <p className="text-xs text-muted-foreground">{agent.description}</p>
      <ul className="space-y-1">
        {agent.slots.map((slot) => {
          const filled = slot.active_skills.length > 0
          const Icon = filled
            ? CheckCircle2Icon
            : slot.required
              ? CircleIcon
              : CircleDashedIcon
          return (
            <li key={slot.category} className="flex items-start gap-2 text-xs">
              <Icon
                className={cn(
                  "mt-0.5 size-3 shrink-0",
                  filled ? "text-emerald-600" : "text-muted-foreground"
                )}
              />
              <span>
                <span className="font-medium">{slot.category_name}</span>
                {slot.required ? "" : " (optional)"}:{" "}
                {filled
                  ? slot.active_skills.join(", ")
                  : `connect ${slot.connections.join(" or ")}`}
              </span>
            </li>
          )
        })}
        {agent.needs_model && (
          <li className="flex items-start gap-2 text-xs">
            <CircleIcon className="mt-0.5 size-3 shrink-0 text-muted-foreground" />
            <span>Choose a default model</span>
          </li>
        )}
      </ul>
    </div>
  )
}
