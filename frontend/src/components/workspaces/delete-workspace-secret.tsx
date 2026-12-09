"use client"

import type React from "react"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { affectedOnlineWorkflowsForSecret } from "@/components/onboarding/setup-tracecat-model"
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
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"
import { useContentPack } from "@/hooks/use-content-pack"
import { useWorkspaceSecrets, type WorkspaceSecretListItem } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

export function DeleteSecretAlertDialog({
  selectedSecret,
  setSelectedSecret,
  children,
}: React.PropsWithChildren<{
  selectedSecret: WorkspaceSecretListItem | null
  setSelectedSecret: (selectedSecret: WorkspaceSecretListItem | null) => void
}>) {
  const workspaceId = useWorkspaceId()
  const { deleteSecretById } = useWorkspaceSecrets(workspaceId, {
    listEnabled: false,
  })
  const builtinEnabled = useBuiltinContentPackEnabled()
  const canViewAgents = useScopeCheck("agent:read")
  const contentPackEnabled =
    builtinEnabled &&
    canViewAgents === true &&
    selectedSecret !== null &&
    selectedSecret.environment === "default"
  const { contentPack, contentPackLoading } = useContentPack(workspaceId, {
    enabled: contentPackEnabled,
  })
  const affectedWorkflows = selectedSecret
    ? affectedOnlineWorkflowsForSecret(
        contentPack,
        selectedSecret.name,
        selectedSecret.environment
      )
    : []
  return (
    <AlertDialog
      onOpenChange={(isOpen) => {
        if (!isOpen) {
          setSelectedSecret(null)
        }
      }}
    >
      {children}
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Delete secret</AlertDialogTitle>
          <AlertDialogDescription asChild>
            <div className="space-y-2 text-sm text-muted-foreground">
              <p>
                Are you sure you want to delete this secret from the workspace?
                This action cannot be undone.
              </p>
              {affectedWorkflows.length > 0 && (
                <div className="rounded-md border border-amber-700/50 bg-amber-950/30 p-2.5 text-xs text-foreground">
                  <p className="font-medium">
                    Online built-in workflows that use this credential:
                  </p>
                  <ul className="mt-1 list-disc space-y-0.5 pl-4">
                    {affectedWorkflows.map((wf) => (
                      <li key={wf.alias}>
                        {wf.title}{" "}
                        <span className="font-mono text-muted-foreground">
                          ({wf.alias})
                        </span>
                      </li>
                    ))}
                  </ul>
                  <p className="mt-1.5 text-[11px] text-muted-foreground">
                    Their schedules stay active, and scheduled runs will fail on
                    their first action that needs it until you reconnect.
                  </p>
                </div>
              )}
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction
            variant="destructive"
            disabled={contentPackEnabled && contentPackLoading}
            onClick={async () => {
              if (selectedSecret) {
                console.log("Deleting secret", selectedSecret)
                await deleteSecretById(selectedSecret)
              }
              setSelectedSecret(null)
            }}
          >
            Confirm
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

export const DeleteSecretAlertDialogTrigger = AlertDialogTrigger
