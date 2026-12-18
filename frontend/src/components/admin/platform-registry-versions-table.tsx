"use client"

import type { Row } from "@tanstack/react-table"
import { CheckIcon, Trash2Icon } from "lucide-react"
import { useCallback, useState } from "react"
import type { tracecat__admin__registry__schemas__RegistryVersionRead } from "@/client"
import {
  PlatformRegistryActionConfirmDialog,
  PlatformRegistryBreakGlassNotice,
} from "@/components/admin/platform-registry-break-glass-dialog"
import { BulkActionsPalette } from "@/components/command-palette/bulk-actions-palette"
import {
  DataTable,
  DataTableColumnHeader,
  type DataTableToolbarProps,
} from "@/components/data-table"
import { HeaderActionsPortal } from "@/components/nav/header-actions-slot"
import { Badge } from "@/components/ui/badge"
import { Checkbox } from "@/components/ui/checkbox"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
} from "@/components/ui/row-menu"
import { toast } from "@/components/ui/use-toast"
import {
  useAdminRegistryStatus,
  useAdminRegistrySync,
  useAdminRegistryVersions,
} from "@/hooks/use-admin"
import { getRelativeTime } from "@/lib/event-history"

type RegistryVersionRead =
  tracecat__admin__registry__schemas__RegistryVersionRead

