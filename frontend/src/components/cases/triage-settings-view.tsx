"use client"

import { PlusIcon, Trash2Icon } from "lucide-react"
import { useState } from "react"
import type {
  AutoCloseRule,
  CaseTriageSettingsRead,
  CaseTriageSettingsUpdate,
  CaseVerdict,
} from "@/client"
import { VERDICTS } from "@/components/cases/case-categories"
import { TriagePercentInput } from "@/components/cases/triage-percent-input"
import { TriagePromptEditor } from "@/components/cases/triage-prompt-editor"
import { TriageVerdictSettings } from "@/components/cases/triage-verdict-settings"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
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
import { getApiErrorDetail } from "@/lib/errors"
import { DEFAULT_NEEDS_REVIEW_VERDICTS, isKeyOf } from "@/lib/triage"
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

/**
 * Workspace settings for agentic case triage: the agent, when it runs, the
 * prompt it starts from, and the rules that close a case without an analyst.
 */
export function TriageSettingsView() {
  const workspaceId = useWorkspaceId()
  const { triageSettings, triageSettingsIsLoading, triageSettingsError } =
    useCaseTriageSettings(workspaceId)
  const { updateTriageSettings, isUpdating } =
    useUpdateCaseTriageSettings(workspaceId)
  const { presets, presetsIsLoading } = useAgentPresets(workspaceId)
  const [rulesFailure, setRulesFailure] = useState<{
    settings: CaseTriageSettingsRead | undefined
    message: string
  }>()
  // Any saved change, here or in another section, may have resolved it.
  const rulesError =
    rulesFailure?.settings === triageSettings
      ? rulesFailure?.message
      : undefined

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

  const rules = triageSettings.auto_close_rules ?? []
  const agentSelected = Boolean(triageSettings.agent_preset_id)
  const selectedPresetMissing =
    agentSelected &&
    !presetsIsLoading &&
    !presets?.some((preset) => preset.id === triageSettings.agent_preset_id)

  // The API names every rule it refuses, so its words go under the rules.
  async function saveRules(next: AutoCloseRule[]) {
    setRulesFailure(undefined)
    try {
      await updateTriageSettings({ auto_close_rules: next })
    } catch (error) {
      setRulesFailure({
        settings: triageSettings,
        message:
          getApiErrorDetail(error) ?? "Could not save the auto-close rules.",
      })
      throw error
    }
  }

  function addRule() {
    // A rule on a needs-review verdict is refused, so never start with one.
    const used = new Set([
      ...rules.map((rule) => rule.verdict),
      ...(triageSettings?.needs_review_verdicts ??
        DEFAULT_NEEDS_REVIEW_VERDICTS),
    ])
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
            description="The agent that investigates each new case. Any agent works: triage adds the case and telemetry tools it needs. Choose none to turn auto triage off."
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
            label="Search past cases"
            description="Let the agent look up earlier triaged cases in this workspace as leads."
          >
            <Switch
              aria-label="Search past cases"
              checked={triageSettings.search_past_cases ?? true}
              disabled={isUpdating}
              onCheckedChange={(checked) =>
                saveQuietly({ search_past_cases: checked })
              }
            />
          </SettingsRow>
          <SettingsRow
            label="Search workspace knowledge"
            description="Let the agent search the workspace's knowledge for guidance. It is checked against each case and never cited as evidence."
          >
            <Switch
              aria-label="Search workspace knowledge"
              checked={triageSettings.search_knowledge_enabled ?? true}
              disabled={isUpdating}
              onCheckedChange={(checked) =>
                saveQuietly({ search_knowledge_enabled: checked })
              }
            />
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>

      <TriagePromptEditor
        settings={triageSettings}
        onSave={(template) =>
          updateTriageSettings({ prompt_template: template })
        }
      />

      <TriageVerdictSettings
        settings={triageSettings}
        disabled={isUpdating}
        onSave={updateTriageSettings}
      />

      <SettingsSection
        title="Auto-close rules"
        description="Close a case without an analyst when the saved verdict matches a rule and the agent's confidence is at least the minimum. Verdicts that need review cannot have a rule."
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
                <TriagePercentInput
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
          {rulesError ? (
            <p
              role="alert"
              className="break-words px-4 py-3 text-xs text-red-600 dark:text-red-400"
            >
              {rulesError}
            </p>
          ) : null}
        </SettingsCard>
      </SettingsSection>
    </SettingsPage>
  )
}
