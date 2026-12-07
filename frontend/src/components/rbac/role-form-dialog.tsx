"use client"

import { useState } from "react"
import type { RoleReadWithScopes, ScopeRead } from "@/client"
import { PermissionsEditor } from "@/components/rbac/permissions-editor"
import { Button } from "@/components/ui/button"
import {
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

export interface RoleFormDialogProps {
  title: string
  description: string
  scopes: ScopeRead[]
  initialData?: RoleReadWithScopes
  onSubmit: (
    name: string,
    description: string,
    scopeIds: string[]
  ) => Promise<void>
  isPending: boolean
  onOpenChange: (open: boolean) => void
  /** Filter resource categories to show (defaults to all) */
  categoryFilter?: (categoryKey: string) => boolean
}

export function RoleFormDialog({
  title,
  description,
  scopes,
  initialData,
  onSubmit,
  isPending,
  onOpenChange,
  categoryFilter,
}: RoleFormDialogProps) {
  const [name, setName] = useState(initialData?.name ?? "")
  const [roleDescription, setRoleDescription] = useState(
    initialData?.description ?? ""
  )
  const [selectedScopeIds, setSelectedScopeIds] = useState<Set<string>>(
    new Set(initialData?.scopes?.map((s) => s.id) ?? [])
  )

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!name.trim()) return
    await onSubmit(
      name.trim(),
      roleDescription.trim(),
      Array.from(selectedScopeIds)
    )
  }

  return (
    <DialogContent size="xl" className="max-w-4xl">
      <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <DialogBody className="gap-5">
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="role-name">Role name</Label>
              <Input
                id="role-name"
                placeholder="e.g., Security Analyst"
                value={name}
                onChange={(e) => setName(e.target.value)}
                required
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="role-description">Description</Label>
              <Input
                id="role-description"
                placeholder="Optional description"
                value={roleDescription}
                onChange={(e) => setRoleDescription(e.target.value)}
              />
            </div>
          </div>
          <PermissionsEditor
            scopes={scopes}
            selectedScopeIds={selectedScopeIds}
            onSelectedScopeIdsChange={setSelectedScopeIds}
            categoryFilter={categoryFilter}
          />
        </DialogBody>
        <DialogFooter>
          <Button size="sm" type="submit" disabled={!name.trim() || isPending}>
            {isPending
              ? initialData
                ? "Saving..."
                : "Creating..."
              : initialData
                ? "Save changes"
                : "Create role"}
          </Button>
        </DialogFooter>
      </form>
    </DialogContent>
  )
}
