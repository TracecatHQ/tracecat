import {
  CircleCheckIcon,
  type LucideIcon,
  RepeatIcon,
  ShieldAlertIcon,
  TriangleAlertIcon,
} from "lucide-react"
import type {
  KnowledgeEntryRead,
  KnowledgeKind,
  KnowledgeSignal,
} from "@/client"
import { CustomIcon } from "@/components/custom-icon"
import { cn } from "@/lib/utils"

const DEFAULT_ICONS: Record<
  KnowledgeKind,
  Record<KnowledgeSignal, LucideIcon>
> = {
  fact: { expected: CircleCheckIcon, concerning: TriangleAlertIcon },
  pattern: { expected: RepeatIcon, concerning: ShieldAlertIcon },
}

/** Props for {@link KnowledgeEntryIcon}. */
export interface KnowledgeEntryIconProps {
  entry: Pick<KnowledgeEntryRead, "kind" | "signal" | "icon" | "icon_color">
  className?: string
}

/** An entry's own icon, or the default for its kind and signal. */
export function KnowledgeEntryIcon({
  entry,
  className,
}: KnowledgeEntryIconProps) {
  const DefaultIcon = DEFAULT_ICONS[entry.kind][entry.signal]
  const boxClassName = cn("size-6 rounded border", className)
  return (
    <CustomIcon
      icon={entry.icon}
      iconColor={entry.icon_color}
      className={boxClassName}
      iconClassName="size-3.5"
      fallback={
        <span
          className={cn(
            "inline-flex shrink-0 items-center justify-center text-muted-foreground",
            boxClassName
          )}
        >
          <DefaultIcon aria-hidden className="size-3.5" />
        </span>
      }
    />
  )
}
