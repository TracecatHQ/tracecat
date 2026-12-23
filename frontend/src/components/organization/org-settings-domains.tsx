"use client"

import type { tracecat__organization__schemas__OrgDomainRead } from "@/client"
import {
  DataTable,
  DataTableColumnHeader,
  type DataTableToolbarProps,
} from "@/components/data-table"
import { Badge } from "@/components/ui/badge"
import { useOrgDomains } from "@/hooks/use-org-domains"

function formatVerificationMethod(method: string): string {
  if (method === "platform_admin") {
    return "Platform-assigned"
  }
  return method.replaceAll("_", " ")
}

const TOOLBAR_PROPS: DataTableToolbarProps<tracecat__organization__schemas__OrgDomainRead> =
  {
    itemLabel: "domain",
    paginate: false,
    filterProps: {
      placeholder: "Search domains...",
      column: "domain",
    },
  }

/** Domains assigned to the organization, as a read-only full-width table. */
export function OrgSettingsDomains() {
  const { domains, isLoading, error } = useOrgDomains()

  return (
    <DataTable
      data={domains ?? []}
      isLoading={isLoading}
      error={error}
      errorMessage={
        error
          ? `Error loading organization domains: ${error.message}`
          : undefined
      }
      emptyMessage="No domains assigned yet. Contact a platform administrator to add one."
      initialSortingState={[{ id: "domain", desc: false }]}
      columns={[
        {
          accessorKey: "domain",
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Domain"
            />
          ),
          cell: ({ row }) => (
            <div className="flex items-center gap-2 text-xs font-medium">
              {row.original.domain}
              {row.original.is_primary && (
                <Badge variant="secondary">Primary</Badge>
              )}
            </div>
          ),
          enableSorting: true,
          enableHiding: false,
        },
        {
          accessorKey: "verification_method",
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Verification"
            />
          ),
          cell: ({ row }) => (
            <div className="text-xs text-muted-foreground">
              {formatVerificationMethod(row.original.verification_method)}
            </div>
          ),
          enableSorting: true,
          enableHiding: false,
        },
        {
          accessorKey: "is_active",
          header: ({ column }) => (
            <DataTableColumnHeader
              className="text-xs"
              column={column}
              title="Status"
            />
          ),
          cell: ({ row }) => (
            <Badge variant={row.original.is_active ? "secondary" : "outline"}>
              {row.original.is_active ? "Active" : "Inactive"}
            </Badge>
          ),
          enableSorting: true,
          enableHiding: false,
        },
      ]}
      toolbarProps={TOOLBAR_PROPS}
    />
  )
}
