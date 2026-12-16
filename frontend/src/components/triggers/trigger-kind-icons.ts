import {
  CalendarClockIcon,
  DatabaseIcon,
  type LucideIcon,
  SquarePlay,
  Table2Icon,
  WebhookIcon,
  ZapIcon,
} from "lucide-react"
import type { TriggerKind } from "@/client"
import { findExtensionTriggerKind } from "@/components/extensions/extension-slots"

/** Icon for each trigger kind; shared by the Triggers tab and the Sessions list. */
export const TRIGGER_KIND_ICONS: Record<TriggerKind, LucideIcon> = {
  schedule: CalendarClockIcon,
  webhook: WebhookIcon,
  case_trigger: SquarePlay,
  object_storage: DatabaseIcon,
  table: Table2Icon,
}

/**
 * Icon for a trigger kind, falling back to registered UI extensions and then
 * `ZapIcon` when the kind is absent (such as for a deleted trigger) or unknown
 * to this build.
 */
export function getTriggerKindIcon(
  kind: TriggerKind | string | null | undefined
): LucideIcon {
  if (kind && Object.prototype.hasOwnProperty.call(TRIGGER_KIND_ICONS, kind)) {
    return TRIGGER_KIND_ICONS[kind as TriggerKind]
  }
  const extensionKind = findExtensionTriggerKind(kind)
  if (extensionKind) {
    return extensionKind.icon
  }
  return ZapIcon
}

/**
 * Link target for a trigger origin ("Started by" labels and session source
 * badges), or null when the kind has no trigger detail route.
 */
export function getTriggerOriginHref(
  workspaceId: string,
  triggerId: string,
  kind: TriggerKind | string | null | undefined
): string | null {
  if (!kind) {
    return null
  }
  if (Object.prototype.hasOwnProperty.call(TRIGGER_KIND_ICONS, kind)) {
    return `/workspaces/${workspaceId}/triggers/${triggerId}`
  }
  return (
    findExtensionTriggerKind(kind)?.getOriginHref?.(workspaceId, triggerId) ??
    null
  )
}
