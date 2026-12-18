"use client"

import { ArrowUpRight } from "lucide-react"
import {
  type CaseClosureProperty,
  type CaseDropdownDefinitionRead,
  type CaseFieldReadMinimal,
  caseDropdownsUpdateDropdownDefinition,
  casesUpdateField,
  workspacesUpdateWorkspace,
} from "@/client"
import { DataTable, DataTableColumnHeader } from "@/components/data-table"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Button } from "@/components/ui/button"
import { Switch } from "@/components/ui/switch"
import { toast } from "@/components/ui/use-toast"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import { useCaseDropdownDefinitions, useCaseFields } from "@/lib/hooks"
import { useMutation, useQueryClient } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Row shape for the unified closure requirements table. */
type ClosureRow = {
  name: string
  type: string
  required_on_closure: boolean
} & (
  | { kind: "property"; id: CaseClosureProperty }
  | { kind: "field" | "dropdown"; id: string }
)

/**
 * Manage the properties, custom fields, and dropdowns required on closure.
 */
export function ClosureRequirementsView() {
  const workspaceId = useWorkspaceId()
  const queryClient = useQueryClient()
  const { workspace, workspaceLoading, workspaceError } = useWorkspaceDetails()
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  const caseAddonsEnabled = hasEntitlement("case_addons")

  const { caseFields, caseFieldsIsLoading, caseFieldsError } =
    useCaseFields(workspaceId)
  const {
    dropdownDefinitions,
    dropdownDefinitionsIsLoading,
    dropdownDefinitionsError,
  } = useCaseDropdownDefinitions(workspaceId, caseAddonsEnabled)

  const { mutateAsync: updateProperties, isPending: isUpdatingProperties } =
    useMutation({
      mutationFn: (properties: CaseClosureProperty[]) =>
        workspacesUpdateWorkspace({
          workspaceId,
          requestBody: {
            settings: { case_closure_required_properties: properties },
          },
        }),
      meta: { suppressErrorToast: true },
      onSuccess: async (updatedWorkspace) => {
        queryClient.setQueryData(["workspace", workspaceId], updatedWorkspace)
        await queryClient.invalidateQueries({
          queryKey: ["workspace", workspaceId],
        })
      },
    })

  const { mutateAsync: updateField } = useMutation({
    mutationFn: async ({
      fieldId,
      requiredOnClosure,
    }: {
      fieldId: string
      requiredOnClosure: boolean
    }) => {
      await casesUpdateField({
        workspaceId,
        fieldId,
        requestBody: { required_on_closure: requiredOnClosure },
      })
    },
    meta: { suppressErrorToast: false },
    onMutate: async ({ fieldId, requiredOnClosure }) => {
      await queryClient.cancelQueries({
        queryKey: ["case-fields", workspaceId],
      })
      const previousFields = queryClient.getQueryData<CaseFieldReadMinimal[]>([
        "case-fields",
        workspaceId,
      ])
      queryClient.setQueryData<CaseFieldReadMinimal[]>(
        ["case-fields", workspaceId],
        (old) =>
          old?.map((f) =>
            f.id === fieldId
              ? { ...f, required_on_closure: requiredOnClosure }
              : f
          )
      )
      return { previousFields }
    },
    onError: (_err, _vars, context) => {
      if (context?.previousFields) {
        queryClient.setQueryData(
          ["case-fields", workspaceId],
          context.previousFields
        )
      }
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["case-fields", workspaceId] })
    },
  })

  const { mutateAsync: updateDropdown } = useMutation({
    mutationFn: async ({
      definitionId,
      requiredOnClosure,
    }: {
      definitionId: string
      requiredOnClosure: boolean
    }) => {
      await caseDropdownsUpdateDropdownDefinition({
        workspaceId,
        definitionId,
        requestBody: { required_on_closure: requiredOnClosure },
      })
    },
    meta: { suppressErrorToast: false },
    onMutate: async ({ definitionId, requiredOnClosure }) => {
      await queryClient.cancelQueries({
        queryKey: ["case-dropdown-definitions", workspaceId],
      })
      const previousDropdowns = queryClient.getQueryData<
        CaseDropdownDefinitionRead[]
      >(["case-dropdown-definitions", workspaceId])
      queryClient.setQueryData<CaseDropdownDefinitionRead[]>(
        ["case-dropdown-definitions", workspaceId],
        (old) =>
          old?.map((d) =>
            d.id === definitionId
              ? { ...d, required_on_closure: requiredOnClosure }
              : d
          )
      )
      return { previousDropdowns }
    },
    onError: (_err, _vars, context) => {
      if (context?.previousDropdowns) {
        queryClient.setQueryData(
          ["case-dropdown-definitions", workspaceId],
          context.previousDropdowns
        )
      }
    },
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: ["case-dropdown-definitions", workspaceId],
      })
    },
  })

  if (entitlementsLoading) {
    return <CenteredSpinner />
  }

  if (!caseAddonsEnabled) {
    return (
      <div className="size-full overflow-auto">
        <div className="container flex h-full max-w-[1000px] items-center justify-center py-8">
          <EntitlementRequiredEmptyState
            title="Enterprise only"
            description="Closure requirements are only available on enterprise plans."
          >
            <Button
              variant="link"
              asChild
              className="text-muted-foreground"
              size="sm"
            >
              <a
                href="https://tracecat.com"
                target="_blank"
                rel="noopener noreferrer"
              >
                Learn more <ArrowUpRight className="size-4" />
              </a>
            </Button>
          </EntitlementRequiredEmptyState>
        </div>
      </div>
    )
  }

  if (workspaceLoading || caseFieldsIsLoading || dropdownDefinitionsIsLoading) {
    return <CenteredSpinner />
  }

  if (workspaceError) {
    return (
      <AlertNotification
        level="error"
        message="Error loading workspace info."
      />
    )
  }

  if (!workspace) {
    return <AlertNotification level="error" message="Workspace not found." />
  }

  if (caseFieldsError) {
    return <AlertNotification level="error" message={caseFieldsError.message} />
  }

  if (dropdownDefinitionsError) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading dropdowns: ${dropdownDefinitionsError.message}`}
      />
    )
  }

  const customFields = (caseFields ?? []).filter((f) => !f.reserved)
  const dropdowns = dropdownDefinitions ?? []
  const properties = workspace.settings?.case_closure_required_properties ?? []

  const rows: ClosureRow[] = [
    {
      id: "verdict",
      name: "Verdict",
      type: "Built-in property",
      kind: "property",
      required_on_closure: properties.includes("verdict"),
    },
    ...customFields.map(
      (f): ClosureRow => ({
        id: f.id,
        name: f.display_name,
        type: f.kind ?? f.type,
        kind: "field",
        required_on_closure: f.required_on_closure ?? false,
      })
    ),
    ...dropdowns.map(
      (d): ClosureRow => ({
        id: d.id,
        name: d.name,
        type: "Dropdown",
        kind: "dropdown",
        required_on_closure: d.required_on_closure,
      })
    ),
  ]

  async function handleToggle(row: ClosureRow, checked: boolean) {
    try {
      if (row.kind === "property") {
        const remaining = properties.filter((property) => property !== row.id)
        await updateProperties(checked ? [...remaining, row.id] : remaining)
      } else if (row.kind === "field") {
        await updateField({ fieldId: row.id, requiredOnClosure: checked })
      } else {
        await updateDropdown({
          definitionId: row.id,
          requiredOnClosure: checked,
        })
      }
      toast({
        title: checked ? "Marked as required" : "Requirement removed",
        description: `${row.name} ${checked ? "will be" : "is no longer"} required on closure.`,
      })
    } catch {
      toast({
        variant: "destructive",
        title: "Failed to update",
        description: "Please try again.",
      })
    }
  }

  return (
    <div className="size-full overflow-auto">
      <div className="container flex h-full max-w-[1000px] flex-col space-y-8 py-8">
        <div className="space-y-4">
          <DataTable
            data={rows}
            toolbarProps={{
              filterProps: {
                column: "name",
                placeholder: "Filter by name...",
              },
            }}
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
                  <div className="text-xs text-foreground/80">
                    {row.getValue<string>("name")}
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
                    title="Type"
                  />
                ),
                cell: ({ row }) => (
                  <div className="text-xs text-muted-foreground">
                    {row.getValue<string>("type")}
                  </div>
                ),
                enableSorting: true,
                enableHiding: false,
              },
              {
                accessorKey: "required_on_closure",
                header: ({ column }) => (
                  <DataTableColumnHeader
                    className="text-xs"
                    column={column}
                    title="Required"
                  />
                ),
                cell: ({ row }) => (
                  <Switch
                    aria-label={`Require ${row.original.name} on closure`}
                    checked={row.getValue<boolean>("required_on_closure")}
                    disabled={
                      row.original.kind === "property" && isUpdatingProperties
                    }
                    onCheckedChange={(checked) =>
                      handleToggle(row.original, checked)
                    }
                  />
                ),
                enableSorting: false,
                enableHiding: false,
              },
            ]}
          />
        </div>
      </div>
    </div>
  )
}
