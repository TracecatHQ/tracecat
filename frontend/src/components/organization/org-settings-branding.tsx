"use client"

import { ImageIcon } from "lucide-react"
import { type ChangeEvent, useEffect, useId, useRef } from "react"
import type { BrandingSettingsUpdate } from "@/client"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { toast } from "@/components/ui/use-toast"
import { useOrgBrandingSettings } from "@/hooks/use-branding"
import {
  DEFAULT_PRIMARY_COLOR,
  foregroundHslTriplet,
  HEX_COLOR_PATTERN,
} from "@/lib/branding"
import { cn } from "@/lib/utils"

const LOGO_MAX_BYTES = 256 * 1024
const LOGO_TYPES = ["image/png", "image/jpeg", "image/webp", "image/svg+xml"]

function ColorField({
  value,
  label,
  description,
  disabled,
  onSave,
}: {
  value: string | null | undefined
  label: string
  description: string
  disabled: boolean
  onSave: (value: string | null) => Promise<void>
}) {
  const id = useId()
  const pickerRef = useRef<HTMLInputElement>(null)
  const savedColor = value || DEFAULT_PRIMARY_COLOR

  useEffect(() => {
    const picker = pickerRef.current
    if (!picker) return

    async function saveColor(event: Event) {
      const control = event.currentTarget
      if (
        !(control instanceof HTMLInputElement) ||
        control.value === savedColor.toLowerCase()
      )
        return
      try {
        await onSave(control.value)
      } catch {
        control.value = savedColor
      }
    }

    picker.addEventListener("change", saveColor)
    return () => picker.removeEventListener("change", saveColor)
  }, [onSave, savedColor])

  return (
    <SettingsRow
      label={<Label htmlFor={id}>{label}</Label>}
      description={description}
    >
      <div className="flex items-start gap-2">
        <input
          key={savedColor}
          ref={pickerRef}
          type="color"
          aria-label={`Pick a color for ${label.toLowerCase()}`}
          defaultValue={savedColor}
          disabled={disabled}
          className="size-9 cursor-pointer rounded-md border border-input bg-transparent p-1 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring disabled:cursor-not-allowed"
        />
        <div className="w-24">
          <AutoSaveInput
            id={id}
            value={value ?? ""}
            normalize={(raw) => {
              const hex = raw.trim().replace(/^#/, "").toLowerCase()
              return hex ? `#${hex}` : ""
            }}
            validate={(hex) =>
              hex && !HEX_COLOR_PATTERN.test(hex)
                ? "Enter six hex digits."
                : undefined
            }
            placeholder={DEFAULT_PRIMARY_COLOR}
            autoComplete="off"
            spellCheck={false}
            className="font-mono"
            onSave={async (hex) => onSave(hex || null)}
          />
        </div>
      </div>
    </SettingsRow>
  )
}

function BrandingPreview({
  mode,
  color,
  logo,
}: {
  mode: "light" | "dark"
  color: string
  logo: string | null
}) {
  const foreground = `hsl(${foregroundHslTriplet(color)})`
  return (
    <div
      className={cn(
        "flex flex-1 flex-col gap-4 rounded-lg border p-4",
        mode === "dark"
          ? "border-zinc-800 bg-zinc-950 text-zinc-100"
          : "border-zinc-200 bg-white text-zinc-900"
      )}
    >
      <div className="flex items-center justify-between text-xs">
        <span className="font-medium capitalize">{mode}</span>
        <span className="font-mono opacity-60">{color}</span>
      </div>
      <div className="flex items-center gap-3">
        {logo ? (
          <img
            src={logo}
            alt=""
            className="h-8 w-auto max-w-24 object-contain"
          />
        ) : (
          <p className="text-sm font-semibold">Tracecat</p>
        )}
      </div>
      <div className="flex items-center gap-3">
        <span
          className="rounded-md px-3 py-1.5 text-xs font-medium"
          style={{ backgroundColor: color, color: foreground }}
        >
          Button
        </span>
        <span className="text-xs underline" style={{ color }}>
          Link
        </span>
        <span
          className="ml-auto size-4 rounded-full border-4"
          style={{ borderColor: color }}
          aria-hidden
        />
      </div>
    </div>
  )
}

/** Organization branding settings: logo, primary colors, and terms notice. */
export function OrgSettingsBrandingForm() {
  const {
    brandingSettings,
    brandingSettingsIsLoading,
    brandingSettingsError,
    updateBrandingSettings,
    updateBrandingSettingsIsPending,
  } = useOrgBrandingSettings()
  const fileInputRef = useRef<HTMLInputElement>(null)

  async function save(update: BrandingSettingsUpdate) {
    try {
      await updateBrandingSettings(update)
    } catch (error) {
      toast({ title: "Could not update branding", variant: "destructive" })
      throw error
    }
  }

  function handleLogoChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0]
    event.currentTarget.value = ""
    if (!file) return
    if (!LOGO_TYPES.includes(file.type)) {
      toast({
        title: "Unsupported file",
        description: "Upload a PNG, JPEG, WebP, or SVG image.",
        variant: "destructive",
      })
      return
    }
    if (file.size > LOGO_MAX_BYTES) {
      toast({
        title: "Logo too large",
        description: "Logos must be 256 KB or smaller.",
        variant: "destructive",
      })
      return
    }
    const reader = new FileReader()
    reader.onload = () => {
      if (typeof reader.result === "string") {
        void save({ branding_logo: reader.result }).catch(() => undefined)
      }
    }
    reader.onerror = () =>
      toast({ title: "Could not read the logo", variant: "destructive" })
    reader.readAsDataURL(file)
  }

  if (brandingSettingsIsLoading) {
    return <CenteredSpinner />
  }
  if (brandingSettingsError || !brandingSettings) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Could not load branding settings.
      </p>
    )
  }

  const logo = brandingSettings.branding_logo ?? null
  const lightColor = brandingSettings.branding_primary_color_light
  const darkColor = brandingSettings.branding_primary_color_dark
  const terms = brandingSettings.branding_terms_enabled ?? true
  const pending = updateBrandingSettingsIsPending

  return (
    <>
      <SettingsSection title="Logo">
        <SettingsCard>
          <SettingsRow
            label={
              <div className="flex items-center gap-3">
                {logo ? (
                  <img
                    src={logo}
                    alt="Organization logo"
                    className="size-9 object-contain"
                  />
                ) : (
                  <ImageIcon
                    aria-hidden
                    className="size-4 text-muted-foreground"
                  />
                )}
                <span>Organization logo</span>
              </div>
            }
            description="PNG, JPEG, WebP or SVG, up to 256 KB."
          >
            <div className="flex items-center gap-2">
              {logo && (
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={pending}
                  onClick={() =>
                    void save({ branding_logo: null }).catch(() => undefined)
                  }
                >
                  Remove
                </Button>
              )}
              <Button
                variant="outline"
                size="sm"
                disabled={pending}
                onClick={() => fileInputRef.current?.click()}
              >
                Upload logo
              </Button>
              <input
                ref={fileInputRef}
                type="file"
                accept={LOGO_TYPES.join(",")}
                className="hidden"
                onChange={handleLogoChange}
              />
            </div>
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>

      <SettingsSection title="Primary color">
        <SettingsCard>
          <ColorField
            value={lightColor}
            label="Light mode"
            description="Buttons, links and focus rings in light mode."
            disabled={pending}
            onSave={(color) => save({ branding_primary_color_light: color })}
          />
          <ColorField
            value={darkColor}
            label="Dark mode"
            description="Buttons, links and focus rings in dark mode."
            disabled={pending}
            onSave={(color) => save({ branding_primary_color_dark: color })}
          />
        </SettingsCard>
        <div className="flex flex-col gap-3 sm:flex-row">
          <BrandingPreview
            mode="light"
            color={lightColor || DEFAULT_PRIMARY_COLOR}
            logo={logo}
          />
          <BrandingPreview
            mode="dark"
            color={darkColor || DEFAULT_PRIMARY_COLOR}
            logo={logo}
          />
        </div>
      </SettingsSection>

      <SettingsSection title="Sign-in page">
        <SettingsCard>
          <SettingsRow
            label={
              <Label htmlFor="branding-terms">Show terms and privacy</Label>
            }
            description="Show the terms and privacy notice on sign-in and sign-up."
          >
            <Switch
              id="branding-terms"
              checked={terms}
              disabled={pending}
              onCheckedChange={(checked) => {
                if (checked !== terms) {
                  void save({ branding_terms_enabled: checked }).catch(
                    () => undefined
                  )
                }
              }}
            />
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>
    </>
  )
}
