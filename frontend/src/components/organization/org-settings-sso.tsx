"use client"

import { z } from "zod"
import type { SAMLSettingsUpdate } from "@/client"
import { CopyButton } from "@/components/copy-button"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
} from "@/components/settings/settings-layout"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { TooltipProvider } from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { useOrgDomains } from "@/hooks/use-org-domains"
import { useAppInfo, useOrgSamlSettings } from "@/lib/hooks"

const urlSchema = z.string().url()

/** Organization SAML single sign-on configuration. */
export function OrgSettingsSsoForm() {
  const { appInfo } = useAppInfo()
  const { domains } = useOrgDomains()
  const {
    samlSettings,
    samlSettingsIsLoading,
    samlSettingsError,
    updateSamlSettings,
    updateSamlSettingsIsPending,
  } = useOrgSamlSettings()

  if (samlSettingsIsLoading) {
    return <CenteredSpinner />
  }
  if (samlSettingsError || !samlSettings) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Could not load SAML settings.
      </p>
    )
  }

  const isSamlAllowed = appInfo?.auth_allowed_types.includes("saml") ?? false
  const canEnableSaml =
    !appInfo?.ee_multi_tenant ||
    Boolean(domains?.some((domain) => domain.is_active))
  const samlEnabled = samlSettings.saml_enabled
  const samlEnforced = samlSettings.saml_enforced
  const metadataUrlFailed = samlSettings.decryption_failed_keys?.includes(
    "saml_idp_metadata_url"
  )
  const acsUrl = samlSettings.saml_sp_acs_url

  function saveSwitch(requestBody: SAMLSettingsUpdate) {
    void updateSamlSettings({ requestBody }).catch(() => undefined)
  }

  function showDomainError() {
    toast({
      title: "Verify a domain before enabling SAML SSO.",
      variant: "destructive",
    })
  }

  return (
    <SettingsCard>
      <SettingsRow
        label={<Label htmlFor="saml-enabled">Enable SAML SSO</Label>}
        description="Allow members to sign in with SAML."
      >
        <Switch
          id="saml-enabled"
          checked={samlEnabled}
          disabled={!isSamlAllowed || updateSamlSettingsIsPending}
          onCheckedChange={(checked) => {
            if (checked === samlEnabled) return
            if (checked && !canEnableSaml) {
              showDomainError()
              return
            }
            saveSwitch(
              checked
                ? { saml_enabled: true }
                : { saml_enabled: false, saml_enforced: false }
            )
          }}
        />
      </SettingsRow>
      <SettingsRow
        label={<Label htmlFor="saml-enforced">Enforce SAML SSO</Label>}
        description="Require SAML sign-in for members on matching domains."
      >
        <Switch
          id="saml-enforced"
          checked={samlEnforced}
          disabled={
            !isSamlAllowed || !samlEnabled || updateSamlSettingsIsPending
          }
          onCheckedChange={(checked) => {
            if (checked === samlEnforced) return
            if (checked && !canEnableSaml) {
              showDomainError()
              return
            }
            saveSwitch({ saml_enforced: checked })
          }}
        />
      </SettingsRow>
      <div className="flex flex-col gap-2 px-4 py-3">
        <Label htmlFor="saml-metadata-url">IdP metadata URL</Label>
        <AutoSaveInput
          id="saml-metadata-url"
          type="url"
          placeholder="https://provider.example.com/saml/metadata"
          value={samlSettings.saml_idp_metadata_url ?? ""}
          normalize={(value) => value.trim()}
          validate={(value) =>
            value && !urlSchema.safeParse(value).success
              ? "Enter a valid URL."
              : undefined
          }
          aria-describedby={
            metadataUrlFailed ? "saml-metadata-error" : undefined
          }
          aria-invalid={metadataUrlFailed}
          onSave={async (value) => {
            await updateSamlSettings({
              requestBody: { saml_idp_metadata_url: value || null },
            })
          }}
        />
        {metadataUrlFailed && (
          <p id="saml-metadata-error" className="text-xs text-destructive">
            Could not read the saved URL. Enter it again to restore it.
          </p>
        )}
      </div>
      <div className="flex flex-col gap-2 px-4 py-3">
        <div className="flex items-center justify-between">
          <Label htmlFor="saml-acs-url">Service provider ACS URL</Label>
          <TooltipProvider>
            {acsUrl && (
              <CopyButton value={acsUrl} toastMessage="ACS URL copied" />
            )}
          </TooltipProvider>
        </div>
        <Input id="saml-acs-url" value={acsUrl ?? ""} readOnly />
      </div>
    </SettingsCard>
  )
}
