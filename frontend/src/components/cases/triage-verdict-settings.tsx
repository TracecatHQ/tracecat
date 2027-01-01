"use client"

import { type ReactNode, useId, useState } from "react"
import type {
  CaseTriageSettingsRead,
  CaseTriageSettingsUpdate,
  CaseVerdict,
} from "@/client"
import { VERDICTS } from "@/components/cases/case-categories"
import { TriagePercentInput } from "@/components/cases/triage-percent-input"
import { TriageVerdictIcon } from "@/components/cases/triage-status-icon"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Checkbox } from "@/components/ui/checkbox"
import { getApiErrorDetail } from "@/lib/errors"
import {
  ALWAYS_NEEDS_REVIEW_VERDICT,
  DEFAULT_MIN_CONFIDENCE_BPS,
  DEFAULT_NEEDS_REVIEW_VERDICTS,
  formatBps,
  MIN_CUTOFF_BPS,
  TRIAGE_VERDICTS,
} from "@/lib/triage"

/** Props for {@link TriageVerdictSettings}. */
export interface TriageVerdictSettingsProps {
  settings: CaseTriageSettingsRead
  disabled?: boolean
  /** Saves the changed settings. Rejects with the API error on failure. */
  onSave: (update: CaseTriageSettingsUpdate) => Promise<unknown>
}

/**
 * How the agent's malicious or benign pick becomes the case verdict: the two
 * confidence cut-offs, and for each verdict triage can save, when it is saved
 * and whether an analyst must review it.
 */
export function TriageVerdictSettings({
  settings,
  disabled,
  onSave,
}: TriageVerdictSettingsProps) {
  const [failure, setFailure] = useState<{
    settings: CaseTriageSettingsRead
    message: string
  }>()
  // Any saved change, here or in another section, may have resolved it.
  const error = failure?.settings === settings ? failure.message : undefined
  const errorId = useId()
  const malicious =
    settings.malicious_min_confidence_bps ?? DEFAULT_MIN_CONFIDENCE_BPS
  const benign =
    settings.benign_min_confidence_bps ?? DEFAULT_MIN_CONFIDENCE_BPS
  const needsReview =
    settings.needs_review_verdicts ?? DEFAULT_NEEDS_REVIEW_VERDICTS

  const conditions: Record<(typeof TRIAGE_VERDICTS)[number], ReactNode> = {
    true_positive: `Malicious, at least ${formatBps(malicious, 2)} confident`,
    suspicious: `Malicious, less than ${formatBps(malicious, 2)} confident`,
    benign: `Benign, at least ${formatBps(benign, 2)} confident`,
    unknown: `Benign, less than ${formatBps(benign, 2)} confident, or no cited tool call backs the pick`,
  }

  async function save(update: CaseTriageSettingsUpdate) {
    setFailure(undefined)
    try {
      await onSave(update)
    } catch (cause) {
      setFailure({
        settings,
        message: getApiErrorDetail(cause) ?? "Could not save this change.",
      })
      throw cause
    }
  }

  function toggle(verdict: CaseVerdict, checked: boolean) {
    save({
      needs_review_verdicts: TRIAGE_VERDICTS.filter((candidate) =>
        candidate === verdict ? checked : needsReview.includes(candidate)
      ),
    }).catch(() => undefined)
  }

  return (
    <SettingsSection
      title="Case verdict"
      description="The agent picks malicious or benign. Its confidence decides which verdict the case gets. Changes apply to runs that finish later."
    >
      <SettingsCard>
        <SettingsRow
          label="Malicious cut-off"
          description="Confidence a malicious pick needs to become a true positive. From 50% to 100%."
        >
          <TriagePercentInput
            label="Malicious cut-off"
            bps={malicious}
            minBps={MIN_CUTOFF_BPS}
            onSave={(bps) => save({ malicious_min_confidence_bps: bps })}
          />
        </SettingsRow>
        <SettingsRow
          label="Benign cut-off"
          description="Confidence a benign pick needs to become benign. From 50% to 100%."
        >
          <TriagePercentInput
            label="Benign cut-off"
            bps={benign}
            minBps={MIN_CUTOFF_BPS}
            onSave={(bps) => save({ benign_min_confidence_bps: bps })}
          />
        </SettingsRow>
        <fieldset
          aria-label="Verdicts that need review"
          className="min-w-0 space-y-3 p-4"
          aria-describedby={error ? errorId : undefined}
        >
          <div className="space-y-0.5">
            <div className="text-sm font-medium">Needs review</div>
            <p className="text-xs text-muted-foreground">
              Triage saves one of these four verdicts. Ticked ones are flagged
              for an analyst and never auto-closed. Unknown always needs review.
            </p>
          </div>
          <ul className="space-y-2 text-xs">
            {TRIAGE_VERDICTS.map((verdict) => {
              const locked = verdict === ALWAYS_NEEDS_REVIEW_VERDICT
              return (
                <li key={verdict}>
                  <label className="grid grid-cols-[16px_112px_minmax(0,1fr)] items-start gap-2 leading-4">
                    <Checkbox
                      aria-label={`${VERDICTS[verdict].label} needs review`}
                      checked={locked || needsReview.includes(verdict)}
                      disabled={disabled || locked}
                      onCheckedChange={(checked) =>
                        toggle(verdict, checked === true)
                      }
                    />
                    <span className="flex items-center gap-1.5 font-medium">
                      <TriageVerdictIcon verdict={verdict} />
                      {VERDICTS[verdict].label}
                    </span>
                    <span className="text-muted-foreground">
                      {conditions[verdict]}
                    </span>
                  </label>
                </li>
              )
            })}
          </ul>
          {error ? (
            <p
              id={errorId}
              role="alert"
              className="break-words text-xs text-red-600 dark:text-red-400"
            >
              {error}
            </p>
          ) : null}
        </fieldset>
      </SettingsCard>
    </SettingsSection>
  )
}
