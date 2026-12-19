"use client"

import { Trash2 } from "lucide-react"
import { useEffect, useRef, useState } from "react"
import type { AgentOtelSettingsUpdate } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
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
import { Switch } from "@/components/ui/switch"
import { toast } from "@/components/ui/use-toast"
import { useOrgAgentOtelSettings } from "@/hooks/use-org-agent-otel-settings"
import {
  type AgentOtelForm,
  type AgentOtelPrivacyFlagKey,
  type AgentOtelResourceAttribute,
  type AgentOtelSignals,
  type AgentOtelTemporality,
  agentOtelConfigToEnvMap,
  emptyAgentOtelForm,
  envMapToAgentOtelConfig,
  envMapToForm,
  formToEnvMap,
  newResourceAttributeRow,
  validateAgentOtelHeaderEntries,
  validateForm,
} from "@/lib/agent-otel"

/** Radix Select forbids an empty item value, so unset is a named sentinel. */
const UNSET_OPTION = "default"

const SIGNAL_LABELS: { key: keyof AgentOtelSignals; label: string }[] = [
  { key: "traces", label: "Traces" },
  { key: "metrics", label: "Metrics" },
  { key: "logs", label: "Logs" },
]

const PRIVACY_FLAG_LABELS: { key: AgentOtelPrivacyFlagKey; label: string }[] = [
  { key: "metricsIncludeSessionId", label: "Include session ID in metrics" },
  { key: "metricsIncludeVersion", label: "Include version in metrics" },
  { key: "metricsIncludeAccountUuid", label: "Include account ID in metrics" },
  { key: "logUserPrompts", label: "Log user prompts" },
  { key: "logToolDetails", label: "Log tool details" },
  { key: "logToolContent", label: "Log tool content" },
]

/** A structured, write-only collector header row. */
interface HeaderRow {
  id: string
  name: string
  value: string
}

/** Generate a stable client-side id for a new header row. */
function newHeaderRow(): HeaderRow {
  return { id: crypto.randomUUID(), name: "", value: "" }
}

