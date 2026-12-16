/**
 * Build-time extension points for the UI.
 *
 * `src/extensions/index.ts` exports the {@link FrontendExtensions} a build
 * uses. Tracecat's is empty. A build that extends the UI replaces the
 * `src/extensions/` directory before `next build`, and every slot it leaves
 * out keeps Tracecat's behavior.
 */
import type { UIMessage } from "ai"
import type { LucideIcon } from "lucide-react"
import type { ComponentType, ReactNode } from "react"
import type {
  AgentControlReceipt,
  AgentPendingMessageRead,
  AgentSessionCapabilities,
  TriggerBindingRead,
  TriggerRead,
} from "@/client"
import type { EntitlementKey } from "@/hooks/use-entitlements"

/** A withdraw of pending messages; `id` is reused when retrying. */
export type WithdrawPendingRequest = {
  id: string
  /** Message IDs to withdraw; omit to withdraw every pending message. */
  targetIds?: string[]
}

/** The chat a composer belongs to. */
export interface RunningComposerContext {
  /** Undefined until the chat exists. */
  chatId?: string
  workspaceId: string
  /** What the chat's backend supports. */
  capabilities: AgentSessionCapabilities
  /** Whether a turn is running. */
  running: boolean
  /** The live transcript, including the data parts the stream sent. */
  messages: UIMessage[]
  /**
   * The user's messages the model has not read yet, in send order. Empty
   * unless `capabilities.listing_pending`, a turn is running and the viewer
   * can write to the chat.
   */
  pending: AgentPendingMessageRead[]
  /** Refetch `pending`, e.g. after a steer was accepted. */
  refreshPending: () => Promise<void>
  /**
   * Withdraw pending messages the model has not read; requires
   * `capabilities.withdrawing`. The receipt lists the withdrawn IDs in send
   * order and those already read (`too_late`). Rejects with the API error;
   * after an unknown outcome (503), retry with the same `id`.
   */
  withdraw: (request: WithdrawPendingRequest) => Promise<AgentControlReceipt>
  /** Put text back at the start of the composer, ahead of any draft. */
  restoreInput: (text: string) => void
}

/** Takes over the composer while a turn runs. */
export interface RunningComposer {
  /** Shown in the composer while a turn runs. */
  placeholder: string
  /** Send the composer's text. Resolves false to keep it in the composer. */
  submit: (text: string) => Promise<boolean>
  /** Rendered above the composer, whether or not a turn runs. */
  panel?: ReactNode
  /** Called when Escape is pressed in the composer while a turn runs. */
  onEscape?: () => void
}

/** Workspace-scoped context passed to workspace-level extension slots. */
export interface WorkspaceExtensionContext {
  workspaceId: string
}

/** Trigger-scoped context passed to trigger-detail extension slots. */
export interface TriggerDetailExtensionContext {
  workspaceId: string
  trigger: TriggerRead
}

/** Props passed to an extension trigger kind's creation form. */
export interface TriggerKindExtensionFormProps {
  workspaceId: string
  /** The create dialog's submit button points at a `<form>` with this ID. */
  formId: string
  /** Lock or unlock dialog controls while the extension submits. */
  onPendingChange: (pending: boolean) => void
  /**
   * Notify the dialog that creation finished. Pass a destination path to
   * navigate after closing, or omit to close in place.
   */
  onCreated: (redirectHref?: string) => void
}

/** Props passed to an extension trigger kind's settings view. */
export interface TriggerKindExtensionDetailsProps {
  workspaceId: string
  trigger: TriggerRead
}

/** An additional trigger kind contributed by a UI extension build. */
export interface TriggerKindExtension {
  /** Unique kind identifier (must not collide with built-in trigger kinds). */
  kind: string
  /** Sentence-case display label, e.g. "Stream buffer". */
  label: string
  /** One-line description for the create-trigger kind picker. */
  description: string
  /** Icon used in lists, tabs, pickers, and detail views. */
  icon: LucideIcon
  /** Optional plan entitlement required to create this kind. */
  entitlement?: EntitlementKey | null
  /** Hide from the create picker while unentitled instead of showing locked. */
  hiddenWhenLocked?: boolean
  /** Optional extra scopes beyond `trigger:create`, `trigger:update`, `trigger:delete`. */
  scopes?: {
    create?: readonly string[]
    update?: readonly string[]
    delete?: readonly string[]
  }
  /** Optional creation form rendered inside `CreateTriggerDialog`. */
  CreateForm?: ComponentType<TriggerKindExtensionFormProps>
  /** Optional settings view rendered inside `TriggerDetail`. */
  Details?: ComponentType<TriggerKindExtensionDetailsProps>
  /** Optional summary for the workspace triggers list's Source column. */
  describeSource?: (trigger: TriggerRead) => string
  /** Heading for the Source column on this kind's tab. Defaults to "Source". */
  sourceColumn?: string
  /** Copy shown in the delete confirmation dialog. */
  deleteDescription?: string
  /** Optional link target for trigger rows (defaults to the trigger detail route). */
  getHref?: (workspaceId: string, trigger: TriggerRead) => string
  /** Optional link target for run-origin references ("Started by" labels and session source badges). */
  getOriginHref?: (workspaceId: string, triggerId: string) => string | null
}

