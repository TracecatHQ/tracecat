import type { CaseTypeRef } from "@/client"
import { DynamicLucideIcon } from "@/components/dynamic-lucide-icon"
import { caseTypeIconName } from "@/lib/case-type-yaml"
import { cn } from "@/lib/utils"

/** Ref the API reports for a case with no case type. */
export const DEFAULT_CASE_TYPE_REF = "default"

/** The fields {@link CaseTypeBadge} and {@link CaseTypeIcon} read. */
export type CaseTypeBadgeSource = Pick<
  CaseTypeRef,
  "name" | "icon" | "icon_color"
>

/** The custom icon of a case type in its color. Renders nothing without one. */
export function CaseTypeIcon({
  caseType,
  className,
}: {
  caseType: Pick<CaseTypeBadgeSource, "icon" | "icon_color">
  className?: string
}) {
  const iconName = caseTypeIconName(caseType.icon)
  if (!iconName) {
    return null
  }
  return (
    <DynamicLucideIcon
      name={iconName}
      aria-hidden
      className={cn("size-3.5 flex-none", className)}
      style={caseType.icon_color ? { color: caseType.icon_color } : undefined}
    />
  )
}

/** Outlined badge with a case type's optional icon and its name. */
export function CaseTypeBadge({
  caseType,
  className,
}: {
  caseType: CaseTypeBadgeSource
  className?: string
}) {
  return (
    <span
      title={caseType.name}
      className={cn(
        "inline-flex h-6 min-w-0 max-w-[16rem] items-center gap-1.5 rounded-md border px-2 text-xs font-medium",
        className
      )}
    >
      <CaseTypeIcon caseType={caseType} />
      <span className="truncate">{caseType.name}</span>
    </span>
  )
}
