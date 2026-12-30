"use client"

import { PlusIcon, RotateCcwIcon, Trash2Icon } from "lucide-react"
import Link from "next/link"
import type {
  AutoCloseRule,
  CaseSeverity,
  CaseTriageSettingsUpdate,
  CaseVerdict,
} from "@/client"
import { SEVERITIES, VERDICTS } from "@/components/cases/case-categories"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsPage,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { toast } from "@/components/ui/use-toast"
import { useAgentPresets } from "@/hooks/use-agent-presets"
import {
  useCaseTriageSettings,
  useUpdateCaseTriageSettings,
} from "@/hooks/use-case-triage"
import {
  bpsToPercent,
  DEFAULT_SEVERITY_PRIORS_BPS,
  isKeyOf,
  percentToBps,
  TRIAGE_SEVERITY_ORDER,
} from "@/lib/triage"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Select value for "no triage agent", which turns auto triage off. */
const NO_AGENT = "__NO_AGENT__"

/** Confidence a new auto-close rule starts with. */
const NEW_RULE_MIN_CONFIDENCE_BPS = 9_900

/** Verdicts an auto-close rule can match, in menu order. */
const AUTO_CLOSE_VERDICTS: readonly CaseVerdict[] = [
  "false_positive",
  "benign",
  "true_positive",
  "suspicious",
  "disregard",
  "test",
]

function validatePercent(value: string): string | undefined {
  return percentToBps(value) === null
    ? "Enter a number from 0 to 100."
    : undefined
}

function priorsMatchDefaults(priors: Partial<Record<CaseSeverity, number>>) {
  return TRIAGE_SEVERITY_ORDER.every(
    (severity) => priors[severity] === DEFAULT_SEVERITY_PRIORS_BPS[severity]
  )
}

/** A percent input that saves basis points on Enter or blur. */
function PercentInput({
  label,
  bps,
  disabled,
  onSave,
}: {
  label: string
  bps: number
  disabled?: boolean
  onSave: (bps: number) => Promise<void>
}) {
  return (
    <div className="flex items-center gap-1.5">
      <AutoSaveInput
        aria-label={label}
        inputMode="decimal"
        className="h-8 w-20 text-right tabular-nums"
        value={String(bpsToPercent(bps))}
        disabled={disabled}
        validate={validatePercent}
        normalize={(value) => value.trim().replace(/%$/, "").trim()}
        onSave={async (value) => {
          const next = percentToBps(value)
          if (next === null) {
            throw new Error("Invalid percent")
          }
          await onSave(next)
          return String(bpsToPercent(next))
        }}
      />
      <span className="text-xs text-muted-foreground">%</span>
    </div>
  )
}

/**
 * Workspace settings for agentic case triage: the agent, when it runs, the
 * prior per severity, and the rules that close a case without an analyst.
 */