/** Props passed to an extension binding target picker inside `AddTargetDialog`. */
export interface TriggerTargetPickerProps {
  workspaceId: string
  trigger: TriggerRead
  /** The dialog's submit button points at a `<form>` with this ID. */
  formId: string
  /** Lock or unlock dialog controls while the extension submits. */
  onPendingChange: (pending: boolean) => void
  /** Notify the dialog that the target binding was created. */
  onAdded: () => void
}

/** An additional trigger binding target type contributed by a UI extension build. */
export interface TriggerTargetTypeExtension {
  /** Unique target type identifier (must not collide with "workflow" or "agent"). */
  type: string
  /** Short sentence-case label shown in pickers and target rows. */
  label: string
  /** Icon shown in target tabs, rows, and chips. */
  icon: LucideIcon
  /**
   * Optional scope required (in addition to `trigger:update`) to add this
   * target type or put a trigger/binding using it online. This UI check is
   * advisory; the extension's backend must enforce the same scope on binding
   * create and online updates.
   */
  executeScope?: string
  /** Optional href for linking to the target from a target row. */
  getHref?: (workspaceId: string, binding: TriggerBindingRead) => string
  /** Optional form rendered inside `AddTargetDialog` when this type is selected. */
  AddForm?: ComponentType<TriggerTargetPickerProps>
  /** Optional predicate to restrict which triggers can attach this target type. */
  canAttachToTrigger?: (trigger: TriggerRead) => boolean
}

/** An extra tab/view contributed to `TriggerDetail`. */
export interface TriggerDetailViewExtension {
  /**
   * Unique tab identifier used in the `?tab=` search param. Reserved built-in
   * tab IDs (`overview`, `runs`, `stopped-events`) are ignored.
   */
  id: string
  placement: "trigger-detail"
  label: string
  icon?: LucideIcon
  /** Return false to hide this view for a specific trigger. Defaults to true. */
  isVisible?: (context: TriggerDetailExtensionContext) => boolean
  Component: ComponentType<TriggerDetailExtensionContext>
}

/** An extra tab/view contributed to `WorkspaceTriggers`. */
export interface WorkspaceTriggersViewExtension {
  /**
   * Unique view identifier used in the `?kind=` search param. Reserved IDs
   * (`all`, `form`, and built-in trigger kinds) are ignored.
   */
  id: string
  placement: "workspace-triggers"
  label: string
  icon?: LucideIcon
  /** Optional plan entitlement required to show this view. */
  entitlement?: EntitlementKey | null
  /** Return false to hide this view for a workspace. Defaults to true. */
  isVisible?: (context: WorkspaceExtensionContext) => boolean
  /**
   * Optional hook returning the number of items in this view for the
   * workspace. Shown as a badge on the view's tab and included in the
   * Triggers "All" tab count. Return `undefined` while loading, or `null`
   * when unavailable (for example when disabled or lacking permission).
   */
  useCount?: (context: WorkspaceExtensionContext) => number | null | undefined
  Component: ComponentType<WorkspaceExtensionContext>
}

/** Extra view contributed by a UI extension build. */
export type ExtensionView =
  | TriggerDetailViewExtension
  | WorkspaceTriggersViewExtension

/** Contextual banner contributed to a designated UI slot. */
export type ExtensionBanner =
  | {
      id: string
      placement: "workspace-triggers"
      isVisible?: (context: WorkspaceExtensionContext) => boolean
      Component: ComponentType<WorkspaceExtensionContext>
    }
  | {
      id: string
      placement: "trigger-detail"
      isVisible?: (context: TriggerDetailExtensionContext) => boolean
      Component: ComponentType<TriggerDetailExtensionContext>
    }

/** Registry of optional UI extension slots consumed by Tracecat builds. */
export interface FrontendExtensions {
  /**
   * A hook every chat pane calls on each render. Return a composer to accept
   * input while a turn runs, or undefined to keep the composer disabled.
   */
  useRunningComposer?: (
    context: RunningComposerContext
  ) => RunningComposer | undefined
  /** Additional trigger kinds shown in the Triggers UI. */
  triggerKinds?: readonly TriggerKindExtension[]
  /** Additional binding target types shown in trigger target pickers and rows. */
  triggerTargetTypes?: readonly TriggerTargetTypeExtension[]
  /** Extra views rendered in trigger list and trigger detail tab slots. */
  extraViews?: readonly ExtensionView[]
  /** Contextual banners rendered in designated UI banner slots. */
  banners?: readonly ExtensionBanner[]
}
