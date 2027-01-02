import {
  CircleCheckIcon,
  type LucideIcon,
  TriangleAlertIcon,
} from "lucide-react"
import type { KnowledgeSignal } from "@/client"
import {
  getCategoryTextClass,
  SEVERITIES,
  STATUSES,
} from "@/components/cases/case-categories"
import { KNOWLEDGE_SIGNAL_LABELS } from "@/lib/knowledge"
import { cn } from "@/lib/utils"

/** The icon for how a match should be read, and its colour. */
export const KNOWLEDGE_SIGNAL_ICONS: Record<
  KnowledgeSignal,
  { icon: LucideIcon; iconClassName: string }
> = {
  expected: {
    icon: CircleCheckIcon,
    iconClassName: getCategoryTextClass(STATUSES.resolved.color),
  },
  concerning: {
    icon: TriangleAlertIcon,
    iconClassName: getCategoryTextClass(SEVERITIES.medium.color),
  },
}

/** A signal's coloured icon and its name. */
export function KnowledgeSignalLabel({ signal }: { signal: KnowledgeSignal }) {
  const { icon: Icon, iconClassName } = KNOWLEDGE_SIGNAL_ICONS[signal]
  return (
    <span className="flex items-center gap-1.5">
      <Icon aria-hidden className={cn("size-3.5 shrink-0", iconClassName)} />
      {KNOWLEDGE_SIGNAL_LABELS[signal]}
    </span>
  )
}