export function TriageSettingsView() {
  const workspaceId = useWorkspaceId()
  const { triageSettings, triageSettingsIsLoading, triageSettingsError } =
    useCaseTriageSettings(workspaceId)
  const { updateTriageSettings, isUpdating } =
    useUpdateCaseTriageSettings(workspaceId)
  const { presets, presetsIsLoading } = useAgentPresets(workspaceId)

  if (triageSettingsIsLoading) {
    return <CenteredSpinner />
  }
  if (triageSettingsError || !triageSettings) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading triage settings: ${triageSettingsError?.message ?? "not found"}`}
      />
    )
  }

  async function save(update: CaseTriageSettingsUpdate) {
    try {
      await updateTriageSettings(update)
    } catch (error) {
      toast({
        variant: "destructive",
        title: "Failed to update triage settings",
        description: "Please try again.",
      })
      throw error
    }
  }

  /** Saves a switch or select; the failure toast is the only feedback. */
  function saveQuietly(update: CaseTriageSettingsUpdate) {
    save(update).catch(() => undefined)
  }

  const priors = triageSettings.severity_priors_bps
  const rules = triageSettings.auto_close_rules ?? []
  const agentSelected = Boolean(triageSettings.agent_preset_id)
  const selectedPresetMissing =
    agentSelected &&
    !presetsIsLoading &&
    !presets?.some((preset) => preset.id === triageSettings.agent_preset_id)

  function saveRules(next: AutoCloseRule[]) {
    return save({ auto_close_rules: next })
  }

  function addRule() {
    const used = new Set(rules.map((rule) => rule.verdict))
    const verdict =
      AUTO_CLOSE_VERDICTS.find((candidate) => !used.has(candidate)) ??
      AUTO_CLOSE_VERDICTS[0]
    saveRules([
      ...rules,
      { verdict, min_confidence_bps: NEW_RULE_MIN_CONFIDENCE_BPS },
    ]).catch(() => undefined)
  }

  return (
    <SettingsPage title="Triage">
      <SettingsSection title="Triage">
        <SettingsCard>
          <SettingsRow
            label="Triage agent"
            description="The agent that investigates each new case. Choose none to turn auto triage off."
          >
            <Select
              value={triageSettings.agent_preset_id ?? NO_AGENT}
              disabled={isUpdating}
              onValueChange={(value) =>
                saveQuietly({
                  agent_preset_id: value === NO_AGENT ? null : value,
                })
              }
            >
              <SelectTrigger aria-label="Triage agent" className="h-8 w-64">
                <SelectValue placeholder="Select an agent" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NO_AGENT}>None - auto triage off</SelectItem>
                {selectedPresetMissing && triageSettings.agent_preset_id ? (
                  <SelectItem value={triageSettings.agent_preset_id}>
                    Unavailable agent
                  </SelectItem>
                ) : null}
                {presets?.map((preset) => (
                  <SelectItem key={preset.id} value={preset.id}>
                    {preset.name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </SettingsRow>
          <SettingsRow
            label="Require payload"
            description="Only triage cases that were created with a payload."
          >
            <Switch
              aria-label="Require payload"
              checked={triageSettings.require_payload ?? false}
              disabled={isUpdating}
              onCheckedChange={(checked) =>
                saveQuietly({ require_payload: checked })
              }
            />
          </SettingsRow>
          <SettingsRow
            label="Re-triage on payload change"
            description="Run triage again when a case's payload changes."
          >
            <Switch
              aria-label="Re-triage on payload change"
              checked={triageSettings.retriage_on_payload_change ?? true}
              disabled={isUpdating}
              onCheckedChange={(checked) =>
                saveQuietly({ retriage_on_payload_change: checked })
              }
            />
          </SettingsRow>
          <SettingsRow
            label="Known hypotheses"
            description="The hypotheses the agent can link a case to."
          >
            <Button asChild variant="outline" size="sm">
              <Link href={`/workspaces/${workspaceId}/cases/hypotheses`}>
                Manage
              </Link>
            </Button>
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>

      <SettingsSection
        title="Prior by severity"
        description="How likely a case is to be malicious before any evidence, by severity."
        action={
          <Button
            variant="outline"
            size="sm"
            disabled={isUpdating || priorsMatchDefaults(priors)}
            onClick={() =>
              saveQuietly({ severity_priors_bps: DEFAULT_SEVERITY_PRIORS_BPS })
            }
          >
            <RotateCcwIcon className="mr-1.5 size-3.5" />
            Reset to defaults
          </Button>
        }
      >
        <SettingsCard>
          {TRIAGE_SEVERITY_ORDER.map((severity) => {
            const config = SEVERITIES[severity]
            const Icon = config.icon
            return (
              <SettingsRow
                key={severity}
                label={
                  <span className="flex items-center gap-2">
                    <Icon className="size-3.5 text-muted-foreground" />
                    {config.label}
                  </span>
                }
              >
                <PercentInput
                  label={`${config.label} prior`}
                  bps={
                    priors[severity] ?? DEFAULT_SEVERITY_PRIORS_BPS[severity]
                  }
                  onSave={(bps) =>
                    save({
                      severity_priors_bps: { ...priors, [severity]: bps },
                    })
                  }
                />
              </SettingsRow>
            )
          })}
        </SettingsCard>
      </SettingsSection>

      <SettingsSection
        title="Auto-close rules"
        description="Close a case without an analyst when the agent's verdict matches a rule and its confidence is at least the minimum."
        action={
          <Button
            variant="outline"
            size="sm"
            disabled={isUpdating}
            onClick={addRule}
          >
            <PlusIcon className="mr-1.5 size-3.5" />
            Add rule
          </Button>
        }
      >
        <SettingsCard>
          {rules.length === 0 ? (
            <div className="px-4 py-6 text-center text-xs text-muted-foreground">
              No auto-close rules. Every triaged case waits for an analyst.
            </div>
          ) : (
            rules.map((rule, index) => (
              <div
                key={`${rule.verdict}-${index}`}
                className="flex items-center gap-3 px-4 py-3"
              >
                <span className="text-xs text-muted-foreground">
                  Verdict is
                </span>
                <Select
                  value={rule.verdict}
                  disabled={isUpdating}
                  onValueChange={(value) => {
                    if (!isKeyOf(VERDICTS, value)) {
                      return
                    }
                    saveRules(
                      rules.map((current, i) =>
                        i === index ? { ...current, verdict: value } : current
                      )
                    ).catch(() => undefined)
                  }}
                >
                  <SelectTrigger
                    aria-label={`Rule ${index + 1} verdict`}
                    className="h-8 w-44"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {AUTO_CLOSE_VERDICTS.map((verdict) => (
                      <SelectItem key={verdict} value={verdict}>
                        {VERDICTS[verdict].label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <span className="text-xs text-muted-foreground">
                  and confidence is at least
                </span>
                <PercentInput
                  label={`Rule ${index + 1} minimum confidence`}
                  bps={rule.min_confidence_bps}
                  onSave={(bps) =>
                    saveRules(
                      rules.map((current, i) =>
                        i === index
                          ? { ...current, min_confidence_bps: bps }
                          : current
                      )
                    )
                  }
                />
                <Button
                  variant="ghost"
                  size="icon"
                  className="ml-auto size-7 text-muted-foreground"
                  aria-label={`Remove rule ${index + 1}`}
                  disabled={isUpdating}
                  onClick={() =>
                    saveRules(rules.filter((_, i) => i !== index)).catch(
                      () => undefined
                    )
                  }
                >
                  <Trash2Icon className="size-3.5" />
                </Button>
              </div>
            ))
          )}
        </SettingsCard>
      </SettingsSection>
    </SettingsPage>
  )
}
