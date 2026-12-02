import type { TriggerKind, TriggerRead } from "@/client"
import {
  CaseTriggerTriggerDetails,
  describeCaseTrigger,
} from "@/components/triggers/case-trigger/case-trigger-trigger-details"
import { CaseTriggerTriggerForm } from "@/components/triggers/case-trigger/case-trigger-trigger-form"
import { ObjectStorageTriggerDetails } from "@/components/triggers/object-storage/object-storage-trigger-details"
import { ObjectStorageTriggerForm } from "@/components/triggers/object-storage/object-storage-trigger-form"
import {
  describeSchedule,
  ScheduleTriggerDetails,
} from "@/components/triggers/schedule/schedule-trigger-details"
import { ScheduleTriggerForm } from "@/components/triggers/schedule/schedule-trigger-form"
import {
  describeTableTrigger,
  TableTriggerDetails,
} from "@/components/triggers/table/table-trigger-details"
import { TableTriggerForm } from "@/components/triggers/table/table-trigger-form"
import { TRIGGER_KIND_ICONS } from "@/components/triggers/trigger-kind-icons"
import type {
  ShownTriggerKind,
  TriggerKindDefinition,
} from "@/components/triggers/trigger-kind-types"
import {
  describeWebhook,
  WebhookTriggerDetails,
  webhookFixedTargets,
} from "@/components/triggers/webhook/webhook-trigger-details"
import { WebhookTriggerForm } from "@/components/triggers/webhook/webhook-trigger-form"

/**
 * Every trigger kind the Triggers tab can create and show. Adding a kind is
 * one entry here plus its form and details components; the list, the create
 * dialog and the detail page read nothing else.
 */
