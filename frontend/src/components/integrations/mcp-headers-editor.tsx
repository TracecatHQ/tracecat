"use client"

import { Plus, Trash2, Undo2 } from "lucide-react"
import { useState } from "react"
import type {
  McpHeaderDraft,
  McpHeaderDraftRow,
} from "@/components/integrations/mcp-header-draft"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"

let nextRowId = 0

function newDraftRow(): McpHeaderDraftRow {
  nextRowId += 1
  return { id: `new-header-${nextRowId}`, name: "", value: "" }
}

/** A masked input for a new header value; the stored value is never loaded. */
function HeaderValueInput({
  label,
  value,
  onChange,
  autoFocus = false,
}: {
  label: string
  value: string
  onChange: (value: string) => void
  autoFocus?: boolean
}) {
  return (
    <Input
      aria-label={label}
      type="password"
      autoComplete="new-password"
      autoFocus={autoFocus}
      spellCheck={false}
      placeholder="New value"
      value={value}
      onChange={(event) => onChange(event.target.value)}
      className="min-w-0 flex-1 font-mono"
    />
  )
}

/**
 * Edit the stored HTTP headers of an MCP integration without reading them.
 *
 * Stored values never reach the browser: each stored header shows its name
 * and a saved marker, and is kept as is unless the user replaces or removes
 * it. Only those changes, plus any new headers, are recorded in the draft.
 */
export function McpHeadersEditor({
  storedNames,
  draft,
  onChange,
  disabled = false,
  hideUntouchedStored = false,
}: {
  /** Names of the headers currently stored on the integration. */
  storedNames: string[]
  draft: McpHeaderDraft
  onChange: (draft: McpHeaderDraft) => void
  disabled?: boolean
  /** Hide untouched and removed stored rows, keeping replaced and added rows. */
  hideUntouchedStored?: boolean
}) {
  const [focusedReplace, setFocusedReplace] = useState<string | null>(null)
  const visibleStoredNames = hideUntouchedStored
    ? storedNames.filter((name) => Object.hasOwn(draft.replaced, name))
    : storedNames
  const hasRows = visibleStoredNames.length > 0 || draft.added.length > 0

  function startReplace(name: string) {
    setFocusedReplace(name)
    onChange({ ...draft, replaced: { ...draft.replaced, [name]: "" } })
  }

  function setReplacement(name: string, value: string) {
    onChange({ ...draft, replaced: { ...draft.replaced, [name]: value } })
  }

  function cancelReplace(name: string) {
    if (focusedReplace === name) {
      setFocusedReplace(null)
    }
    const { [name]: _dropped, ...replaced } = draft.replaced
    onChange({ ...draft, replaced })
  }

  function removeStored(name: string) {
    if (focusedReplace === name) {
      setFocusedReplace(null)
    }
    const { [name]: _dropped, ...replaced } = draft.replaced
    onChange({ ...draft, replaced, removed: [...draft.removed, name] })
  }

  function restoreStored(name: string) {
    onChange({
      ...draft,
      removed: draft.removed.filter((removed) => removed !== name),
    })
  }

  function updateAdded(id: string, patch: Partial<McpHeaderDraftRow>) {
    onChange({
      ...draft,
      added: draft.added.map((row) =>
        row.id === id ? { ...row, ...patch } : row
      ),
    })
  }

  function renderStoredRow(name: string) {
    if (draft.removed.includes(name)) {
      return (
        <li key={name} className="flex h-14 items-center gap-3 px-3">
          <span className="min-w-0 flex-1 truncate font-mono text-xs text-muted-foreground line-through">
            {name}
          </span>
          <span className="shrink-0 text-xs text-muted-foreground">
            Removed on save
          </span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={disabled}
            onClick={() => restoreStored(name)}
            className="h-7 shrink-0 px-2 text-xs"
          >
            <Undo2 className="mr-1.5 size-3.5" />
            Undo
          </Button>
        </li>
      )
    }
    if (Object.hasOwn(draft.replaced, name)) {
      return (
        <li key={name} className="flex h-14 items-center gap-3 px-3">
          <span className="w-2/5 shrink-0 truncate font-mono text-xs">
            {name}
          </span>
          <HeaderValueInput
            label={`New value for ${name}`}
            value={draft.replaced[name]}
            onChange={(value) => setReplacement(name, value)}
            autoFocus={focusedReplace === name}
          />
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => cancelReplace(name)}
            className="h-7 shrink-0 px-2 text-xs"
          >
            {hideUntouchedStored ? "Remove" : "Cancel"}
          </Button>
        </li>
      )
    }
    return (
      <li key={name} className="flex h-14 items-center gap-3 px-3">
        <span className="min-w-0 flex-1 truncate font-mono text-xs">
          {name}
        </span>
        <span className="shrink-0 text-xs text-muted-foreground">
          <span aria-hidden className="mr-2 tracking-widest">
            ••••••••
          </span>
          Saved
        </span>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={disabled}
          onClick={() => startReplace(name)}
          className="h-7 shrink-0 px-2 text-xs"
        >
          Replace
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          disabled={disabled}
          aria-label={`Remove ${name}`}
          onClick={() => removeStored(name)}
          className="size-7 shrink-0 text-muted-foreground"
        >
          <Trash2 className="size-3.5" />
        </Button>
      </li>
    )
  }

  return (
    <div className="space-y-2">
      {hasRows ? (
        <ul className="divide-y rounded-md border">
          {visibleStoredNames.map(renderStoredRow)}
          {draft.added.map((row) => (
            <li key={row.id} className="flex h-14 items-center gap-3 px-3">
              <Input
                aria-label="Header name"
                autoComplete="off"
                spellCheck={false}
                placeholder="Header name"
                value={row.name}
                onChange={(event) =>
                  updateAdded(row.id, { name: event.target.value })
                }
                className="w-2/5 shrink-0 font-mono"
              />
              <HeaderValueInput
                label="Header value"
                value={row.value}
                onChange={(value) => updateAdded(row.id, { value })}
              />
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label="Remove new header"
                onClick={() =>
                  onChange({
                    ...draft,
                    added: draft.added.filter((added) => added.id !== row.id),
                  })
                }
                className="size-7 shrink-0 text-muted-foreground"
              >
                <Trash2 className="size-3.5" />
              </Button>
            </li>
          ))}
        </ul>
      ) : (
        <p className="rounded-md border px-3 py-3 text-xs text-muted-foreground">
          No headers saved.
        </p>
      )}
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={disabled}
        onClick={() =>
          onChange({ ...draft, added: [...draft.added, newDraftRow()] })
        }
      >
        <Plus className="mr-1.5 size-3.5" />
        Add header
      </Button>
    </div>
  )
}
