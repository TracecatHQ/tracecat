"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { CopyIcon, CopyPlusIcon, PencilIcon, Trash2Icon } from "lucide-react"
import type { CaseTypeReadMinimal } from "@/client"
import { CaseTypeIcon } from "@/components/cases/case-type-badge"
import {
  DataTable,
  DataTableColumnHeader,
  type DataTableToolbarProps,
} from "@/components/data-table"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { shortTimeAgo } from "@/lib/utils"

interface CaseTypesTableProps {
  caseTypes: CaseTypeReadMinimal[]
  onEdit: (caseType: CaseTypeReadMinimal) => void
  onDuplicate: (caseType: CaseTypeReadMinimal) => void
  onDelete: (caseType: CaseTypeReadMinimal) => void
}

const defaultToolbarProps: DataTableToolbarProps<CaseTypeReadMinimal> = {
  filterProps: {
    placeholder: "Search case types...",
    column: "name",
  },
}

/** Case types table. A row opens its case type for editing. */
export function CaseTypesTable({
  caseTypes,
  onEdit,
  onDuplicate,
  onDelete,
}: CaseTypesTableProps) {
  return (
    <DataTable
      data={caseTypes}
      getRowId={(caseType) => caseType.ref}
      onClickRow={(row) => () => onEdit(row.original)}
      toolbarProps={defaultToolbarProps}
      columns={[
        {
          accessorKey: "name",
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Name"
            />
          ),
          cell: ({ row }) => (
            <button
              type="button"
              className="flex min-w-0 items-center gap-1.5 rounded-sm text-left text-xs font-medium text-foreground/80 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
              onClick={(event) => {
                event.stopPropagation()
                onEdit(row.original)
              }}
            >
              <CaseTypeIcon caseType={row.original} />
              <span className="truncate">{row.original.name}</span>
            </button>
          ),
          enableSorting: true,
          enableHiding: false,
        },
        {
          accessorKey: "ref",
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Reference"
            />
          ),
          cell: ({ row }) => (
            <div className="font-mono text-xs text-muted-foreground">
              {row.original.ref}
            </div>
          ),
          enableSorting: true,
          enableHiding: false,
        },
        {
          accessorKey: "description",
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Description"
            />
          ),
          cell: ({ row }) => (
            <div className="max-w-[420px] truncate text-xs text-muted-foreground">
              {row.original.description}
            </div>
          ),
          enableSorting: false,
          enableHiding: false,
        },
        {
          accessorKey: "version",
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Version"
            />
          ),
          cell: ({ row }) => (
            <div className="text-xs text-muted-foreground">
              v{row.original.version}
            </div>
          ),
          enableSorting: true,
          enableHiding: false,
        },
        {
          id: "case_count",
          accessorFn: (caseType) => caseType.case_count ?? 0,
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Cases"
            />
          ),
          cell: ({ row }) => (
            <div className="text-xs tabular-nums text-muted-foreground">
              {row.original.case_count ?? 0}
            </div>
          ),
          enableSorting: true,
          enableHiding: false,
        },
        {
          accessorKey: "updated_at",
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Updated"
            />
          ),
          cell: ({ row }) => (
            <div className="text-xs text-muted-foreground">
              {row.original.updated_at
                ? shortTimeAgo(new Date(row.original.updated_at))
                : null}
            </div>
          ),
          enableSorting: true,
          enableHiding: false,
        },
        {
          id: "actions",
          enableHiding: false,
          cell: ({ row }) => {
            const caseType = row.original
            return (
              // Menu items are portalled but still bubble to the row in React.
              <div
                className="flex justify-end"
                onClick={(event) => event.stopPropagation()}
                onKeyDown={(event) => event.stopPropagation()}
              >
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      variant="ghost"
                      className="size-8 p-0"
                      aria-label={`Actions for ${caseType.name}`}
                    >
                      <DotsHorizontalIcon className="size-4" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end">
                    <DropdownMenuItem
                      onClick={() =>
                        navigator.clipboard.writeText(caseType.ref)
                      }
                    >
                      <CopyIcon className="mr-2 size-3" />
                      Copy reference
                    </DropdownMenuItem>
                    <DropdownMenuItem onClick={() => onEdit(caseType)}>
                      <PencilIcon className="mr-2 size-3" />
                      Edit case type
                    </DropdownMenuItem>
                    <DropdownMenuItem onClick={() => onDuplicate(caseType)}>
                      <CopyPlusIcon className="mr-2 size-3" />
                      Duplicate case type
                    </DropdownMenuItem>
                    <DropdownMenuItem
                      className="text-rose-500 focus:text-rose-600"
                      onClick={() => onDelete(caseType)}
                    >
                      <Trash2Icon className="mr-2 size-3" />
                      Delete case type
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
            )
          },
        },
      ]}
    />
  )
}
