"use client"

import { Command as CommandPrimitive } from "cmdk"
import {
  BotIcon,
  CheckIcon,
  ChevronDownIcon,
  SearchIcon,
  TagIcon,
} from "lucide-react"
import { useRef, useState } from "react"
import type { GitCommitInfo } from "@/client"
import { Badge } from "@/components/ui/badge"
import {
  Command,
  CommandEmpty,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog"
import { Kbd } from "@/components/ui/kbd"
import { Skeleton } from "@/components/ui/skeleton"
import { getRelativeTime } from "@/lib/event-history"
import { cn } from "@/lib/utils"

interface GitSyncCommitPickerProps {
  commits: GitCommitInfo[] | undefined
  commitSha: string | undefined
  isLoading: boolean
  hasError: boolean
  disabled?: boolean
  className?: string
  onSelectCommit: (sha: string) => void
}

/**
 * Select-style commit field for the pull source. Its dialog searches commits
 * by message, author, or SHA and shows who made each one.
 */
export function GitSyncCommitPicker({
  commits,
  commitSha,
  isLoading,
  hasError,
  disabled = false,
  className,
  onSelectCommit,
}: GitSyncCommitPickerProps) {
  const [open, setOpen] = useState(false)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const searchRef = useRef<HTMLInputElement>(null)

  if (isLoading) {
    return <Skeleton className={cn("h-8 w-full rounded-md", className)} />
  }
  if (hasError) {
    return (
      <p className="flex h-8 items-center text-xs text-destructive">
        Could not load commits.
      </p>
    )
  }
  // A selected commit stays visible even if a refresh empties the list.
  if (!commits?.length && !commitSha) {
    return (
      <p className="flex h-8 items-center text-xs text-muted-foreground">
        No commits yet.
      </p>
    )
  }

  const list = commits ?? []
  const selectedIndex = list.findIndex((commit) => commit.sha === commitSha)
  const selected = list[selectedIndex]
  // A refresh can push the chosen commit out of the list; keep it visible.
  const missingSha = selected ? undefined : commitSha?.substring(0, 7)
  const fallback = missingSha ? (
    <>
      <span className="shrink-0 font-mono text-xs font-medium">
        {missingSha}
      </span>
      <span className="min-w-0 truncate text-muted-foreground">
        Not in recent commits
      </span>
    </>
  ) : (
    <span className="text-muted-foreground">Pick a commit</span>
  )
  let ariaLabel = "Commit"
  if (selected) {
    ariaLabel = `Commit ${selected.sha.substring(0, 7)}: ${getCommitTitle(selected)}`
  } else if (missingSha) {
    ariaLabel = `Commit ${missingSha}`
  }

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="dialog"
        aria-label={ariaLabel}
        disabled={disabled}
        onClick={() => setOpen(true)}
        className={cn(
          "flex h-8 w-full min-w-0 items-center gap-2 rounded-md border bg-background px-2.5 text-left text-xs text-foreground hover:bg-accent/40 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50",
          className
        )}
      >
        {selected ? (
          <>
            <span className="shrink-0 font-mono text-xs font-medium">
              {selected.sha.substring(0, 7)}
            </span>
            <span className="min-w-0 truncate">{getCommitTitle(selected)}</span>
            {selected.date && (
              <span className="shrink-0 text-xs text-muted-foreground">
                · {getRelativeTime(new Date(selected.date))}
              </span>
            )}
            {selectedIndex === 0 && <LatestTag />}
          </>
        ) : (
          fallback
        )}
        <ChevronDownIcon className="ml-auto size-3.5 shrink-0 text-muted-foreground" />
      </button>
      <DialogContent
        size="lg"
        className="flex max-w-2xl flex-col gap-0 overflow-hidden p-0 shadow-none"
        onOpenAutoFocus={(event) => {
          event.preventDefault()
          searchRef.current?.focus()
        }}
        onCloseAutoFocus={(event) => {
          event.preventDefault()
          triggerRef.current?.focus()
        }}
      >
        <DialogTitle className="sr-only">Pick a commit</DialogTitle>
        <DialogDescription className="sr-only">
          Choose the commit to pull from.
        </DialogDescription>
        <Command
          label="Search commits"
          className="h-auto min-h-0 flex-1 rounded-none bg-background"
        >
          <div className="flex h-12 shrink-0 items-center gap-3 border-b px-4 pr-12">
            <SearchIcon className="size-4 text-muted-foreground" />
            <CommandPrimitive.Input
              ref={searchRef}
              placeholder="Search by message, author, or SHA"
              aria-label="Search commits"
              className="h-9 min-w-0 flex-1 border-0 bg-transparent text-sm shadow-none outline-none focus-visible:ring-0"
            />
          </div>
          <CommandList className="min-h-0 max-h-none flex-1 overflow-y-auto">
            <CommandEmpty className="py-4 text-center text-xs text-muted-foreground">
              No matching commits
            </CommandEmpty>
            {list.map((commit, index) => (
              <CommandItem
                key={commit.sha}
                value={commit.sha}
                keywords={[
                  commit.sha.substring(0, 7),
                  commit.message,
                  commit.author,
                  ...(commit.tags ?? []),
                ]}
                onSelect={() => {
                  onSelectCommit(commit.sha)
                  setOpen(false)
                }}
                className="items-start gap-2.5 px-4 py-2.5"
              >
                <AuthorAvatar author={commit.author} />
                <CommitRow commit={commit} isLatest={index === 0} />
                <CheckIcon
                  className={cn(
                    "mt-0.5 size-3.5 shrink-0",
                    commit.sha === commitSha ? "opacity-100" : "opacity-0"
                  )}
                />
              </CommandItem>
            ))}
          </CommandList>
        </Command>
        <div className="flex h-12 shrink-0 items-center gap-2 border-t px-4 text-xs text-muted-foreground">
          <span>{list.length} recent commits</span>
          <div className="ml-auto flex items-center gap-2 text-muted-foreground">
            <Kbd>↑↓</Kbd> Move <Kbd>↵</Kbd> Select
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}

function CommitRow({
  commit,
  isLatest,
}: {
  commit: GitCommitInfo
  isLatest: boolean
}) {
  return (
    <span className="flex min-w-0 flex-1 flex-col gap-0.5">
      <span className="flex min-w-0 items-center gap-2">
        <span className="min-w-0 truncate text-[13px] font-medium">
          {getCommitTitle(commit)}
        </span>
        {isLatest && <LatestTag />}
      </span>
      <span className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-muted-foreground">
        <span className="font-mono">{commit.sha.substring(0, 7)}</span>
        <span>·</span>
        <span className="truncate">{commit.author || "Unknown author"}</span>
        {commit.date && (
          <>
            <span>·</span>
            <span title={new Date(commit.date).toLocaleString()}>
              {getRelativeTime(new Date(commit.date))}
            </span>
          </>
        )}
        {commit.tags?.map((tag) => (
          <span key={tag} className="flex items-center gap-0.5">
            <TagIcon className="size-3" />
            {tag}
          </span>
        ))}
      </span>
    </span>
  )
}

function AuthorAvatar({ author }: { author: string }) {
  return (
    <span
      aria-hidden
      className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-full bg-muted text-[10px] font-medium text-muted-foreground"
    >
      {isBotAuthor(author) ? (
        <BotIcon className="size-3.5" />
      ) : (
        getAuthorInitials(author)
      )}
    </span>
  )
}

function LatestTag() {
  return (
    <Badge
      variant="secondary"
      className="h-4 shrink-0 rounded px-1.5 text-[11px] font-medium"
    >
      latest
    </Badge>
  )
}

function getCommitTitle(commit: GitCommitInfo): string {
  return commit.message.split("\n")[0]
}

/** Service accounts commit as "name[bot]". */
function isBotAuthor(author: string): boolean {
  return author.toLowerCase().includes("[bot]")
}

function getAuthorInitials(author: string): string {
  const parts = author
    .replace(/\[bot\]/gi, "")
    .replace(/[-_]+/g, " ")
    .trim()
    .split(/\s+/)
    .filter(Boolean)
  if (parts.length === 0) {
    return "?"
  }
  if (parts.length === 1) {
    return parts[0].slice(0, 2).toUpperCase()
  }
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase()
}
