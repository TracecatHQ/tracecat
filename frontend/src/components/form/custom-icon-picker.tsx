"use client"

import dynamic from "next/dynamic"
import { useId, useMemo, useState } from "react"
import {
  type CustomIconValue,
  formatCustomIcon,
  parseCustomIcon,
} from "@/components/custom-icon"
import type { IconPickerProps } from "@/components/form/icon-picker"
import { getIcon, getLogoIconKeys } from "@/components/icons"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Separator } from "@/components/ui/separator"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { cn, undoSlugify } from "@/lib/utils"

const IconPicker = dynamic<IconPickerProps>(
  () => import("@/components/form/icon-picker").then((mod) => mod.IconPicker),
  { ssr: false }
)

const HEX_COLOR_PATTERN = /^#[0-9a-fA-F]{6}$/

/** An icon being edited. The color is kept as typed, valid or not. */
export interface CustomIconDraft {
  icon: CustomIconValue | null
  color: string
}

/** Start editing a stored icon and color. */
export function customIconDraft(
  icon: string | null | undefined,
  iconColor: string | null | undefined
): CustomIconDraft {
  return { icon: parseCustomIcon(icon), color: iconColor ?? "" }
}

/** Add the leading `#` a pasted hex color may lack. */
function normalizeHexColor(value: string): string {
  const trimmed = value.trim()
  if (trimmed === "" || trimmed.startsWith("#")) {
    return trimmed
  }
  return `#${trimmed}`
}

function isColorInvalid(color: string): boolean {
  return color !== "" && !HEX_COLOR_PATTERN.test(color)
}

/** What a {@link CustomIconDraft} saves as. */
export interface ResolvedCustomIcon {
  icon: string | null
  /** Set for a lucide icon with a valid color only. */
  iconColor: string | null
  /** The draft has a color that cannot be saved. */
  invalid: boolean
}

/** Turn a draft into the values the API stores; only lucide icons keep a color. */
export function resolveCustomIconDraft({
  icon,
  color,
}: CustomIconDraft): ResolvedCustomIcon {
  const normalizedColor = normalizeHexColor(color)
  const usesColor = icon?.kind === "lucide" && normalizedColor !== ""
  const invalid = usesColor && isColorInvalid(normalizedColor)
  return {
    icon: icon ? formatCustomIcon(icon) : null,
    iconColor: usesColor && !invalid ? normalizedColor : null,
    invalid,
  }
}

function logoLabel(key: string): string {
  return undoSlugify(key.slice("tools.".length))
}

/** Props for {@link CustomIconPicker}. */
export interface CustomIconPickerProps {
  draft: CustomIconDraft
  onDraftChange: (draft: CustomIconDraft) => void
}

/** Pick a custom icon: a lucide icon with an optional color, or a logo. */
export function CustomIconPicker({
  draft,
  onDraftChange,
}: CustomIconPickerProps) {
  const { icon } = draft
  const colorId = useId()
  const [tab, setTab] = useState<CustomIconValue["kind"]>(
    icon?.kind ?? "lucide"
  )
  const [logoSearch, setLogoSearch] = useState("")

  const logoKeys = useMemo(() => getLogoIconKeys(), [])
  const visibleLogoKeys = useMemo(() => {
    const term = logoSearch.trim().toLowerCase()
    if (!term) {
      return logoKeys
    }
    return logoKeys.filter(
      (key) => key.includes(term) || logoLabel(key).toLowerCase().includes(term)
    )
  }, [logoKeys, logoSearch])

  const normalizedColor = normalizeHexColor(draft.color)
  const colorInvalid = isColorInvalid(normalizedColor)

  function selectIcon(next: CustomIconValue | null) {
    onDraftChange({ ...draft, icon: next })
  }

  return (
    <Tabs
      value={tab}
      onValueChange={(value) => setTab(value === "logo" ? "logo" : "lucide")}
    >
      <TabsList className="h-9 w-full justify-start rounded-none bg-transparent p-0">
        <TabsTrigger
          value="lucide"
          className="h-full rounded-none px-4 text-xs data-[state=active]:bg-transparent data-[state=active]:shadow-none"
        >
          Icons
        </TabsTrigger>
        <TabsTrigger
          value="logo"
          className="h-full rounded-none px-4 text-xs data-[state=active]:bg-transparent data-[state=active]:shadow-none"
        >
          Logos
        </TabsTrigger>
      </TabsList>
      <Separator className="mb-3" />
      <TabsContent value="lucide" className="mt-0">
        <div className="flex items-end gap-3">
          <div className="flex flex-col gap-1.5">
            <Label className="text-xs">Icon</Label>
            <IconPicker
              value={icon?.kind === "lucide" ? icon.name : ""}
              onValueChange={(name) =>
                selectIcon(name ? { kind: "lucide", name } : null)
              }
            />
          </div>
          <div className="flex flex-1 flex-col gap-1.5">
            <Label htmlFor={colorId} className="text-xs">
              Color
            </Label>
            <div className="flex items-center gap-2">
              <span
                aria-hidden
                className="size-9 shrink-0 rounded-md border"
                style={{
                  backgroundColor: colorInvalid
                    ? undefined
                    : normalizedColor || undefined,
                }}
              />
              <Input
                id={colorId}
                value={draft.color}
                onChange={(event) =>
                  onDraftChange({ ...draft, color: event.target.value })
                }
                placeholder="#ef4444"
                maxLength={7}
                disabled={icon?.kind !== "lucide"}
                aria-invalid={colorInvalid}
                className="h-9 font-mono text-xs"
              />
            </div>
          </div>
        </div>
        {colorInvalid ? (
          <p className="mt-2 text-xs text-destructive">
            Enter a 6-digit hex color such as #ef4444.
          </p>
        ) : (
          <p className="mt-2 text-xs text-muted-foreground">
            {icon?.kind === "lucide"
              ? "Leave the color empty to use the default text color."
              : "Pick an icon to give it a color."}
          </p>
        )}
      </TabsContent>
      <TabsContent value="logo" className="mt-0 space-y-2">
        <Input
          value={logoSearch}
          onChange={(event) => setLogoSearch(event.target.value)}
          placeholder="Search logos..."
          aria-label="Search logos"
          className="h-8 text-xs"
        />
        {visibleLogoKeys.length === 0 ? (
          <p className="py-6 text-center text-xs text-muted-foreground">
            No logos found
          </p>
        ) : (
          <div className="grid grid-cols-10 gap-1">
            {visibleLogoKeys.map((key) => {
              const selected = icon?.kind === "logo" && icon.name === key
              return (
                <button
                  key={key}
                  type="button"
                  title={logoLabel(key)}
                  aria-label={logoLabel(key)}
                  aria-pressed={selected}
                  onClick={() => selectIcon({ kind: "logo", name: key })}
                  className={cn(
                    "flex size-9 items-center justify-center rounded-md border border-transparent transition-colors hover:bg-accent",
                    selected && "border-primary bg-accent"
                  )}
                >
                  {getIcon(key, {
                    className: "size-5 rounded-sm p-px",
                    inline: true,
                  })}
                </button>
              )
            })}
          </div>
        )}
      </TabsContent>
    </Tabs>
  )
}
