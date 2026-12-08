import { MousePointerClickIcon } from "lucide-react"
import type { ReactNode } from "react"
import type { ResponseActionRead } from "@/client"
import { DynamicLucideIcon } from "@/components/dynamic-lucide-icon"
import { getIcon } from "@/components/icons"
import { cn } from "@/lib/utils"

const LUCIDE_PREFIX = "lucide:"
const LOGO_PREFIX = "logo:"

/** A parsed custom icon: a lucide icon name or an integration logo key. */
export type ResponseActionIconValue =
  | { kind: "lucide"; name: string }
  | { kind: "logo"; name: string }

/** Parse a stored `lucide:<name>` or `logo:<key>` icon value. */
export function parseResponseActionIcon(
  icon: string | null | undefined
): ResponseActionIconValue | null {
  if (!icon) {
    return null
  }
  if (icon.startsWith(LUCIDE_PREFIX)) {
    return { kind: "lucide", name: icon.slice(LUCIDE_PREFIX.length) }
  }
  if (icon.startsWith(LOGO_PREFIX)) {
    return { kind: "logo", name: icon.slice(LOGO_PREFIX.length) }
  }
  return null
}

/** Serialize a custom icon for the API. */
export function formatResponseActionIcon(
  value: ResponseActionIconValue
): string {
  return `${value.kind === "lucide" ? LUCIDE_PREFIX : LOGO_PREFIX}${value.name}`
}

/** The fields {@link ResponseActionIcon} reads from a response action. */
export type ResponseActionIconSource = Pick<
  ResponseActionRead,
  "kind" | "action_name" | "icon" | "icon_color"
>

/** Props for {@link ResponseActionIcon}. */
export interface ResponseActionIconProps {
  responseAction: ResponseActionIconSource
  /** Box size and shape, for example `size-4 rounded-sm`. */
  className?: string
  /** Size of a lucide glyph inside the box. Defaults to filling it. */
  iconClassName?: string
  /** Rendered for a workflow without a custom icon. Defaults to nothing. */
  fallback?: ReactNode
}

/**
 * The icon of a response action: the registry icon of an action, the agent
 * icon of an agent, or the custom icon of a workflow. A workflow without a
 * custom icon renders `fallback`.
 */
export function ResponseActionIcon({
  responseAction,
  className,
  iconClassName = "size-full",
  fallback = null,
}: ResponseActionIconProps) {
  if (responseAction.kind === "action") {
    return getIcon(responseAction.action_name ?? "", {
      className: cn("shrink-0", className),
      inline: true,
    })
  }
  if (responseAction.kind === "agent") {
    return (
      <span
        className={cn(
          "inline-flex shrink-0 items-center justify-center text-muted-foreground",
          className
        )}
      >
        <MousePointerClickIcon className={iconClassName} />
      </span>
    )
  }
  const custom = parseResponseActionIcon(responseAction.icon)
  if (!custom) {
    return <>{fallback}</>
  }
  if (custom.kind === "logo") {
    return getIcon(custom.name, {
      className: cn("shrink-0", className),
      inline: true,
    })
  }
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center justify-center text-muted-foreground",
        className
      )}
      style={
        responseAction.icon_color
          ? { color: responseAction.icon_color }
          : undefined
      }
    >
      <DynamicLucideIcon name={custom.name} className={iconClassName} />
    </span>
  )
}