/** Organization telemetry, export preferences, and write-only collector headers. */
export function OrgAgentOtelSettings() {
  const canUpdateSettings = useScopeCheck("org:settings:update")
  const {
    agentOtelSettings,
    agentOtelSettingsIsLoading,
    updateAgentOtelSettings,
    updateAgentOtelSettingsIsPending,
  } = useOrgAgentOtelSettings()
  const [enabled, setEnabled] = useState(false)
  const [form, setForm] = useState<AgentOtelForm>(emptyAgentOtelForm)
  const [headerRows, setHeaderRows] = useState<HeaderRow[]>([])
  const [newAttributes, setNewAttributes] = useState<
    AgentOtelResourceAttribute[]
  >([])
  const [enableAfterEndpoint, setEnableAfterEndpoint] = useState(false)
  const [confirmClearHeaders, setConfirmClearHeaders] = useState(false)
  const [headersDialogOpen, setHeadersDialogOpen] = useState(false)
  const saving = useRef(false)
  const settingsLoadFailed =
    !agentOtelSettingsIsLoading && agentOtelSettings === undefined
  const editingDisabled =
    canUpdateSettings !== true ||
    agentOtelSettingsIsLoading ||
    settingsLoadFailed ||
    updateAgentOtelSettingsIsPending
  const telemetryEnabled = enabled || enableAfterEndpoint
  const fieldsDisabled = !telemetryEnabled || editingDisabled
  const serverConfig = agentOtelSettings?.agent_otel_config
  const serverSignature = JSON.stringify(serverConfig ?? null)
  const lastServerSignature = useRef<string | undefined>(undefined)

  useEffect(() => {
    if (serverSignature !== lastServerSignature.current) {
      lastServerSignature.current = serverSignature
      setEnabled(serverConfig?.enabled ?? false)
      setForm(envMapToForm(agentOtelConfigToEnvMap(serverConfig)))
    }
  }, [serverConfig, serverSignature])

  async function persist(requestBody: AgentOtelSettingsUpdate) {
    if (editingDisabled || saving.current) {
      return false
    }
    saving.current = true
    try {
      await updateAgentOtelSettings({ requestBody })
      return true
    } catch {
      return false
    } finally {
      saving.current = false
    }
  }

  async function persistConfig(nextEnabled: boolean, nextForm: AgentOtelForm) {
    const issue = validateForm(nextForm, {
      requireOtlpEndpoint: nextEnabled,
    })[0]
    if (issue) {
      toast({
        title: "Invalid telemetry settings",
        description: issue
          .replaceAll("OTEL_EXPORTER_OTLP_ENDPOINT", "Collector endpoint")
          .replaceAll("OTEL_METRIC_EXPORT_INTERVAL", "Metric export interval")
          .replaceAll("OTEL_LOGS_EXPORT_INTERVAL", "Logs export interval")
          .replaceAll("OTEL_RESOURCE_ATTRIBUTES", "Resource attributes"),
        variant: "destructive",
      })
      return false
    }
    const previousSignature = lastServerSignature.current
    const saved = await persist({
      agent_otel_config: envMapToAgentOtelConfig(
        nextEnabled,
        formToEnvMap(nextForm)
      ),
    })
    if (saved) {
      if (lastServerSignature.current === previousSignature) {
        setEnabled(nextEnabled)
        setForm(nextForm)
      }
      setEnableAfterEndpoint(false)
    }
    return saved
  }

  async function handleEnabledChange(next: boolean) {
    if (!next && enableAfterEndpoint) {
      setEnableAfterEndpoint(false)
      return
    }
    if (
      next &&
      !form.endpoint.trim() &&
      Object.values(form.signals).some(Boolean)
    ) {
      setEnableAfterEndpoint(true)
      return
    }
    await persistConfig(next, form)
  }

  async function saveField(patch: Partial<AgentOtelForm>) {
    if (!(await persistConfig(telemetryEnabled, { ...form, ...patch }))) {
      throw new Error("Telemetry setting was not saved.")
    }
  }

  function toggleSignal(key: keyof AgentOtelSignals, checked: boolean) {
    void persistConfig(telemetryEnabled, {
      ...form,
      signals: { ...form.signals, [key]: checked },
    })
  }

  function handleFlagChange(key: AgentOtelPrivacyFlagKey, checked: boolean) {
    void persistConfig(telemetryEnabled, {
      ...form,
      flags: { ...form.flags, [key]: checked },
    })
  }

  function handleTemporalityChange(next: string) {
    let temporality: AgentOtelTemporality = ""
    if (next === "delta" || next === "cumulative") {
      temporality = next
    }
    void persistConfig(telemetryEnabled, { ...form, temporality })
  }

  async function saveAttribute(
    row: AgentOtelResourceAttribute,
    patch: Partial<AgentOtelResourceAttribute>
  ) {
    const next = { ...row, ...patch }
    const isNew = newAttributes.some(({ id }) => id === row.id)
    if (isNew && (!next.name.trim() || !next.value.trim())) {
      setNewAttributes((rows) =>
        rows.map((draft) => (draft.id === row.id ? next : draft))
      )
      return
    }
    const resourceAttributes = isNew
      ? [...form.resourceAttributes, next]
      : form.resourceAttributes.map((attribute) =>
          attribute.id === row.id ? next : attribute
        )
    await saveField({ resourceAttributes })
    if (isNew) {
      setNewAttributes((rows) => rows.filter(({ id }) => id !== row.id))
    }
  }

  function handleRemoveAttribute(id: string) {
    if (newAttributes.some((row) => row.id === id)) {
      setNewAttributes((rows) => rows.filter((row) => row.id !== id))
      return
    }
    void persistConfig(telemetryEnabled, {
      ...form,
      resourceAttributes: form.resourceAttributes.filter(
        (row) => row.id !== id
      ),
    })
  }

  function handleHeaderRowChange(id: string, patch: Partial<HeaderRow>) {
    setHeaderRows((rows) =>
      rows.map((row) => (row.id === id ? { ...row, ...patch } : row))
    )
  }

  const nonEmptyHeaderRows = headerRows.filter(
    (row) => row.name.trim() !== "" || row.value.trim() !== ""
  )
  const headerIssues = validateAgentOtelHeaderEntries(nonEmptyHeaderRows)

  async function replaceHeaders() {
    if (nonEmptyHeaderRows.length === 0 || headerIssues.length > 0) {
      return
    }
    const headers = Object.fromEntries(
      nonEmptyHeaderRows.map((row) => [row.name.trim(), row.value.trim()])
    )
    if (await persist({ agent_otel_headers: headers })) {
      setHeaderRows([])
      setHeadersDialogOpen(false)
    }
  }

  async function clearHeaders() {
    if (await persist({ agent_otel_headers: {} })) {
      setHeaderRows([])
    }
  }

  return (
    <>
      <SettingsSection title="Telemetry">
        <SettingsCard>
          <SettingsRow
            label={
              <Label htmlFor="agent-telemetry-enabled">
                Enable agent telemetry
              </Label>
            }
            description={
              <>
                Export telemetry from agent runs in this organization.
                {enableAfterEndpoint && (
                  <span className="block">
                    Add a collector endpoint to turn on telemetry.
                  </span>
                )}
                {settingsLoadFailed && (
                  <span role="alert" className="block text-destructive">
                    Could not load telemetry settings. Editing is disabled.
                  </span>
                )}
                {canUpdateSettings === false && !settingsLoadFailed && (
                  <span className="block">
                    You do not have permission to update these settings.
                  </span>
                )}
              </>
            }
          >
            <Switch
              id="agent-telemetry-enabled"
              checked={telemetryEnabled}
              onCheckedChange={handleEnabledChange}
              disabled={editingDisabled}
            />
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>

      <SettingsSection title="Connection">
        <SettingsCard>
          <SettingsRow
            label={<Label htmlFor="otel-endpoint">Collector endpoint</Label>}
            description="URL where agent telemetry is sent."
          >
            <AutoSaveInput
              id="otel-endpoint"
              normalize={(value) => value.trim()}
              value={form.endpoint}
              onSave={(value) => saveField({ endpoint: value.trim() })}
              disabled={fieldsDisabled}
              placeholder="https://collector.example.com"
              className="h-8 w-60"
            />
          </SettingsRow>
          <SettingsRow
            label={
              <Label htmlFor="otel-metric-interval">
                Metric export interval (ms)
              </Label>
            }
            description="Time between metric exports."
          >
            <AutoSaveInput
              id="otel-metric-interval"
              type="number"
              min={1}
              step={1}
              inputMode="numeric"
              value={form.metricIntervalMs}
              onSave={(value) => saveField({ metricIntervalMs: value.trim() })}
              disabled={fieldsDisabled}
              placeholder="60000"
              className="h-8 w-48"
            />
          </SettingsRow>
          <SettingsRow
            label={
              <Label htmlFor="otel-logs-interval">
                Logs export interval (ms)
              </Label>
            }
            description="Time between log exports."
          >
            <AutoSaveInput
              id="otel-logs-interval"
              type="number"
              min={1}
              step={1}
              inputMode="numeric"
              value={form.logsIntervalMs}
              onSave={(value) => saveField({ logsIntervalMs: value.trim() })}
              disabled={fieldsDisabled}
              placeholder="5000"
              className="h-8 w-48"
            />
          </SettingsRow>
          <SettingsRow
            label={
              <Label htmlFor="otel-temporality">Metrics temporality</Label>
            }
            description="Choose how metric values accumulate between exports."
          >
            <Select
              value={form.temporality || UNSET_OPTION}
              onValueChange={handleTemporalityChange}
              disabled={fieldsDisabled}
            >
              <SelectTrigger id="otel-temporality" className="h-8 w-48">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={UNSET_OPTION}>Default</SelectItem>
                <SelectItem value="delta">Delta</SelectItem>
                <SelectItem value="cumulative">Cumulative</SelectItem>
              </SelectContent>
            </Select>
          </SettingsRow>
          <SettingsRow
            label="Signals"
            description="Choose which signals to export."
          >
            <div className="flex flex-wrap justify-end gap-4">
              {SIGNAL_LABELS.map(({ key, label }) => (
                <div key={key} className="flex items-center gap-2">
                  <Checkbox
                    id={`otel-signal-${key}`}
                    checked={form.signals[key]}
                    onCheckedChange={(checked) =>
                      toggleSignal(key, checked === true)
                    }
                    disabled={fieldsDisabled}
                  />
                  <Label htmlFor={`otel-signal-${key}`} className="font-normal">
                    {label}
                  </Label>
                </div>
              ))}
            </div>
          </SettingsRow>
          <SettingsRow
            label="Headers"
            description="Replace all saved headers with the entries you provide."
          >
            <div className="flex items-center gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => {
                  setHeaderRows([newHeaderRow()])
                  setHeadersDialogOpen(true)
                }}
                disabled={fieldsDisabled}
              >
                Replace headers
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => setConfirmClearHeaders(true)}
                disabled={fieldsDisabled}
                className="text-destructive hover:text-destructive"
              >
                Clear saved headers
              </Button>
            </div>
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>

      <SettingsSection title="Exported data">
        <SettingsCard>
          {PRIVACY_FLAG_LABELS.map(({ key, label }) => (
            <SettingsRow
              key={key}
              label={<Label htmlFor={`otel-flag-${key}`}>{label}</Label>}
            >
              <Checkbox
                id={`otel-flag-${key}`}
                checked={form.flags[key]}
                onCheckedChange={(checked) =>
                  handleFlagChange(key, checked === true)
                }
                disabled={fieldsDisabled}
              />
            </SettingsRow>
          ))}
          <SettingsRow
            label="Resource attributes"
            description="Attach attributes to every exported signal."
          >
            <div className="w-72 space-y-2">
              {(form.resourceAttributes.length > 0 ||
                newAttributes.length > 0) && (
                <div className="space-y-2">
                  {[...form.resourceAttributes, ...newAttributes].map((row) => (
                    <div key={row.id} className="flex items-center gap-2">
                      <AutoSaveInput
                        value={row.name}
                        onSave={(name) =>
                          saveAttribute(row, { name: name.trim() })
                        }
                        disabled={fieldsDisabled}
                        placeholder="Attribute name"
                        className="text-xs"
                      />
                      <AutoSaveInput
                        value={row.value}
                        onSave={(value) =>
                          saveAttribute(row, { value: value.trim() })
                        }
                        disabled={fieldsDisabled}
                        placeholder="Attribute value"
                        className="text-xs"
                      />
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        onClick={() => handleRemoveAttribute(row.id)}
                        disabled={fieldsDisabled}
                        aria-label="Remove attribute"
                      >
                        <Trash2 className="size-4" />
                      </Button>
                    </div>
                  ))}
                </div>
              )}
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() =>
                  setNewAttributes((rows) => [
                    ...rows,
                    newResourceAttributeRow(),
                  ])
                }
                disabled={fieldsDisabled}
              >
                Add attribute
              </Button>
            </div>
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>
      <Dialog
        open={headersDialogOpen}
        onOpenChange={(open) => {
          setHeadersDialogOpen(open)
          if (!open) {
            setHeaderRows([])
          }
        }}
      >
        <DialogContent size="md">
          <DialogHeader>
            <DialogTitle>Replace headers</DialogTitle>
            <DialogDescription>
              These entries replace every saved collector header. Saved values
              are never shown again.
            </DialogDescription>
          </DialogHeader>
          <DialogBody>
            <div className="space-y-2">
              {headerRows.map((row) => (
                <div
                  key={row.id}
                  className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] items-center gap-2"
                >
                  <Input
                    value={row.name}
                    onChange={(e) =>
                      handleHeaderRowChange(row.id, {
                        name: e.target.value,
                      })
                    }
                    disabled={fieldsDisabled}
                    placeholder="Header name"
                    className="text-xs"
                  />
                  <Input
                    type="password"
                    value={row.value}
                    onChange={(e) =>
                      handleHeaderRowChange(row.id, {
                        value: e.target.value,
                      })
                    }
                    disabled={fieldsDisabled}
                    placeholder="Header value"
                    className="text-xs"
                  />
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    onClick={() =>
                      setHeaderRows((rows) =>
                        rows.filter(({ id }) => id !== row.id)
                      )
                    }
                    disabled={fieldsDisabled}
                    aria-label="Remove header"
                  >
                    <Trash2 className="size-4" />
                  </Button>
                </div>
              ))}
            </div>
            {headerIssues.length > 0 && (
              <p className="text-xs text-destructive" role="alert">
                {headerIssues[0]}
              </p>
            )}
            <div>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() =>
                  setHeaderRows((rows) => [...rows, newHeaderRow()])
                }
                disabled={fieldsDisabled}
              >
                Add header
              </Button>
            </div>
          </DialogBody>
          <DialogFooter>
            <Button
              type="button"
              size="sm"
              onClick={replaceHeaders}
              disabled={
                fieldsDisabled ||
                nonEmptyHeaderRows.length === 0 ||
                headerIssues.length > 0
              }
            >
              Replace headers
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <AlertDialog
        open={confirmClearHeaders}
        onOpenChange={setConfirmClearHeaders}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Clear saved headers?</AlertDialogTitle>
            <AlertDialogDescription>
              Agent telemetry will be sent without collector headers.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={clearHeaders}>
              Clear headers
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