export function PlatformRegistryVersionsTable() {
  const [promotingId, setPromotingId] = useState<string | null>(null)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [versionPendingPromote, setVersionPendingPromote] =
    useState<RegistryVersionRead | null>(null)
  const [versionPendingDelete, setVersionPendingDelete] =
    useState<RegistryVersionRead | null>(null)
  const [confirmBackfillOpen, setConfirmBackfillOpen] = useState(false)
  const [selectedVersions, setSelectedVersions] = useState<
    RegistryVersionRead[]
  >([])
  const [clearSelectionTrigger, setClearSelectionTrigger] = useState(0)
  const { versions, isLoading } = useAdminRegistryVersions()
  const { status } = useAdminRegistryStatus()
  const {
    promoteVersion,
    promotePending,
    deleteVersion,
    deletePending,
    backfillArtifacts,
    backfillArtifactsPending,
  } = useAdminRegistrySync()

  const handleSelectionChange = useCallback(
    (rows: Row<RegistryVersionRead>[]) => {
      const nextVersions = rows.map((row) => row.original)
      setSelectedVersions((currentVersions) => {
        if (
          currentVersions.length === nextVersions.length &&
          currentVersions.every(
            (version, index) => version.id === nextVersions[index]?.id
          )
        ) {
          return currentVersions
        }
        return nextVersions
      })
    },
    []
  )

  const handlePromote = async (version: RegistryVersionRead) => {
    setPromotingId(version.id)
    try {
      await promoteVersion({
        repositoryId: version.repository_id,
        versionId: version.id,
      })
      toast({
        title: "Version promoted",
        description: `Version ${version.version} is now the current version.`,
      })
    } catch (error) {
      console.error("Failed to promote version", error)
      toast({
        title: "Failed to promote version",
        description: "Please try again.",
        variant: "destructive",
      })
    } finally {
      setPromotingId(null)
    }
  }

  const handleBackfillSelected = async () => {
    if (selectedVersions.length === 0) return

    try {
      const result = await backfillArtifacts({
        version_ids: selectedVersions.map((version) => version.id),
      })
      toast({
        title: "Artifact backfill started",
        description: `Workflow ${result.workflow_id} queued ${result.requested_count} version${result.requested_count === 1 ? "" : "s"}.`,
      })
      setSelectedVersions([])
      setClearSelectionTrigger((value) => value + 1)
    } catch (error) {
      console.error("Failed to start artifact backfill", error)
      toast({
        title: "Failed to start artifact backfill",
        description: "Please try again.",
        variant: "destructive",
      })
    }
  }

  const handleConfirmDelete = async () => {
    if (!versionPendingDelete) return

    setDeletingId(versionPendingDelete.id)
    try {
      await deleteVersion({
        repositoryId: versionPendingDelete.repository_id,
        versionId: versionPendingDelete.id,
      })
      toast({
        title: "Version deleted",
        description: `Version ${versionPendingDelete.version} was removed.`,
      })
      setSelectedVersions((versions) =>
        versions.filter((version) => version.id !== versionPendingDelete.id)
      )
      setClearSelectionTrigger((value) => value + 1)
      setVersionPendingDelete(null)
    } catch (error) {
      console.error("Failed to delete version", error)
      toast({
        title: "Failed to delete version",
        description:
          "Only non-current versions with no workflow usage can be deleted.",
        variant: "destructive",
      })
    } finally {
      setDeletingId(null)
    }
  }

  const selectedMissingCount = selectedVersions.filter(
    (version) => !(version.artifacts_ready ?? false)
  ).length

  if (isLoading) {
    return (
      <div className="px-3 py-3 text-sm text-muted-foreground">
        Loading versions...
      </div>
    )
  }

  const toolbarProps: DataTableToolbarProps<RegistryVersionRead> = {
    ...defaultToolbarProps,
    actions:
      selectedVersions.length > 0 ? (
        <span className="whitespace-nowrap text-xs text-muted-foreground">
          {selectedVersions.length} selected, {selectedMissingCount} missing
          artifacts
        </span>
      ) : undefined,
  }

  return (
    <div>
      <PlatformRegistryBreakGlassNotice customRegistryHref="/organization/settings/custom-registry/versions" />
      <HeaderActionsPortal>
        <BulkActionsPalette
          count={selectedVersions.length}
          clear={() => {
            setSelectedVersions([])
            setClearSelectionTrigger((value) => value + 1)
          }}
          busy={backfillArtifactsPending}
          actions={[
            {
              label: "Backfill artifacts",
              run: () => setConfirmBackfillOpen(true),
            },
          ]}
        />
      </HeaderActionsPortal>
      <DataTable
        data={versions ?? []}
        getRowId={(version) => version.id}
        initialSortingState={[{ id: "created_at", desc: true }]}
        columns={[
          {
            id: "select",
            header: ({ table }) => (
              <Checkbox
                aria-label="Select visible versions"
                checked={
                  table.getIsAllPageRowsSelected()
                    ? true
                    : table.getIsSomePageRowsSelected()
                      ? "indeterminate"
                      : false
                }
                onCheckedChange={(value) =>
                  table.toggleAllPageRowsSelected(!!value)
                }
              />
            ),
            cell: ({ row }) => (
              <Checkbox
                aria-label={`Select version ${row.original.version}`}
                checked={row.getIsSelected()}
                onCheckedChange={(value) => row.toggleSelected(!!value)}
                onClick={(event) => event.stopPropagation()}
              />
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
            cell: ({ row }) => {
              const version = row.original
              return (
                <div className="flex items-center gap-2">
                  <span className="text-xs font-mono">{version.version}</span>
                  {(version.is_current ?? false) && (
                    <span className="flex items-center">
                      <span className="sr-only">Current</span>
                      <span
                        aria-hidden="true"
                        className="flex size-1.5 rounded-full bg-[hsl(var(--success)/0.55)]"
                      />
                    </span>
                  )}
                </div>
              )
            },
            enableSorting: true,
            enableHiding: false,
          },
          {
            accessorKey: "repository_id",
            header: ({ column }) => (
              <DataTableColumnHeader
                className="text-xs"
                column={column}
                title="Repository"
              />
            ),
            cell: ({ row }) => {
              const repoId = row.getValue<string>("repository_id")
              const repo = status?.repositories?.find((r) => r.id === repoId)
              return (
                <div className="text-xs text-muted-foreground">
                  {repo?.name ?? repoId.substring(0, 8)}
                </div>
              )
            },
            enableSorting: true,
            enableHiding: false,
          },
          {
            accessorKey: "commit_sha",
            header: ({ column }) => (
              <DataTableColumnHeader
                className="text-xs"
                column={column}
                title="Commit"
              />
            ),
            cell: ({ row }) => (
              <code className="text-xs text-muted-foreground">
                {row.getValue<string | null>("commit_sha")?.substring(0, 7) ??
                  "-"}
              </code>
            ),
            enableSorting: false,
            enableHiding: true,
          },
          {
            accessorKey: "artifacts_ready",
            header: ({ column }) => (
              <DataTableColumnHeader
                className="text-xs"
                column={column}
                title="Artifacts"
              />
            ),
            cell: ({ row }) => {
              const version = row.original
              return (
                <Badge
                  variant={
                    (version.artifacts_ready ?? false) ? "secondary" : "outline"
                  }
                  className="font-normal"
                >
                  {(version.artifacts_ready ?? false) ? "Ready" : "Missing"}
                </Badge>
              )
            },
            enableSorting: true,
            enableHiding: false,
          },
          {
            accessorKey: "in_use",
            header: ({ column }) => (
              <DataTableColumnHeader
                className="text-xs"
                column={column}
                title="Usage"
              />
            ),
            cell: ({ row }) => {
              const version = row.original
              return (
                <div className="flex items-center gap-2">
                  <Badge
                    variant={
                      (version.in_use ?? false) ? "secondary" : "outline"
                    }
                    className="font-normal"
                  >
                    {(version.in_use ?? false) ? "In use" : "Unused"}
                  </Badge>
                  <span className="text-xs text-muted-foreground">
                    {version.workflow_definition_count ?? 0} defs
                  </span>
                </div>
              )
            },
            enableSorting: true,
            enableHiding: false,
          },
          {
            accessorKey: "created_at",
            header: ({ column }) => (
              <DataTableColumnHeader
                className="text-xs"
                column={column}
                title="Created"
              />
            ),
            cell: ({ row }) => {
              const createdAt = row.getValue<string>("created_at")
              const date = new Date(createdAt)
              return (
                <div className="text-xs text-muted-foreground">
                  {getRelativeTime(date)}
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
              const version = row.original
              const isPromoting = promotingId === version.id && promotePending
              const isDeleting = deletingId === version.id && deletePending
              const canDelete =
                !(version.is_current ?? false) && !(version.in_use ?? false)

              if (version.is_current ?? false) return null

              return (
                <RowMenu>
                  <RowMenuButton />
                  <RowMenuContent>
                    <RowMenuItem
                      onClick={() => setVersionPendingPromote(version)}
                      disabled={isPromoting || isDeleting}
                    >
                      {isPromoting ? (
                        "Promoting..."
                      ) : (
                        <>
                          <CheckIcon className="mr-1 size-3" />
                          Promote
                        </>
                      )}
                    </RowMenuItem>
                    {canDelete && (
                      <RowMenuItem
                        onClick={() => setVersionPendingDelete(version)}
                        disabled={isDeleting || isPromoting}
                        className="text-destructive hover:text-destructive"
                      >
                        {isDeleting ? (
                          "Deleting..."
                        ) : (
                          <>
                            <Trash2Icon className="mr-1 size-3" />
                            Delete
                          </>
                        )}
                      </RowMenuItem>
                    )}
                  </RowMenuContent>
                </RowMenu>
              )
            },
          },
        ]}
        toolbarProps={toolbarProps}
        showSelectedRows
        onSelectionChange={handleSelectionChange}
        clearSelectionTrigger={clearSelectionTrigger}
      />
      <PlatformRegistryActionConfirmDialog
        open={confirmBackfillOpen}
        onOpenChange={setConfirmBackfillOpen}
        title="Backfill registry artifacts?"
        description={`Queue artifact rebuilds for ${selectedVersions.length} selected version${selectedVersions.length === 1 ? "" : "s"}.`}
        confirmLabel="Backfill artifacts"
        customRegistryHref="/organization/settings/custom-registry/versions"
        onConfirm={() => {
          setConfirmBackfillOpen(false)
          void handleBackfillSelected()
        }}
      />
      <PlatformRegistryActionConfirmDialog
        open={versionPendingPromote !== null}
        onOpenChange={(open) => {
          if (!open) setVersionPendingPromote(null)
        }}
        title="Promote platform registry version?"
        description={`Set version ${versionPendingPromote?.version ?? ""} as the current built-in registry version for all workspaces.`}
        confirmLabel="Promote version"
        customRegistryHref="/organization/settings/custom-registry/versions"
        onConfirm={() => {
          const target = versionPendingPromote
          setVersionPendingPromote(null)
          if (target) void handlePromote(target)
        }}
      />
      <PlatformRegistryActionConfirmDialog
        open={versionPendingDelete !== null}
        onOpenChange={(open) => {
          if (!open) setVersionPendingDelete(null)
        }}
        title="Delete registry version?"
        description={`Permanently remove version ${versionPendingDelete?.version ?? ""}. Only non-current versions with no workflow usage can be deleted.`}
        confirmLabel="Delete"
        destructive
        customRegistryHref="/organization/settings/custom-registry/versions"
        onConfirm={() => {
          void handleConfirmDelete()
        }}
      />
    </div>
  )
}

const defaultToolbarProps: DataTableToolbarProps<RegistryVersionRead> = {
  filterProps: {
    placeholder: "Search versions...",
    column: "version",
  },
}
