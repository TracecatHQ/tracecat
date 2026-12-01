"use client"

import { PencilIcon, TriangleAlertIcon } from "lucide-react"
import Link from "next/link"
import { useState } from "react"
import type {
  Filter_Output,
  TableTriggerOperation,
  TriggerRead,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { describeFilter } from "@/components/triggers/table/table-filter"
import { TableTriggerForm } from "@/components/triggers/table/table-trigger-form"
import type {
  TriggerConfig,
  TriggerKindDetailsProps,
} from "@/components/triggers/trigger-kind-types"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { toast } from "@/components/ui/use-toast"
import { useTriggerMutations } from "@/hooks/use-triggers"

const EDIT_TABLE_TRIGGER_FORM_ID = "edit-table-trigger-form"

const OPERATION_LABELS: Record<TableTriggerOperation, string> = {
  insert: "Insert",
  update: "Update",
}

/** "Insert, update" for a table trigger's operations. */
export function describeOperations(
  operations: TableTriggerOperation[]
): string {
  const text = operations.map((each) => OPERATION_LABELS[each]).join(", ")
  return text.charAt(0) + text.slice(1).toLowerCase()
}

/**
 * "alerts · insert, update · filtered", for the list's source column. A
 * filter broken by a column change says so: the trigger matches nothing.
 */
export function describeTableTrigger(trigger: TriggerRead): string {
  if (trigger.config.kind !== "table") {
    return ""
  }
  const { table_name, operations, filter, filter_error } = trigger.config
  const parts = [table_name, describeOperations(operations).toLowerCase()]
  if (filter_error) {
    parts.push("filter matches nothing")
  } else if (filter) {
    parts.push("filtered")
  }
  return parts.join(" · ")
}

/** The settings of a table trigger, and the dialog that edits them. */
export function TableTriggerDetails({
  workspaceId,
  trigger,
}: TriggerKindDetailsProps) {
  const canUpdateTriggers = useScopeCheck("trigger:update")
  const canReadTables = useScopeCheck("table:read")
  const [editOpen, setEditOpen] = useState(false)
  if (trigger.config.kind !== "table") {
    return null
  }
  const config = trigger.config
  const canEdit = canUpdateTriggers === true && canReadTables === true
  return (
    <div className="space-y-4">
      {config.filter_error ? (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-destructive/40 px-3 py-2 text-xs text-destructive"
        >
          <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" />
          <span>{config.filter_error}</span>
        </div>
      ) : null}
      <dl className="grid grid-cols-[120px_1fr] gap-x-4 gap-y-2 text-xs">
        <dt className="text-muted-foreground">Table</dt>
        <dd className="min-w-0 break-words">
          <Link
            href={`/workspaces/${workspaceId}/tables/${config.table_id}`}
            className="hover:underline"
          >
            {config.table_name}
          </Link>
        </dd>
        <dt className="text-muted-foreground">Fires on</dt>
        <dd>{describeOperations(config.operations)}</dd>
        <dt className="text-muted-foreground">Only rows where</dt>
        <dd className="min-w-0 break-words">
          {config.filter ? (
            <FilterSummary filter={config.filter} />
          ) : (
            <span className="text-muted-foreground">Every row</span>
          )}
        </dd>
      </dl>
      {canEdit ? (
        <Button
          variant="outline"
          size="sm"
          className="h-7"
          onClick={() => setEditOpen(true)}
        >
          <PencilIcon className="mr-1 size-3.5" />
          Edit settings
        </Button>
      ) : null}
      {editOpen ? (
        <EditTableTriggerDialog
          workspaceId={workspaceId}
          trigger={trigger}
          open={editOpen}
          onOpenChange={setEditOpen}
        />
      ) : null}
    </div>
  )
}

/** A stored filter in words: one line per top-level condition. */
function FilterSummary({ filter }: { filter: Filter_Output }) {
  let joiner: string | null = null
  let children: Filter_Output[] = [filter]
  if ("and" in filter) {
    joiner = "All of"
    children = filter.and
  } else if ("or" in filter) {
    joiner = "Any of"
    children = filter.or
  }
  if (joiner === null || children.length < 2) {
    return <span className="font-mono">{describeFilter(filter)}</span>
  }
  return (
    <div className="space-y-1">
      <p className="text-muted-foreground">{joiner}</p>
      <ul className="space-y-0.5 font-mono">
        {children.map((child, index) => (
          // Conditions have no ID; the stored order is stable.
          <li key={index}>{describeFilter(child)}</li>
        ))}
      </ul>
    </div>
  )
}

function EditTableTriggerDialog({
  workspaceId,
  trigger,
  open,
  onOpenChange,
}: {
  workspaceId: string
  trigger: TriggerRead
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const { updateTrigger } = useTriggerMutations(workspaceId)
  const [saving, setSaving] = useState(false)
  if (trigger.config.kind !== "table") {
    return null
  }

  async function handleSave(resolveConfig: () => Promise<TriggerConfig>) {
    setSaving(true)
    try {
      const config = await resolveConfig()
      await updateTrigger.mutateAsync({
        triggerId: trigger.id,
        requestBody: { config },
      })
    } finally {
      setSaving(false)
    }
    onOpenChange(false)
    toast({ title: "Trigger updated" })
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && saving) return
        onOpenChange(next)
      }}
    >
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Edit {trigger.name}</DialogTitle>
          <DialogDescription>
            Change which row changes start this trigger&apos;s targets.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <TableTriggerForm
            formId={EDIT_TABLE_TRIGGER_FORM_ID}
            pending={saving}
            onSubmit={handleSave}
            initial={trigger.config}
          />
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            type="submit"
            form={EDIT_TABLE_TRIGGER_FORM_ID}
            disabled={saving}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
