"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { format } from "date-fns"
import { useState } from "react"
import type { CaseFieldReadMinimal } from "@/client"
import { EditCustomFieldDialog } from "@/components/cases/edit-custom-field-dialog"
import {
  DataTable,
  DataTableColumnHeader,
  type DataTableToolbarProps,
} from "@/components/data-table"
import { ManagedResourceStatus } from "@/components/managed/managed-resource-status"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import { RowMenu, RowMenuContent, RowMenuItem } from "@/components/ui/row-menu"
import { useManagedResources } from "@/hooks/use-managed-resources"
import { getCaseFieldTypeConfig } from "@/lib/data-type"

interface CustomFieldsTableProps {
  fields: CaseFieldReadMinimal[]
  onDeleteField: (fieldId: string) => Promise<void>
  onReorderFields?: (fieldIds: string[]) => Promise<void>
  isDeleting?: boolean
  isReordering?: boolean
}

export function CustomFieldsTable({
  fields,
  onDeleteField,
  onReorderFields,
  isDeleting,
  isReordering,
}: CustomFieldsTableProps) {
  const [selectedField, setSelectedField] =
    useState<CaseFieldReadMinimal | null>(null)
  const [editingField, setEditingField] = useState<CaseFieldReadMinimal | null>(
    null
  )
  // Managed case fields keep their definition; values on cases stay editable.
  // A case field's id is its field name, which managed records key on.
  const { isManaged } = useManagedResources()

  return (
    <>
      <AlertDialog
        onOpenChange={(isOpen) => {
          if (!isOpen) {
            setSelectedField(null)
          }
        }}
      >
        <DataTable
          data={fields.filter((field) => !field.reserved)}
          getRowId={(field) => field.id}
          rowReordering={
            onReorderFields
              ? {
                  onReorder: onReorderFields,
                  isRowDisabled: (field) => isManaged("case_field", field.id),
                  disabled: isReordering,
                }
              : undefined
          }
          columns={[
            {
              accessorKey: "display_name",
              header: ({ column }) => (
                <DataTableColumnHeader
                  className="text-xs"
                  column={column}
                  title="Field name"
                />
              ),
              cell: ({ row }) => (
                <div className="flex items-center gap-2 text-xs text-foreground/80">
                  {row.getValue<CaseFieldReadMinimal["display_name"]>(
                    "display_name"
                  )}
                  <ManagedResourceStatus
                    resourceType="case_field"
                    id={row.original.id}
                    name={row.original.id}
                    showDetach
                  />
                </div>
              ),
              enableSorting: true,
              enableHiding: false,
            },
            {
              accessorKey: "type",
              header: ({ column }) => (
                <DataTableColumnHeader
                  className="text-xs"
                  column={column}
                  title="Data type"
                />
              ),
              cell: ({ row }) => {
                const fieldType =
                  row.getValue<CaseFieldReadMinimal["type"]>("type")
                const fieldKind = row.original.kind
                const config = getCaseFieldTypeConfig(fieldType, fieldKind)
                if (config) {
                  const Icon = config.icon
                  return (
                    <Badge
                      variant="secondary"
                      className="text-xs whitespace-nowrap"
                    >
                      <span className="inline-flex items-center gap-1.5">
                        <Icon className="size-3 shrink-0" />
                        <span className="text-xs font-medium whitespace-nowrap">
                          {config.label}
                        </span>
                      </span>
                    </Badge>
                  )
                }
                return <div className="text-xs">{fieldType}</div>
              },
              enableSorting: true,
              enableHiding: false,
            },
            {
              accessorKey: "id",
              header: ({ column }) => (
                <DataTableColumnHeader
                  className="text-xs"
                  column={column}
                  title="Reference"
                />
              ),
              cell: ({ row }) => (
                <div className="font-mono text-xs text-muted-foreground">
                  {row.getValue<CaseFieldReadMinimal["id"]>("id")}
                </div>
              ),
              enableSorting: true,
              enableHiding: false,
            },
            {
              accessorKey: "default",
              header: ({ column }) => (
                <DataTableColumnHeader
                  className="text-xs"
                  column={column}
                  title="Default value"
                />
              ),
              cell: ({ row }) => {
                const defaultValue =
                  row.getValue<CaseFieldReadMinimal["default"]>("default")
                const fieldType = row.original.type

                // Handle SELECT/MULTI_SELECT as badges
                if (fieldType === "SELECT" || fieldType === "MULTI_SELECT") {
                  let parsedValues: string[] = []
                  if (defaultValue) {
                    if (fieldType === "MULTI_SELECT") {
                      try {
                        const parsed = JSON.parse(defaultValue)
                        if (Array.isArray(parsed)) {
                          parsedValues = parsed.filter(
                            (item): item is string => typeof item === "string"
                          )
                        }
                      } catch {
                        parsedValues = [defaultValue]
                      }
                    } else {
                      parsedValues = [defaultValue]
                    }
                  }

                  if (parsedValues.length > 0) {
                    return (
                      <div className="flex flex-wrap gap-1">
                        {parsedValues.map((item, idx) => (
                          <Badge
                            key={`default-${item}-${idx}`}
                            variant="secondary"
                            className="text-[11px]"
                          >
                            {item}
                          </Badge>
                        ))}
                      </div>
                    )
                  }
                  return <div className="text-xs">-</div>
                }

                // Handle TIMESTAMPTZ defaults with date formatting
                const parsedDate =
                  typeof defaultValue === "string" &&
                  defaultValue &&
                  fieldType === "TIMESTAMPTZ"
                    ? new Date(defaultValue)
                    : null
                const isValidDate =
                  parsedDate && !Number.isNaN(parsedDate.getTime())
                    ? parsedDate
                    : null

                return (
                  <div className="text-xs">
                    {isValidDate
                      ? format(isValidDate, "MMM d yyyy '·' p")
                      : defaultValue || "-"}
                  </div>
                )
              },
              enableSorting: false,
              enableHiding: false,
            },
            {
              accessorKey: "position",
              header: ({ column }) => (
                <DataTableColumnHeader
                  className="text-xs"
                  column={column}
                  title="Order"
                />
              ),
              cell: ({ row }) => {
                const position = row.original.position
                return (
                  <div className="font-mono text-xs tabular-nums text-muted-foreground">
                    {position !== null && position !== undefined
                      ? position
                      : "-"}
                  </div>
                )
              },
              enableSorting: true,
              enableHiding: false,
            },
            {
              id: "actions",
              enableHiding: false,
              cell: ({ row }) => {
                const isLocked = isManaged("case_field", row.original.id)
                return (
                  <div className="flex justify-end">
                    <RowMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant="ghost" className="size-8 p-0">
                          <span className="sr-only">Open menu</span>
                          <DotsHorizontalIcon className="size-4" />
                        </Button>
                      </DropdownMenuTrigger>
                      <RowMenuContent align="end">
                        <RowMenuItem
                          onClick={() =>
                            navigator.clipboard.writeText(row.original.id)
                          }
                        >
                          Copy reference
                        </RowMenuItem>
                        <RowMenuItem
                          disabled={isLocked}
                          onClick={() => {
                            setEditingField(row.original)
                          }}
                        >
                          Edit field
                        </RowMenuItem>
                        <AlertDialogTrigger asChild disabled={isLocked}>
                          <RowMenuItem
                            className="text-rose-500 focus:text-rose-600"
                            disabled={isLocked}
                            onClick={() => {
                              setSelectedField(row.original)
                            }}
                          >
                            Delete
                          </RowMenuItem>
                        </AlertDialogTrigger>
                      </RowMenuContent>
                    </RowMenu>
                  </div>
                )
              },
            },
          ]}
          toolbarProps={defaultToolbarProps}
        />
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete field</AlertDialogTitle>
            <AlertDialogDescription>
              Are you sure you want to delete the field{" "}
              <strong>{selectedField?.display_name}</strong>? This action cannot
              be undone and will delete all existing values for this field
              across all cases.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={isDeleting}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={async () => {
                if (selectedField) {
                  try {
                    await onDeleteField(selectedField.id)
                    setSelectedField(null)
                  } catch (error) {
                    console.error("Failed to delete field:", error)
                    // Keep dialog open so user can see error and retry
                  }
                }
              }}
              disabled={isDeleting}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <EditCustomFieldDialog
        open={editingField !== null}
        field={editingField}
        onOpenChange={(open) => {
          if (!open) {
            setEditingField(null)
          }
        }}
      />
    </>
  )
}

const defaultToolbarProps: DataTableToolbarProps<CaseFieldReadMinimal> = {
  itemLabel: "field",
  paginate: false,
  filterProps: {
    placeholder: "Search fields...",
    column: "display_name",
  },
}
