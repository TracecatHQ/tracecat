"use client"

import {
  Copy,
  ExternalLinkIcon,
  FolderIcon,
  FolderKanban,
  Pencil,
  Pyramid,
  TagsIcon,
  Trash2,
} from "lucide-react"
import Link from "next/link"
import { useRouter, useSearchParams } from "next/navigation"
import { useCallback, useEffect, useMemo, useState } from "react"
import type {
  SkillDirectoryItem,
  SkillFolderDirectoryItem,
  SkillReadMinimal,
  SkillTagRead,
  TagRead,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  FileTreeCommand,
  getFileTreeItems,
  ROOT_FOLDER_NAME,
} from "@/components/dashboard/file-tree-command"
import { FolderNotEmptyDialog } from "@/components/folder-not-empty-dialog"
import { CenteredSpinner, Spinner } from "@/components/loading/spinner"
import { ManagedResourceStatus } from "@/components/managed/managed-resource-status"
import { BuiltinReadinessBadge } from "@/components/onboarding/builtin-readiness-badge"
import { DeleteSkillDialog } from "@/components/skills/delete-skill-dialog"
import {
  DEFAULT_SKILL_SORT,
  SkillsHeader,
  type SkillsSortValue,
  type SkillsViewMode,
} from "@/components/skills/skills-header"
import { useSkillAgentFilter } from "@/components/skills/use-skill-agent-filter"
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
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Input } from "@/components/ui/input"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  RowMenu,
  RowMenuButton,
  RowMenuCheckboxItem,
  RowMenuContent,
  RowMenuGroup,
  RowMenuItem,
  RowMenuPortal,
  RowMenuSeparator,
  RowMenuSub,
  RowMenuSubContent,
  RowMenuSubTrigger,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { toast } from "@/components/ui/use-toast"
import { useBuiltinContentPackEnabled } from "@/hooks/use-builtin-content-pack-enabled"
import { useBulkDeleteSelection } from "@/hooks/use-bulk-delete-selection"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useManagedResources } from "@/hooks/use-managed-resources"
import {
  type SkillDirectoryEntry,
  useMoveSkill,
  useSkillDirectoryItems,
  useSkillFolders,
} from "@/hooks/use-skill-folders"
import {
  useSkillTagCatalog,
  useSkillTagMutations,
} from "@/hooks/use-skill-tags"
import { useDeleteSkill, useSkills } from "@/hooks/use-skills"
import { matchesSkillAgentFilter } from "@/lib/skill-catalog-filters"
import { cn, shortTimeAgo } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

type SkillActiveDialog =
  | "folder-create"
  | "folder-rename"
  | "folder-move"
  | "skill-move"
  | "delete"
  | null

function normalizeSkillFolderPath(rawPath: string | null): string {
  if (!rawPath || rawPath === "/") {
    return "/"
  }
  const withLeadingSlash = rawPath.startsWith("/") ? rawPath : `/${rawPath}`
  return withLeadingSlash.endsWith("/")
    ? withLeadingSlash.slice(0, -1)
    : withLeadingSlash
}

function parseSkillsViewMode(value: string | null): SkillsViewMode {
  return value === "list" ? "list" : "folders"
}

function compareSkillItems(
  a: SkillDirectoryEntry,
  b: SkillDirectoryEntry,
  sortBy: SkillsSortValue
): number {
  if (a.type !== b.type) {
    return a.type === "folder" ? -1 : 1
  }
  const direction = sortBy.direction === "asc" ? 1 : -1
  if (sortBy.field === "name") {
    return (
      a.name.localeCompare(b.name, undefined, {
        numeric: true,
        sensitivity: "base",
      }) * direction
    )
  }
  const aTimestamp = Date.parse(a[sortBy.field])
  const bTimestamp = Date.parse(b[sortBy.field])
  if (aTimestamp !== bTimestamp) {
    if (Number.isNaN(aTimestamp) && Number.isNaN(bTimestamp)) return 0
    if (Number.isNaN(aTimestamp)) return 1
    if (Number.isNaN(bTimestamp)) return -1
    return (aTimestamp - bTimestamp) * direction
  }
  return (
    a.name.localeCompare(b.name, undefined, {
      numeric: true,
      sensitivity: "base",
    }) * direction
  )
}

