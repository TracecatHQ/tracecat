"use client"

import dynamic from "next/dynamic"
import { useMemo, useState } from "react"
import type { ApiError, ResponseActionRead } from "@/client"
import type { IconPickerProps } from "@/components/form/icon-picker"
import { getIcon, getLogoIconKeys } from "@/components/icons"
import {
  formatResponseActionIcon,
  parseResponseActionIcon,
  ResponseActionIcon,
  type ResponseActionIconValue,
} from "@/components/response-actions/response-action-icon"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogFooter,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Separator } from "@/components/ui/separator"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { toast } from "@/components/ui/use-toast"
import { useResponseActionMutations } from "@/hooks/use-response-actions"
import { cn, undoSlugify } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const IconPicker = dynamic<IconPickerProps>(
  () => import("@/components/form/icon-picker").then((mod) => mod.IconPicker),
  { ssr: false }
)

const HEX_COLOR_PATTERN = /^#[0-9a-fA-F]{6}$/

type IconTab = "lucide" | "logo"

/** Add the leading `#` a pasted hex color may lack. */
function normalizeHexColor(value: string): string {
  const trimmed = value.trim()
  if (trimmed === "" || trimmed.startsWith("#")) {
    return trimmed
  }
  return `#${trimmed}`
}

function logoLabel(key: string): string {
  return undoSlugify(key.slice("tools.".length))
}

/** Props for {@link ResponseActionIconDialog}. */
export interface ResponseActionIconDialogProps {
  /** The workflow response action whose icon is edited. */
  responseAction: ResponseActionRead
  onClose: () => void
}

/** Pick a workflow response action's icon: a lucide icon with a color, or a logo. */
export function ResponseActionIconDialog({
  responseAction,
  onClose,
}: ResponseActionIconDialogProps) {
  const workspaceId = useWorkspaceId()
  const { updateResponseActionIcon } = useResponseActionMutations(workspaceId)
  const [icon, setIcon] = useState<ResponseActionIconValue | null>(() =>
    parseResponseActionIcon(responseAction.icon)
  )
  const [tab, setTab] = useState<IconTab>(icon?.kind ?? "lucide")
  const [color, setColor] = useState(responseAction.icon_color ?? "")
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

  const normalizedColor = normalizeHexColor(color)
  const colorInvalid =
    normalizedColor !== "" && !HEX_COLOR_PATTERN.test(normalizedColor)
  const savedColor =
    icon?.kind === "lucide" && normalizedColor !== "" ? normalizedColor : null

  function handleSave() {
    updateResponseActionIcon.mutate(
      {
        responseActionId: responseAction.id,
        icon: icon ? formatResponseActionIcon(icon) : null,
        iconColor: savedColor,
      },
      {
        onSuccess: () => {
          toast({ title: "Icon saved", description: responseAction.title })
          onClose()
        },
        onError: (error: ApiError) => {
          toast({
            title: "Failed to save icon",
            description: error.message,
            variant: "destructive",
          })
        },
      }
    )
  }

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <DialogContent size="md" title={`Edit icon of ${responseAction.title}`}>
        <DialogBody>
          <div className="space-y-4">
            <div className="flex items-center gap-3 pr-8">
              <span className="flex size-9 shrink-0 items-center justify-center rounded border">
                <ResponseActionIcon
                  responseAction={{
                    kind: "workflow",
                    icon: icon ? formatResponseActionIcon(icon) : null,
                    icon_color: colorInvalid ? null : savedColor,
                  }}
                  className="size-5"
                />
              </span>
              <div className="flex min-w-0 flex-1 flex-col">
                <span className="truncate text-xs font-medium">
                  {responseAction.title}
                </span>
                <span className="text-[11px] text-muted-foreground">
                  {icon ? "Custom icon" : "No icon"}
                </span>
              </div>
              <Button
                size="sm"
                variant="outline"
                disabled={!icon}
                onClick={() => setIcon(null)}
              >
                Remove icon
              </Button>
            </div>
            <Tabs
              value={tab}
              onValueChange={(value) => setTab(value as IconTab)}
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
                        setIcon(name ? { kind: "lucide", name } : null)
                      }
                    />
                  </div>
                  <div className="flex flex-1 flex-col gap-1.5">
                    <Label
                      htmlFor="response-action-icon-color"
                      className="text-xs"
                    >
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
                        id="response-action-icon-color"
                        value={color}
                        onChange={(event) => setColor(event.target.value)}
                        placeholder="#ef4444"
                        maxLength={7}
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
                    Leave the color empty to use the default text color.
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
                      const selected =
                        icon?.kind === "logo" && icon.name === key
                      return (
                        <button
                          key={key}
                          type="button"
                          title={logoLabel(key)}
                          aria-label={logoLabel(key)}
                          aria-pressed={selected}
                          onClick={() => setIcon({ kind: "logo", name: key })}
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
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            disabled={
              updateResponseActionIcon.isPending ||
              (icon?.kind === "lucide" && colorInvalid)
            }
            onClick={handleSave}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
