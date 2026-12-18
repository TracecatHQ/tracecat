"use client"

import { SettingsRow } from "@/components/settings/settings-layout"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { useMfaPolicy } from "@/hooks/use-mfa"

export function MfaPolicyCard({
  scope,
  description,
}: {
  scope: "organization" | "platform"
  description: string
}) {
  const { policy, isLoading, updatePolicy, isPending } = useMfaPolicy(scope)
  const id = `mfa-required-${scope}`
  const unavailable = policy ? !policy.webauthn_available : false
  return (
    <SettingsRow
      label={<Label htmlFor={id}>Require security key</Label>}
      description={
        <>
          {description}
          {unavailable && (
            <span className="mt-1 block text-destructive">
              Security keys are unavailable.
            </span>
          )}
        </>
      }
    >
      <Switch
        id={id}
        checked={policy?.mfa_required ?? false}
        disabled={
          isLoading || isPending || (unavailable && !policy?.mfa_required)
        }
        onCheckedChange={(checked) => {
          void updatePolicy(checked).catch(() => undefined)
        }}
      />
    </SettingsRow>
  )
}
