"use client"

import { extensions as defaultExtensions } from "@/extensions"
import type {
  ExtensionBanner,
  FrontendExtensions,
  TriggerDetailExtensionContext,
  TriggerDetailViewExtension,
  TriggerKindExtension,
  TriggerTargetTypeExtension,
  WorkspaceExtensionContext,
  WorkspaceTriggersViewExtension,
} from "@/lib/extensions"

const BUILTIN_TRIGGER_KINDS = new Set([
  "schedule",
  "webhook",
  "case_trigger",
  "object_storage",
  "table",
  "form",
  "all",
])

const BUILTIN_TARGET_TYPES = new Set(["workflow", "agent"])

const BUILTIN_TRIGGER_DETAIL_TABS = new Set([
  "overview",
  "runs",
  "stopped-events",
])

/**
 * Return registered extension trigger kinds, filtering out invalid or
 * colliding identifiers so built-in trigger kinds can never be shadowed.
 */
export function getExtensionTriggerKinds(
  registry: FrontendExtensions = defaultExtensions
): TriggerKindExtension[] {
  const seen = new Set<string>()
  const result: TriggerKindExtension[] = []
  for (const item of registry.triggerKinds ?? []) {
    if (
      !item.kind ||
      BUILTIN_TRIGGER_KINDS.has(item.kind) ||
      seen.has(item.kind)
    ) {
      continue
    }
    seen.add(item.kind)
    result.push(item)
  }
  return result
}

/** Look up a registered extension trigger kind by identifier. */
export function findExtensionTriggerKind(
  kind: string | null | undefined,
  registry: FrontendExtensions = defaultExtensions
): TriggerKindExtension | undefined {
  if (!kind || BUILTIN_TRIGGER_KINDS.has(kind)) {
    return undefined
  }
  return getExtensionTriggerKinds(registry).find((item) => item.kind === kind)
}

/**
 * Return registered extension binding target types, filtering out built-in
 * types (`workflow`, `agent`) and duplicate identifiers.
 */
export function getExtensionTargetTypes(
  registry: FrontendExtensions = defaultExtensions
): TriggerTargetTypeExtension[] {
  const seen = new Set<string>()
  const result: TriggerTargetTypeExtension[] = []
  for (const item of registry.triggerTargetTypes ?? []) {
    if (
      !item.type ||
      BUILTIN_TARGET_TYPES.has(item.type) ||
      seen.has(item.type)
    ) {
      continue
    }
    seen.add(item.type)
    result.push(item)
  }
  return result
}

/** Look up a registered extension binding target type by identifier. */
export function findExtensionTargetType(
  type: string | null | undefined,
  registry: FrontendExtensions = defaultExtensions
): TriggerTargetTypeExtension | undefined {
  if (!type || BUILTIN_TARGET_TYPES.has(type)) {
    return undefined
  }
  return getExtensionTargetTypes(registry).find((item) => item.type === type)
}

/** Return visible extension views registered for the `trigger-detail` slot. */
export function getTriggerDetailViews(
  context: TriggerDetailExtensionContext,
  registry: FrontendExtensions = defaultExtensions
): TriggerDetailViewExtension[] {
  const seen = new Set<string>()
  const result: TriggerDetailViewExtension[] = []
  for (const view of registry.extraViews ?? []) {
    if (
      view.placement !== "trigger-detail" ||
      !view.id ||
      BUILTIN_TRIGGER_DETAIL_TABS.has(view.id) ||
      seen.has(view.id)
    ) {
      continue
    }
    if (view.isVisible && !view.isVisible(context)) {
      continue
    }
    seen.add(view.id)
    result.push(view)
  }
  return result
}

/** Return visible extension views registered for the `workspace-triggers` slot. */
export function getWorkspaceTriggersViews(
  context: WorkspaceExtensionContext,
  registry: FrontendExtensions = defaultExtensions
): WorkspaceTriggersViewExtension[] {
  const seen = new Set<string>()
  const extensionKinds = new Set(
    getExtensionTriggerKinds(registry).map((item) => item.kind)
  )
  const result: WorkspaceTriggersViewExtension[] = []
  for (const view of registry.extraViews ?? []) {
    if (
      view.placement !== "workspace-triggers" ||
      !view.id ||
      BUILTIN_TRIGGER_KINDS.has(view.id) ||
      extensionKinds.has(view.id) ||
      seen.has(view.id)
    ) {
      continue
    }
    if (view.isVisible && !view.isVisible(context)) {
      continue
    }
    seen.add(view.id)
    result.push(view)
  }
  return result
}

/** Props for {@link ExtensionBannersSlot}. */
export type ExtensionBannersSlotProps =
  | {
      placement: "workspace-triggers"
      context: WorkspaceExtensionContext
      registry?: FrontendExtensions
    }
  | {
      placement: "trigger-detail"
      context: TriggerDetailExtensionContext
      registry?: FrontendExtensions
    }

/**
 * Render all visible extension banners for a placement.
 *
 * Returns `null` (rendering no DOM nodes) when no banners are registered or
 * visible for the placement.
 */
export function ExtensionBannersSlot(props: ExtensionBannersSlotProps) {
  const registry = props.registry ?? defaultExtensions
  const banners = registry.banners
  if (!banners || banners.length === 0) {
    return null
  }

  const seen = new Set<string>()
  const rendered: React.ReactNode[] = []
  for (const banner of banners) {
    if (!banner.id || seen.has(banner.id)) {
      continue
    }
    if (
      props.placement === "workspace-triggers" &&
      banner.placement === "workspace-triggers"
    ) {
      if (banner.isVisible && !banner.isVisible(props.context)) {
        continue
      }
      seen.add(banner.id)
      const BannerComponent = banner.Component
      rendered.push(
        <BannerComponent
          key={banner.id}
          workspaceId={props.context.workspaceId}
        />
      )
    } else if (
      props.placement === "trigger-detail" &&
      banner.placement === "trigger-detail"
    ) {
      if (banner.isVisible && !banner.isVisible(props.context)) {
        continue
      }
      seen.add(banner.id)
      const BannerComponent = banner.Component
      rendered.push(
        <BannerComponent
          key={banner.id}
          workspaceId={props.context.workspaceId}
          trigger={props.context.trigger}
        />
      )
    }
  }

  if (rendered.length === 0) {
    return null
  }
  return <>{rendered}</>
}

/** Helper type guard exported for testing banner filtering. */
export function hasExtensionBanners(
  placement: ExtensionBanner["placement"],
  registry: FrontendExtensions = defaultExtensions
): boolean {
  return (registry.banners ?? []).some(
    (banner) => banner.placement === placement
  )
}