export const TRIGGER_KINDS: Record<ShownTriggerKind, TriggerKindDefinition> = {
  schedule: {
    kind: "schedule",
    label: "Schedule",
    description: "Runs a workflow on a cron expression or a fixed interval.",
    icon: TRIGGER_KIND_ICONS.schedule,
    entitlement: null,
    // As the API checks them: creating reads the schedule back and binds the
    // workflow, so it also needs schedule:read and workflow:execute. The form
    // lists workflows to pick from, which needs workflow:read.
    scopes: {
      create: [
        "schedule:create",
        "schedule:read",
        "workflow:execute",
        "workflow:read",
      ],
      update: ["schedule:update"],
      delete: ["schedule:delete"],
    },
    namePlaceholder: "Nightly report",
    createdHint: "Put it online to start running the workflow.",
    deleteDescription:
      "This deletes the workflow's schedule. The workflow stops running on it.",
    fixedTargets:
      "A schedule runs the workflow it was created for. To run another workflow, create another schedule.",
    targetsEntitlement: "trigger_targets",
    describeSource: describeSchedule,
    sourceColumn: "Runs",
    CreateForm: ScheduleTriggerForm,
    Details: ScheduleTriggerDetails,
  },
  webhook: {
    kind: "webhook",
    label: "Webhook",
    description: "Runs a workflow for each request to its webhook URL.",
    icon: TRIGGER_KIND_ICONS.webhook,
    entitlement: null,
    // As the API checks them: a webhook is changed with workflow:update, as
    // on the workflow page, and creating binds the workflow, so it needs
    // workflow:execute. Reading it (its URL holds the secret) needs
    // workflow:read, which also lists the workflows to pick from.
    scopes: {
      create: ["workflow:update", "workflow:execute", "workflow:read"],
      update: ["workflow:update"],
      delete: ["workflow:update"],
    },
    namePlaceholder: "Alert intake",
    createdHint:
      "It keeps the webhook's on/off status. If it's offline, put it online to start accepting requests at its URL.",
    deleteDescription:
      "This turns the workflow's webhook off and removes it from this list. The webhook, its settings and its URL stay on the workflow; turning it on again lists it here again.",
    fixedTargetsFor: webhookFixedTargets,
    targetsEntitlement: "trigger_targets",
    describeSource: describeWebhook,
    sourceColumn: "Request rules",
    CreateForm: WebhookTriggerForm,
    Details: WebhookTriggerDetails,
  },
  case_trigger: {
    kind: "case_trigger",
    // "Case event": the dialog says "New case event trigger", and the list's
    // kind column names what fires it, as for the other kinds.
    label: "Case event",
    description: "Runs workflows or agents when selected case events occur.",
    icon: TRIGGER_KIND_ICONS.case_trigger,
    entitlement: "case_addons",
    // As the API checks them: a case trigger is changed with workflow:update,
    // as on the workflow page, and creating binds the workflow, so it needs
    // workflow:execute. Reading it needs workflow:read, which also lists the
    // workflows to pick from.
    scopes: {
      create: ["workflow:update", "workflow:execute", "workflow:read"],
      update: ["workflow:update"],
      delete: ["workflow:update"],
    },
    namePlaceholder: "Closed case follow-up",
    createdHint:
      "It keeps the case trigger's on/off status. If it's offline, put it online to start running the workflow on case events.",
    deleteDescription:
      "A workflow's case trigger is turned off and removed from this list; its case events and tag allowlist stay on the workflow, and turning it on again lists it here again. A case trigger with no workflow of its own is deleted with its settings and targets.",
    fixedTargets:
      "A case trigger runs the workflow it belongs to. To run another workflow, use that workflow's case trigger.",
    targetsEntitlement: "trigger_targets",
    // One with no workflow of its own: the API's read scope only.
    targetsScopes: { create: ["workflow:read"], update: [], delete: [] },
    describeSource: describeCaseTrigger,
    sourceColumn: "Case events",
    CreateForm: CaseTriggerTriggerForm,
    Details: CaseTriggerTriggerDetails,
  },
  object_storage: {
    kind: "object_storage",
    label: "Object storage",
    description: "Runs when a new object lands in a storage bucket.",
    icon: TRIGGER_KIND_ICONS.object_storage,
    entitlement: "object_triggers",
    scopes: { create: [], update: [], delete: [] },
    namePlaceholder: "New uploads",
    createdHint: "Add a target, then put the trigger online.",
    deleteDescription:
      "Its targets are removed too. The event source stays, so other triggers can keep using it.",
    describeSource: (trigger: TriggerRead) => {
      if (trigger.config.kind !== "object_storage") {
        return ""
      }
      const prefix = trigger.config.key_prefix
      return prefix
        ? `${trigger.config.source_name} · ${prefix}`
        : trigger.config.source_name
    },
    sourceColumn: "Event source · key prefix",
    CreateForm: ObjectStorageTriggerForm,
    Details: ObjectStorageTriggerDetails,
  },
  table: {
    kind: "table",
    label: "Table",
    description: "Runs for each inserted or updated table row that matches.",
    icon: TRIGGER_KIND_ICONS.table,
    entitlement: "table_triggers",
    // Not offered at all until the plan has it.
    hiddenWhenLocked: true,
    // As the API checks them: a table trigger's settings and events are the
    // table's rows and columns, so creating and changing it (read back after)
    // need table:read, which also lists the tables to pick from.
    scopes: {
      create: ["table:read"],
      update: ["table:read"],
      delete: [],
    },
    namePlaceholder: "New high severity alerts",
    createdHint: "Add a target, then put the trigger online.",
    deleteDescription:
      "Its targets are removed too. The table and its rows stay as they are.",
    describeSource: describeTableTrigger,
    sourceColumn: "Table · fires on",
    CreateForm: TableTriggerForm,
    Details: TableTriggerDetails,
  },
}

/** Kinds in picker order. */
export const TRIGGER_KIND_LIST: TriggerKindDefinition[] =
  Object.values(TRIGGER_KINDS)

/** Whether the Triggers tab can show this kind (see `ShownTriggerKind`). */
export function isShownTriggerKind(
  kind: TriggerKind | string
): kind is ShownTriggerKind {
  // Own keys only: an unknown kind like "toString" must not hit the prototype.
  return Object.prototype.hasOwnProperty.call(TRIGGER_KINDS, kind)
}

/**
 * The definition for a trigger's kind, or `undefined` for a kind this build
 * does not show (a newer API, or a kind without a form yet).
 */
export function getTriggerKind(
  trigger: Pick<TriggerRead, "kind">
): TriggerKindDefinition | undefined {
  if (!isShownTriggerKind(trigger.kind)) {
    return undefined
  }
  return TRIGGER_KINDS[trigger.kind]
}
