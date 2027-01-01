import type { ReactNode } from "react"
import { DynamicLucideIcon } from "@/components/dynamic-lucide-icon"
import { getIcon } from "@/components/icons"
import { cn } from "@/lib/utils"

const LUCIDE_PREFIX = "lucide:"
const LOGO_PREFIX = "logo:"

/** A parsed custom icon: a lucide icon name or an integration logo key. */
export type CustomIconValue =
  | { kind: "lucide"; name: string }
  | { kind: "logo"; name: string }

/** Parse a stored `lucide:<name>` or `logo:<key>` icon value. */
export function parseCustomIcon(
  icon: string | null | undefined
): CustomIconValue | null {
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
export function formatCustomIcon(value: CustomIconValue): string {
  return `${value.kind === "lucide" ? LUCIDE_PREFIX : LOGO_PREFIX}${value.name}`
}

/** Props for {@link CustomIcon}. */
export interface CustomIconProps {
  /** The stored icon: `lucide:<name>` or `logo:<key>`. */
  icon: string | null | undefined
  /** Hex color of a lucide icon. Logos keep their own colors. */
  iconColor?: string | null
  /** Box size and shape, for example `size-4 rounded-sm`. */
  className?: string
  /** Size of a lucide glyph inside the box. Defaults to filling it. */
  iconClassName?: string
  /** Rendered when there is no custom icon. Defaults to nothing. */
  fallback?: ReactNode
}

/** A user-picked icon: a lucide glyph with an optional color, or a logo. */
export function CustomIcon({
  icon,
  iconColor,
  className,
  iconClassName = "size-full",
  fallback = null,
}: CustomIconProps) {
  const custom = parseCustomIcon(icon)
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
      style={iconColor ? { color: iconColor } : undefined}
    >
      <DynamicLucideIcon name={custom.name} className={iconClassName} />
    </span>
  )
}
