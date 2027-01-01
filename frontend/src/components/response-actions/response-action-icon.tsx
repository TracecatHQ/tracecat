import { MousePointerClickIcon } from "lucide-react"
import type { ReactNode } from "react"
import type { ResponseActionRead } from "@/client"
import { CustomIcon } from "@/components/custom-icon"
import { getIcon } from "@/components/icons"
import { cn } from "@/lib/utils"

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
  return (
    <CustomIcon
      icon={responseAction.icon}
      iconColor={responseAction.icon_color}
      className={className}
      iconClassName={iconClassName}
      fallback={fallback}
    />
  )
}
