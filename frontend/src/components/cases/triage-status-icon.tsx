import {
  CircleAlertIcon,
  CircleCheckIcon,
  CircleDashedIcon,
  type LucideIcon,
} from "lucide-react"
import type { CaseVerdict, TriageStatus } from "@/client"
import {
  getCategoryTextClass,
  SEVERITIES,
  STATUSES,
  VERDICTS,
} from "@/components/cases/case-categories"
import { Spinner } from "@/components/ui/spinner"
import { cn } from "@/lib/utils"

const STATUS_ICONS: Record<Exclude<TriageStatus, "running">, LucideIcon> = {
  pending: CircleDashedIcon,
  completed: CircleCheckIcon,
  failed: CircleAlertIcon,
}

const STATUS_ICON_CLASS: Record<Exclude<TriageStatus, "running">, string> = {
  pending: "text-muted-foreground",
  completed: getCategoryTextClass(STATUSES.resolved.color),
  failed: getCategoryTextClass(SEVERITIES.high.color),
}

const MALICIOUS = getCategoryTextClass(SEVERITIES.high.color)
const BENIGN = getCategoryTextClass(STATUSES.resolved.color)

/** Icon colour per verdict in triage views; the label next to it stays neutral. */
const VERDICT_ICON_CLASS: Record<CaseVerdict, string> = {
  true_positive: MALICIOUS,
  suspicious: getCategoryTextClass(SEVERITIES.low.color),
  benign: BENIGN,
  false_positive: BENIGN,
  unknown: "text-muted-foreground",
  disregard: "text-muted-foreground",
  test: "text-muted-foreground",
}

/**
 * The icon for a triage run status. Colour sits on the icon only, so the text
 * beside it stays neutral.
 */
export function TriageStatusIcon({
  status,
  className,
  label,
}: {
  status: TriageStatus
  className?: string
  /** Names the status for assistive tech when no text beside the icon does. */
  label?: string
}) {
  if (status === "running") {
    return (
      <Spinner
        className={cn("size-3.5 shrink-0", className)}
        role="presentation"
        aria-hidden
      />
    )
  }
  const Icon = STATUS_ICONS[status]
  return (
    <Icon
      aria-hidden={label ? undefined : true}
      aria-label={label}
      className={cn("size-3.5 shrink-0", STATUS_ICON_CLASS[status], className)}
    />
  )
}

/** The coloured icon for a verdict in triage views, or a dashed circle when there is none. */
export function TriageVerdictIcon({
  verdict,
  className,
}: {
  verdict: CaseVerdict | null | undefined
  className?: string
}) {
  const Icon = verdict ? VERDICTS[verdict].icon : CircleDashedIcon
  return (
    <Icon
      aria-hidden
      className={cn(
        "size-3.5 shrink-0",
        verdict ? VERDICT_ICON_CLASS[verdict] : "text-muted-foreground",
        className
      )}
    />
  )
}