function SkillTagPills({ tags }: { tags: TagRead[] }) {
  if (tags.length === 0) return null
  return (
    <div className="flex min-w-0 items-center gap-1">
      {tags.slice(0, 3).map((tag) => (
        <span
          key={tag.id}
          className={cn(
            "inline-flex h-5 max-w-[110px] items-center truncate rounded-full px-2 text-[10px] font-medium",
            !tag.color && "bg-muted text-muted-foreground"
          )}
          style={
            tag.color
              ? { backgroundColor: `${tag.color}20`, color: tag.color }
              : undefined
          }
        >
          {tag.name}
        </span>
      ))}
      {tags.length > 3 ? (
        <span className="text-[10px] text-muted-foreground">
          +{tags.length - 3}
        </span>
      ) : null}
    </div>
  )
}

function SkillTimestamp({ value }: { value: string }) {
  const date = new Date(value)
  return (
    <span
      className="truncate text-muted-foreground"
      title={date.toLocaleString()}
    >
      {shortTimeAgo(date)}
    </span>
  )
}

/**
 * Dialog for creating a skill folder.
 *
 * @param props Dialog properties.
 * @returns Folder creation dialog.
 */
export function SkillFolderCreateDialog({
  open,
  onOpenChange,
  currentPath,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  currentPath: string
}) {
  const workspaceId = useWorkspaceId()
  const { createFolder, createFolderIsPending } = useSkillFolders(workspaceId, {
    enabled: open,
  })
  const [name, setName] = useState("")

  useEffect(() => {
    if (open) setName("")
  }, [open])

  const handleSubmit = async () => {
    if (!name.trim()) return
    try {
      await createFolder({
        name: name.trim(),
        parent_path: currentPath === "/" ? undefined : currentPath,
      })
      onOpenChange(false)
    } catch {
      // The mutation hook reports failures.
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>Create folder</DialogTitle>
          <DialogDescription>
            Create a new folder to organize your skills.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="py-2">
            <Input
              placeholder="Folder name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") void handleSubmit()
              }}
            />
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            onClick={() => void handleSubmit()}
            disabled={createFolderIsPending || !name.trim()}
          >
            {createFolderIsPending ? <Spinner className="mr-2 size-4" /> : null}
            Create folder
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function SkillFolderRenameDialog({
  open,
  onOpenChange,
  folder,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  folder: SkillFolderDirectoryItem
}) {
  const workspaceId = useWorkspaceId()
  const { updateFolder, updateFolderIsPending } = useSkillFolders(workspaceId, {
    enabled: open,
  })
  const [name, setName] = useState(folder.name)

  useEffect(() => {
    if (open) setName(folder.name)
  }, [folder.name, open])

  const handleSubmit = async () => {
    if (!name.trim()) return
    try {
      await updateFolder({ folderId: folder.id, name: name.trim() })
      onOpenChange(false)
    } catch {
      // The mutation hook reports failures.
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>Rename folder</DialogTitle>
          <DialogDescription>
            Enter a new name for the folder.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="py-2">
            <Input
              value={name}
              onChange={(event) => setName(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") void handleSubmit()
              }}
            />
          </div>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            onClick={() => void handleSubmit()}
            disabled={updateFolderIsPending || !name.trim()}
          >
            {updateFolderIsPending ? <Spinner className="mr-2 size-4" /> : null}
            Rename
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function SkillFolderMoveDialog({
  open,
  onOpenChange,
  folder,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  folder: SkillFolderDirectoryItem
}) {
  const workspaceId = useWorkspaceId()
  const { folders, moveFolder, moveFolderIsPending } = useSkillFolders(
    workspaceId,
    { enabled: open }
  )
  const [destinationPath, setDestinationPath] = useState("/")
  const [selectorOpen, setSelectorOpen] = useState(false)
  const availableFolders = folders?.filter(
    (candidate) =>
      candidate.id !== folder.id &&
      !candidate.path.startsWith(`${folder.path}/`)
  )

  useEffect(() => {
    if (open) setDestinationPath("/")
  }, [folder.id, open])

  const handleMove = async () => {
    try {
      await moveFolder({
        folderId: folder.id,
        newParentPath: destinationPath,
      })
      onOpenChange(false)
    } catch {
      // The mutation hook reports failures.
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>Move folder</DialogTitle>
          <DialogDescription>
            Select a new destination for{" "}
            <span className="font-medium">{folder.name}</span>.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <Popover modal open={selectorOpen} onOpenChange={setSelectorOpen}>
            <PopoverTrigger asChild>
              <Button
                variant="outline"
                role="combobox"
                aria-expanded={selectorOpen}
                className="w-full justify-between"
                disabled={moveFolderIsPending}
              >
                <span className="flex min-w-0 items-center gap-2 truncate">
                  <FolderIcon className="size-4 shrink-0" />
                  {destinationPath === "/" ? ROOT_FOLDER_NAME : destinationPath}
                </span>
              </Button>
            </PopoverTrigger>
            <PopoverContent
              className="w-[--radix-popover-trigger-width] overflow-hidden p-0"
              portal={true}
            >
              <FileTreeCommand
                items={getFileTreeItems(availableFolders)}
                onSelect={(path) => {
                  setDestinationPath(path)
                  setSelectorOpen(false)
                }}
              />
            </PopoverContent>
          </Popover>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            onClick={() => void handleMove()}
            disabled={moveFolderIsPending}
          >
            {moveFolderIsPending ? <Spinner className="mr-2 size-4" /> : null}
            Move
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function SkillMoveDialog({
  open,
  onOpenChange,
  skill,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  skill: SkillDirectoryItem
}) {
  const workspaceId = useWorkspaceId()
  const { folders } = useSkillFolders(workspaceId, { enabled: open })
  const { moveSkill, moveSkillIsPending } = useMoveSkill(workspaceId)
  const [destinationPath, setDestinationPath] = useState("/")
  const [selectorOpen, setSelectorOpen] = useState(false)

  useEffect(() => {
    if (open) setDestinationPath("/")
  }, [open, skill.id])

  const handleMove = async () => {
    try {
      await moveSkill({ skillId: skill.id, folder_path: destinationPath })
      onOpenChange(false)
    } catch {
      // The mutation hook reports failures.
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>Move skill</DialogTitle>
          <DialogDescription>
            Select a folder for{" "}
            <span className="font-medium">{skill.name}</span>.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <Popover modal open={selectorOpen} onOpenChange={setSelectorOpen}>
            <PopoverTrigger asChild>
              <Button
                variant="outline"
                role="combobox"
                aria-expanded={selectorOpen}
                className="w-full justify-between"
                disabled={moveSkillIsPending}
              >
                <span className="flex min-w-0 items-center gap-2 truncate">
                  <FolderIcon className="size-4 shrink-0" />
                  {destinationPath === "/" ? ROOT_FOLDER_NAME : destinationPath}
                </span>
              </Button>
            </PopoverTrigger>
            <PopoverContent
              className="w-[--radix-popover-trigger-width] overflow-hidden p-0"
              portal={true}
            >
              <FileTreeCommand
                items={getFileTreeItems(folders)}
                onSelect={(path) => {
                  setDestinationPath(path)
                  setSelectorOpen(false)
                }}
              />
            </PopoverContent>
          </Popover>
        </DialogBody>
        <DialogFooter>
          <Button
            size="sm"
            onClick={() => void handleMove()}
            disabled={moveSkillIsPending}
          >
            {moveSkillIsPending ? <Spinner className="mr-2 size-4" /> : null}
            Move
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function SkillFolderContextActions({
  item,
  setActiveDialog,
  setSelectedItem,
  canUpdateSkill,
  canDeleteSkill,
}: {
  item: SkillFolderDirectoryItem
  setActiveDialog: (dialog: SkillActiveDialog) => void
  setSelectedItem: (item: SkillDirectoryEntry) => void
  canUpdateSkill: boolean
  canDeleteSkill: boolean
}) {
  const workspaceId = useWorkspaceId()
  const { deleteFolder } = useSkillFolders(workspaceId, { enabled: false })
  return (
    <RowMenuGroup>
      <RowMenuItem
        className="text-xs"
        onSelect={(event) => {
          event.stopPropagation()
          void navigator.clipboard.writeText(item.id)
          toast({ title: "Copied", description: "Folder ID copied" })
        }}
      >
        <Copy className="mr-2 size-3.5" />
        Copy folder ID
      </RowMenuItem>
      {canUpdateSkill ? (
        <>
          <RowMenuItem
            className="text-xs"
            onSelect={(event) => {
              event.stopPropagation()
              setSelectedItem(item)
              setActiveDialog("folder-rename")
            }}
          >
            <Pencil className="mr-2 size-3.5" />
            Rename folder
          </RowMenuItem>
          <RowMenuItem
            className="text-xs"
            onSelect={(event) => {
              event.stopPropagation()
              setSelectedItem(item)
              setActiveDialog("folder-move")
            }}
          >
            <FolderKanban className="mr-2 size-3.5" />
            Move folder
          </RowMenuItem>
        </>
      ) : null}
      {canDeleteSkill ? (
        <>
          <RowMenuSeparator />
          <RowMenuItem
            className="text-xs text-rose-500 focus:text-rose-600"
            onSelect={(event) => {
              event.stopPropagation()
              if (item.num_items === 0) {
                void deleteFolder({ folderId: item.id }).catch(() => {
                  // The mutation hook reports failures.
                })
                return
              }
              setSelectedItem(item)
              setActiveDialog("delete")
            }}
          >
            <Trash2 className="mr-2 size-3.5" />
            Delete
          </RowMenuItem>
        </>
      ) : null}
    </RowMenuGroup>
  )
}

function SkillContextActions({
  item,
  setActiveDialog,
  setSelectedItem,
  availableTags,
  areTagsLoading,
  canUpdateSkill: canUpdateSkillScope,
  canDeleteSkill: canDeleteSkillScope,
}: {
  item: SkillDirectoryItem
  setActiveDialog: (dialog: SkillActiveDialog) => void
  setSelectedItem: (item: SkillDirectoryEntry) => void
  availableTags?: SkillTagRead[]
  areTagsLoading: boolean
  canUpdateSkill: boolean
  canDeleteSkill: boolean
}) {
  const workspaceId = useWorkspaceId()
  const { addSkillTag, removeSkillTag } = useSkillTagMutations(workspaceId)
  // Managed skills cannot be moved, retagged or deleted.
  const { isManaged } = useManagedResources()
  const isLocked = isManaged("skill", item.id)
  const canUpdateSkill = canUpdateSkillScope && !isLocked
  const canDeleteSkill = canDeleteSkillScope && !isLocked

  return (
    <RowMenuGroup>
      <RowMenuItem className="text-xs" asChild>
        <Link
          href={`/workspaces/${workspaceId}/skills/${item.id}`}
          target="_blank"
          rel="noopener noreferrer"
          onClick={(event) => event.stopPropagation()}
        >
          <ExternalLinkIcon className="mr-2 size-3.5" />
          Open in new tab
        </Link>
      </RowMenuItem>
      {canUpdateSkill ? (
        <RowMenuItem
          className="text-xs"
          onSelect={(event) => {
            event.stopPropagation()
            setSelectedItem(item)
            setActiveDialog("skill-move")
          }}
        >
          <FolderKanban className="mr-2 size-3.5" />
          Move to folder
        </RowMenuItem>
      ) : null}
      {canUpdateSkill ? (
        availableTags && availableTags.length > 0 ? (
          <RowMenuSub>
            <RowMenuSubTrigger className="text-xs">
              <TagsIcon className="mr-2 size-3.5" />
              Tags
            </RowMenuSubTrigger>
            <RowMenuPortal>
              <RowMenuSubContent>
                {availableTags.map((tag) => {
                  const hasTag = item.tags.some(
                    (assignedTag) => assignedTag.id === tag.id
                  )
                  return (
                    <RowMenuCheckboxItem
                      key={tag.id}
                      className="text-xs"
                      checked={hasTag}
                      onClick={async (event) => {
                        event.stopPropagation()
                        try {
                          if (hasTag) {
                            await removeSkillTag({
                              skillId: item.id,
                              tagId: tag.id,
                            })
                          } else {
                            await addSkillTag({
                              skillId: item.id,
                              requestBody: { tag_id: tag.id },
                            })
                          }
                        } catch {
                          // The mutation hook reports failures.
                        }
                      }}
                    >
                      <div
                        className="mr-2 flex size-2 rounded-full"
                        style={{ backgroundColor: tag.color || undefined }}
                      />
                      <span>{tag.name}</span>
                    </RowMenuCheckboxItem>
                  )
                })}
              </RowMenuSubContent>
            </RowMenuPortal>
          </RowMenuSub>
        ) : areTagsLoading ? (
          <RowMenuItem className="!bg-transparent text-xs !text-muted-foreground">
            <TagsIcon className="mr-2 size-3.5" />
            Loading tags...
          </RowMenuItem>
        ) : (
          <RowMenuItem className="!bg-transparent text-xs !text-muted-foreground">
            <TagsIcon className="mr-2 size-3.5" />
            No tags available
          </RowMenuItem>
        )
      ) : null}
      <RowMenuItem
        className="text-xs"
        onSelect={(event) => {
          event.stopPropagation()
          void navigator.clipboard.writeText(item.id)
          toast({ title: "Copied", description: "Skill ID copied" })
        }}
      >
        <Copy className="mr-2 size-3.5" />
        Copy skill ID
      </RowMenuItem>
      {canDeleteSkill ? (
        <>
          <RowMenuSeparator />
          <RowMenuItem
            className="text-xs text-rose-500 focus:text-rose-600"
            onSelect={(event) => {
              event.stopPropagation()
              setSelectedItem(item)
              setActiveDialog("delete")
            }}
          >
            <Trash2 className="mr-2 size-3.5" />
            Delete
          </RowMenuItem>
        </>
      ) : null}
    </RowMenuGroup>
  )
}

function SkillCatalogRow({
  item,
  selection,
  onOpenSkill,
  onOpenFolder,
  setSelectedItem,
  setActiveDialog,
  availableTags,
  areTagsLoading,
  canUpdateSkill,
  canDeleteSkill,
  organizationEnabled,
  readinessEnabled,
  gridTemplateColumns,
}: {
  item: SkillDirectoryEntry
  selection?: React.ReactNode
  onOpenSkill: (skillId: string) => void
  onOpenFolder: (path: string) => void
  setSelectedItem: (item: SkillDirectoryEntry) => void
  setActiveDialog: (dialog: SkillActiveDialog) => void
  availableTags?: SkillTagRead[]
  areTagsLoading: boolean
  canUpdateSkill: boolean
  canDeleteSkill: boolean
  organizationEnabled: boolean
  readinessEnabled: boolean
  gridTemplateColumns: string
}) {
  const [contextMenuOpen, setContextMenuOpen] = useState(false)
  const rowClassName = cn(
    "group/row relative grid items-center gap-x-3 border-b border-border/50 px-3 hover:bg-muted/50",
    contextMenuOpen && "bg-muted/70"
  )
  let rowBodySpan = readinessEnabled ? "col-[1/-3]" : "col-[1/-2]"
  if (selection) {
    rowBodySpan = readinessEnabled ? "col-[2/-3]" : "col-[2/-2]"
  }
  const rowMenuClassName =
    "opacity-0 group-hover/row:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100"

  if (item.type === "folder") {
    const itemCountLabel = item.num_skills === 1 ? "skill" : "skills"
    return (
      <RowMenuTarget onOpenChange={setContextMenuOpen}>
        <div
          role="row"
          className={rowClassName}
          style={{ gridTemplateColumns }}
        >
          {selection}
          <button
            type="button"
            onClick={() => onOpenFolder(item.path)}
            className={cn(
              rowBodySpan,
              "grid min-w-0 items-center gap-x-3 bg-transparent py-2 text-left text-xs"
            )}
            style={{ gridTemplateColumns: "subgrid" }}
          >
            <span className="flex min-w-0 items-center gap-2">
              <FolderIcon className="size-4 shrink-0 text-foreground" />
              <span className="truncate">{item.name}</span>
            </span>
            <span className="truncate text-muted-foreground">
              {item.num_skills} {itemCountLabel}
            </span>
            {organizationEnabled ? <span /> : null}
            <SkillTimestamp value={item.created_at} />
            <SkillTimestamp value={item.updated_at} />
          </button>
          {readinessEnabled ? (
            <div role="cell" className="flex justify-end" />
          ) : null}
          <RowMenu onOpenChange={setContextMenuOpen}>
            <RowMenuButton className={rowMenuClassName} />
            <RowMenuContent className="w-48">
              <SkillFolderContextActions
                item={item}
                setActiveDialog={setActiveDialog}
                setSelectedItem={setSelectedItem}
                canUpdateSkill={canUpdateSkill}
                canDeleteSkill={canDeleteSkill}
              />
            </RowMenuContent>
          </RowMenu>
        </div>
      </RowMenuTarget>
    )
  }

  return (
    <RowMenuTarget onOpenChange={setContextMenuOpen}>
      <div role="row" className={rowClassName} style={{ gridTemplateColumns }}>
        {selection}
        <button
          type="button"
          onClick={() => onOpenSkill(item.id)}
          className={cn(
            rowBodySpan,
            "grid min-w-0 items-center gap-x-3 bg-transparent py-2 text-left text-xs"
          )}
          style={{ gridTemplateColumns: "subgrid" }}
        >
          <span className="flex min-w-0 items-center gap-2">
            <Pyramid className="size-4 shrink-0 text-primary" />
            <span className="truncate">{item.name}</span>
            <ManagedResourceStatus
              resourceType="skill"
              id={item.id}
              name={item.slug}
            />
          </span>
          <span className="truncate text-muted-foreground">
            {item.current_version_id ? "Published" : "Unpublished"}
          </span>
          {organizationEnabled ? (
            <span className="min-w-0 overflow-hidden">
              <SkillTagPills tags={item.tags} />
            </span>
          ) : null}
          <SkillTimestamp value={item.created_at} />
          <SkillTimestamp value={item.updated_at} />
        </button>
        {readinessEnabled ? (
          <div role="cell" className="flex justify-end">
            <BuiltinReadinessBadge resourceType="skill" id={item.id} />
          </div>
        ) : null}
        <RowMenu onOpenChange={setContextMenuOpen}>
          <RowMenuButton className={rowMenuClassName} />
          <RowMenuContent className="w-52">
            <SkillContextActions
              item={item}
              setActiveDialog={setActiveDialog}
              setSelectedItem={setSelectedItem}
              availableTags={availableTags}
              areTagsLoading={areTagsLoading}
              canUpdateSkill={canUpdateSkill}
              canDeleteSkill={canDeleteSkill}
            />
          </RowMenuContent>
        </RowMenu>
      </div>
    </RowMenuTarget>
  )
}

function SkillDeleteFolderDialog({
  open,
  onOpenChange,
  folder,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  folder: SkillFolderDirectoryItem
}) {
  return (
    <FolderNotEmptyDialog
      open={open}
      onOpenChange={onOpenChange}
      folderId={folder.id}
      folderName={folder.name}
      numItems={folder.num_items}
      itemNoun="skills and folders"
    />
  )
}

/**
 * Workspace skills dashboard with optional enterprise folder organization.
 *
 * @param props Workspace identifier.
 * @returns The skills catalog.
 */
export function SkillsDashboard({ workspaceId }: { workspaceId: string }) {
  const router = useRouter()
  const searchParams = useSearchParams()
  const canUpdateSkill = useScopeCheck("agent:update") === true
  const canDeleteSkill = useScopeCheck("agent:delete") === true
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  const readinessEnabled = useBuiltinContentPackEnabled()
  const organizationEnabled = hasEntitlement("agent_addons")
  const view = organizationEnabled
    ? parseSkillsViewMode(searchParams?.get("view"))
    : "list"
  const currentPath = normalizeSkillFolderPath(searchParams?.get("path"))
  const buildRoute = useCallback(
    (params: URLSearchParams) => {
      const query = params.toString()
      return query
        ? `/workspaces/${workspaceId}/skills?${query}`
        : `/workspaces/${workspaceId}/skills`
    },
    [workspaceId]
  )
  const replaceParams = useCallback(
    (params: URLSearchParams) => router.replace(buildRoute(params)),
    [buildRoute, router]
  )
  const { filter, agentSkillIds, filterIsLoading, filterError } =
    useSkillAgentFilter({
      workspaceId,
      searchParams,
      replaceParams,
      enabled: !entitlementsLoading,
    })
  // A folder only lists its own children, so an active filter searches the
  // flat catalog to reach skills in nested folders.
  const flatCatalog = view === "list" || filter.active
  const { skills, skillsLoading, skillsError } = useSkills(workspaceId, {
    enabled: flatCatalog,
  })
  const { directoryItems, directoryItemsIsLoading, directoryItemsError } =
    useSkillDirectoryItems(currentPath, workspaceId, {
      enabled: organizationEnabled && !flatCatalog,
    })
  const { skillTags, skillTagsIsLoading } = useSkillTagCatalog(workspaceId, {
    enabled: organizationEnabled,
  })
  const { deleteSkill, deleteSkillPending } = useDeleteSkill(workspaceId)
  const { isManaged, isLoading: managedLoading } = useManagedResources()

  const [searchQuery, setSearchQuery] = useState("")
  const [sortBy, setSortBy] = useState<SkillsSortValue>(DEFAULT_SKILL_SORT)
  const [limit, setLimit] = useState(20)
  const [page, setPage] = useState(0)
  const [activeDialog, setActiveDialog] = useState<SkillActiveDialog>(null)
  const [selectedItem, setSelectedItem] = useState<SkillDirectoryEntry | null>(
    null
  )
  const [skillToDelete, setSkillToDelete] = useState<SkillReadMinimal | null>(
    null
  )

  const handleViewChange = useCallback(
    (nextView: SkillsViewMode) => {
      const params = new URLSearchParams(searchParams?.toString() ?? "")
      params.set("view", nextView)
      if (nextView === "list") {
        params.delete("path")
      } else if (!params.has("path")) {
        params.set("path", "/")
      }
      replaceParams(params)
    },
    [replaceParams, searchParams]
  )

  const handleOpenFolder = useCallback(
    (path: string) => {
      const params = new URLSearchParams(searchParams?.toString() ?? "")
      params.set("view", "folders")
      params.set("path", normalizeSkillFolderPath(path))
      router.push(buildRoute(params))
    },
    [buildRoute, router, searchParams]
  )

  const handleOpenSkill = useCallback(
    (skillId: string) => {
      router.push(`/workspaces/${workspaceId}/skills/${skillId}`)
    },
    [router, workspaceId]
  )

  const normalizedSearch = searchQuery.trim().toLowerCase()
  const matchesSearch = useCallback(
    (item: SkillDirectoryEntry) => {
      if (!normalizedSearch) return true
      const searchable =
        item.type === "folder"
          ? `${item.name} ${item.path}`
          : `${item.name} ${item.slug} ${item.id} ${item.description ?? ""}`
      return searchable.toLowerCase().includes(normalizedSearch)
    },
    [normalizedSearch]
  )
  const matchesQuery = useCallback(
    (item: SkillDirectoryEntry) =>
      matchesSearch(item) &&
      matchesSkillAgentFilter(item, agentSkillIds, filter.mode),
    [agentSkillIds, filter.mode, matchesSearch]
  )

  const sortedDirectoryItems = useMemo(
    () =>
      [...(directoryItems ?? [])]
        .filter(matchesQuery)
        .sort((a, b) => compareSkillItems(a, b, sortBy)),
    [directoryItems, matchesQuery, sortBy]
  )
  const sortedListItems = useMemo(() => {
    const items: SkillDirectoryEntry[] = (skills ?? []).map((skill) => ({
      type: "skill",
      id: skill.id,
      name: skill.name,
      slug: skill.slug,
      description: skill.description ?? null,
      current_version_id: skill.current_version_id ?? null,
      folder_id: skill.folder_id ?? null,
      tags: skill.tags ?? [],
      created_at: skill.created_at,
      updated_at: skill.updated_at,
    }))
    return items
      .filter(matchesQuery)
      .sort((a, b) => compareSkillItems(a, b, sortBy))
  }, [matchesQuery, skills, sortBy])

  const totalCount = flatCatalog
    ? sortedListItems.length
    : sortedDirectoryItems.length
  const skillCount = flatCatalog
    ? sortedListItems.length
    : sortedDirectoryItems.reduce(
        (total, item) => total + (item.type === "folder" ? item.num_skills : 1),
        0
      )
  const maxPage = flatCatalog
    ? Math.max(Math.ceil(totalCount / limit) - 1, 0)
    : 0
  const safePage = Math.min(page, maxPage)
  const visibleItems = flatCatalog
    ? sortedListItems.slice(safePage * limit, safePage * limit + limit)
    : sortedDirectoryItems
  const isLoading =
    entitlementsLoading ||
    filterIsLoading ||
    (flatCatalog ? skillsLoading : directoryItemsIsLoading)
  const error = (flatCatalog ? skillsError : directoryItemsError) ?? filterError
  const agentFilterKey = filter.agentIds.join(",")
  useEffect(() => {
    setPage(0)
  }, [agentFilterKey, limit, searchQuery, sortBy, view])

  useEffect(() => {
    if (!selectedItem || selectedItem.type !== "skill") return
    if (activeDialog !== "delete") return
    setSkillToDelete({
      id: selectedItem.id,
      workspace_id: workspaceId,
      name: selectedItem.name,
      slug: selectedItem.slug,
      description: selectedItem.description,
      current_version_id: selectedItem.current_version_id,
      folder_id: selectedItem.folder_id,
      tags: selectedItem.tags,
      created_at: selectedItem.created_at,
      updated_at: selectedItem.updated_at,
    })
  }, [activeDialog, selectedItem, workspaceId])

  const handleConfirmDeleteSkill = async () => {
    if (!skillToDelete) return
    try {
      await deleteSkill({ skillId: skillToDelete.id })
      setSkillToDelete(null)
      setSelectedItem(null)
      setActiveDialog(null)
    } catch {
      // The mutation hook reports failures.
    }
  }

  const handleDeleteDialogChange = (open: boolean) => {
    if (!open) {
      setSkillToDelete(null)
      setSelectedItem(null)
      setActiveDialog(null)
    }
  }

  const bulk = useBulkDeleteSelection({
    noun: "skill",
    eligibleIds:
      canDeleteSkill && !managedLoading
        ? visibleItems.flatMap((item) =>
            item.type === "skill" && !isManaged("skill", item.id)
              ? [item.id]
              : []
          )
        : [],
    remove: (skillId) => deleteSkill({ skillId }),
  })
  const gridTemplateColumns = [
    ...(bulk.toolbar ? ["1.75rem"] : []),
    "minmax(0,2fr) minmax(0,7rem)",
    ...(organizationEnabled ? ["minmax(0,1fr)"] : []),
    "minmax(0,5rem) minmax(0,5rem)",
    ...(readinessEnabled ? ["3.5rem"] : []),
    "1.75rem",
  ].join(" ")

  return (
    <div className="flex size-full flex-col overflow-hidden">
      <SkillsHeader
        selection={bulk.toolbar}
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        sortBy={sortBy}
        onSortByChange={setSortBy}
        agentFilter={filter}
        view={view}
        onViewChange={handleViewChange}
        viewSwitchEnabled={organizationEnabled}
        totalCount={skillCount}
        countLabel={skillCount === 1 ? "skill" : "skills"}
        limit={limit}
        onLimitChange={setLimit}
        hasPreviousPage={safePage > 0}
        hasNextPage={safePage < maxPage}
        onPreviousPage={() => setPage((current) => Math.max(0, current - 1))}
        onNextPage={() => setPage((current) => Math.min(maxPage, current + 1))}
        isPaginationLoading={isLoading}
      />
      {bulk.dialog}
      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <div className="flex h-full items-center justify-center">
            <CenteredSpinner />
          </div>
        ) : error ? (
          <div className="flex h-full items-center justify-center px-6">
            <span className="text-sm text-destructive">
              Failed to load skills.
            </span>
          </div>
        ) : visibleItems.length === 0 ? (
          <div className="flex h-full p-6">
            <Empty>
              <EmptyHeader>
                <EmptyMedia variant="icon">
                  <Pyramid className="size-5 text-muted-foreground/60" />
                </EmptyMedia>
                <EmptyTitle>
                  {searchQuery.trim() || filter.active
                    ? "No skills found"
                    : "No skills yet"}
                </EmptyTitle>
                <EmptyDescription>
                  {searchQuery.trim() || filter.active
                    ? "No skills found matching your criteria."
                    : "Create a skill to give agents reusable instructions and files."}
                </EmptyDescription>
              </EmptyHeader>
            </Empty>
          </div>
        ) : (
          <div role="table" aria-label="Skills">
            <div
              role="row"
              className="sticky top-0 z-10 grid h-9 items-center gap-x-3 border-b bg-background px-3 text-xs font-medium text-muted-foreground"
              style={{ gridTemplateColumns }}
            >
              {bulk.toolbar && (
                <div role="columnheader" aria-label="Selection" />
              )}
              <div role="columnheader" className="truncate">
                Name
              </div>
              <div role="columnheader" className="truncate">
                Status
              </div>
              {organizationEnabled ? <div role="columnheader">Tags</div> : null}
              <div role="columnheader" className="truncate">
                Created
              </div>
              <div role="columnheader" className="truncate">
                Updated
              </div>
              {readinessEnabled && (
                <div role="columnheader" aria-label="Readiness" />
              )}
              <div role="columnheader" aria-label="Actions" />
            </div>
            {visibleItems.map((item) => (
              <SkillCatalogRow
                key={`${item.type}-${item.id}`}
                item={item}
                selection={bulk.rowCheckbox(
                  item.type === "skill" ? item.id : null,
                  item.name
                )}
                onOpenSkill={handleOpenSkill}
                onOpenFolder={handleOpenFolder}
                setSelectedItem={setSelectedItem}
                setActiveDialog={setActiveDialog}
                availableTags={skillTags}
                areTagsLoading={skillTagsIsLoading}
                canUpdateSkill={canUpdateSkill}
                canDeleteSkill={canDeleteSkill}
                organizationEnabled={organizationEnabled}
                readinessEnabled={readinessEnabled}
                gridTemplateColumns={gridTemplateColumns}
              />
            ))}
          </div>
        )}
      </div>

      {organizationEnabled ? (
        <>
          <SkillFolderCreateDialog
            open={activeDialog === "folder-create"}
            onOpenChange={(open) =>
              setActiveDialog(open ? "folder-create" : null)
            }
            currentPath={currentPath}
          />
          {selectedItem?.type === "folder" ? (
            <>
              <SkillFolderRenameDialog
                open={activeDialog === "folder-rename"}
                onOpenChange={(open) =>
                  setActiveDialog(open ? "folder-rename" : null)
                }
                folder={selectedItem}
              />
              <SkillFolderMoveDialog
                open={activeDialog === "folder-move"}
                onOpenChange={(open) =>
                  setActiveDialog(open ? "folder-move" : null)
                }
                folder={selectedItem}
              />
              <SkillDeleteFolderDialog
                open={activeDialog === "delete"}
                onOpenChange={handleDeleteDialogChange}
                folder={selectedItem}
              />
            </>
          ) : null}
          {selectedItem?.type === "skill" ? (
            <SkillMoveDialog
              open={activeDialog === "skill-move"}
              onOpenChange={(open) =>
                setActiveDialog(open ? "skill-move" : null)
              }
              skill={selectedItem}
            />
          ) : null}
        </>
      ) : null}
      <DeleteSkillDialog
        open={activeDialog === "delete" && skillToDelete !== null}
        onOpenChange={handleDeleteDialogChange}
        skill={skillToDelete}
        pending={deleteSkillPending}
        onConfirm={handleConfirmDeleteSkill}
      />
    </div>
  )
}
