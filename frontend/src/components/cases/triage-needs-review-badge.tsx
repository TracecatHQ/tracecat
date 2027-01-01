import { EyeIcon } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { cn } from "@/lib/utils"

/**
 * Marks a triage result an analyst must review. Show it only when the API's
 * stored `needs_review` is true: the settings may have changed since the run.
 */
export function TriageNeedsReviewBadge({ className }: { className?: string }) {
  return (
    <Badge
      variant="outline"
      title="Triage did not settle this case on its own, so an analyst must review it"
      className={cn(
        "shrink-0 gap-1 whitespace-nowrap border-amber-500/50 px-1.5 py-0 text-[11px] font-medium leading-[18px] text-amber-700 dark:text-amber-400",
        className
      )}
    >
      <EyeIcon aria-hidden className="size-3" />
      Needs review
    </Badge>
  )
}
