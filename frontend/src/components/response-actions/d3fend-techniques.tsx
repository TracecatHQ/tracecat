"use client"

import { PlusIcon, XIcon } from "lucide-react"
import { useMemo, useState } from "react"
import type { D3FENDTactic, D3FENDTechniqueRead } from "@/client"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { CheckIndicator } from "@/components/ui/check-indicator"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"

/** D3FEND tactics in matrix order. */
export const D3FEND_TACTICS: D3FENDTactic[] = [
  "Model",
  "Harden",
  "Detect",
  "Isolate",
  "Deceive",
  "Evict",
  "Restore",
]

const MAX_ROW_BADGES = 2
const badgeClassName = "h-5 px-2 font-mono text-[10px] font-normal"

function techniqueLabel(technique: D3FENDTechniqueRead): string {
  if (!technique.name) {
    return `${technique.id} (not in this version's catalog)`
  }
  return `${technique.name} · ${technique.tactic}`
}

/** Depth of each technique in the D3FEND tree, for indenting the picker. */
function techniqueDepths(techniques: D3FENDTechniqueRead[]) {
  const parents = new Map(techniques.map((t) => [t.id, t.parent_id]))
  const depths = new Map<string, number>()
  for (const technique of techniques) {
    let depth = 0
    let parent = technique.parent_id
    while (parent) {
      depth += 1
      parent = parents.get(parent)
    }
    depths.set(technique.id, depth)
  }
  return depths
}

/** Props for {@link D3fendTechniqueBadges}. */
export interface D3fendTechniqueBadgesProps {
  techniques: D3FENDTechniqueRead[]
}

/** Compact D3FEND technique IDs for a response action row, names on hover. */
export function D3fendTechniqueBadges({
  techniques,
}: D3fendTechniqueBadgesProps) {
  if (techniques.length === 0) {
    return null
  }
  const shown = techniques.slice(0, MAX_ROW_BADGES)
  const hidden = techniques.slice(MAX_ROW_BADGES)
  return (
    <>
      {shown.map((technique) => (
        <Tooltip key={technique.id}>
          <TooltipTrigger asChild>
            <Badge variant="outline" className={badgeClassName}>
              {technique.id}
            </Badge>
          </TooltipTrigger>
          <TooltipContent>{techniqueLabel(technique)}</TooltipContent>
        </Tooltip>
      ))}
      {hidden.length > 0 ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <Badge variant="outline" className={badgeClassName}>
              +{hidden.length}
            </Badge>
          </TooltipTrigger>
          <TooltipContent>
            {hidden.map((technique) => (
              <div key={technique.id}>
                {technique.id}: {techniqueLabel(technique)}
              </div>
            ))}
          </TooltipContent>
        </Tooltip>
      ) : null}
    </>
  )
}

/** Props for {@link D3fendTechniquePicker}. */
export interface D3fendTechniquePickerProps {
  /** Selected technique IDs. */
  value: string[]
  onChange: (value: string[]) => void
  /** Catalog techniques in matrix order. */
  techniques: D3FENDTechniqueRead[]
  /** Read models of the saved techniques, to label IDs missing from the catalog. */
  saved?: D3FENDTechniqueRead[]
  disabled?: boolean
}

/** Pick MITRE D3FEND techniques, grouped by tactic and indented by hierarchy. */
export function D3fendTechniquePicker({
  value,
  onChange,
  techniques,
  saved = [],
  disabled,
}: D3fendTechniquePickerProps) {
  const [open, setOpen] = useState(false)
  const depths = useMemo(() => techniqueDepths(techniques), [techniques])
  const byId = useMemo(() => {
    const map = new Map(saved.map((t) => [t.id, t]))
    for (const technique of techniques) {
      map.set(technique.id, technique)
    }
    return map
  }, [techniques, saved])
  const selected = new Set(value)

  function toggle(id: string) {
    const next = new Set(value)
    if (next.has(id)) {
      next.delete(id)
    } else {
      next.add(id)
    }
    onChange([...next].sort())
  }

  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {value.map((id) => {
        const technique = byId.get(id) ?? { id }
        return (
          <Badge
            key={id}
            variant="secondary"
            className="h-6 gap-1 pl-2 pr-1 text-xs font-normal"
          >
            <span className="font-mono text-[11px]">{id}</span>
            <span className="text-muted-foreground">
              {technique.name ?? "Unknown"}
            </span>
            <button
              type="button"
              aria-label={`Remove ${id}`}
              className="rounded-sm p-0.5 hover:bg-muted"
              disabled={disabled}
              onClick={() => toggle(id)}
            >
              <XIcon className="size-3" />
            </button>
          </Badge>
        )
      })}
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-6 gap-1 px-2 text-xs"
            disabled={disabled}
          >
            <PlusIcon className="size-3" />
            Add technique
          </Button>
        </PopoverTrigger>
        <PopoverContent
          className="w-[360px] p-0"
          align="start"
          portal
          // The portal sits outside the dialog's scroll lock, which cancels
          // wheel and touch scrolling that reaches the document
          onWheel={(event) => event.stopPropagation()}
          onTouchMove={(event) => event.stopPropagation()}
        >
          <Command>
            <CommandInput
              placeholder="Search D3FEND techniques..."
              className="text-xs"
            />
            <CommandList className="max-h-72">
              <CommandEmpty>No techniques found.</CommandEmpty>
              {D3FEND_TACTICS.map((tactic) => {
                const inTactic = techniques.filter((t) => t.tactic === tactic)
                if (inTactic.length === 0) {
                  return null
                }
                return (
                  <CommandGroup key={tactic} heading={tactic}>
                    {inTactic.map((technique) => {
                      const checked = selected.has(technique.id)
                      return (
                        <CommandItem
                          key={technique.id}
                          value={`${technique.id} ${technique.name}`}
                          className="group text-xs"
                          onSelect={() => toggle(technique.id)}
                        >
                          <CheckIndicator checked={checked} />
                          <span
                            className="truncate"
                            style={{
                              paddingLeft: `${(depths.get(technique.id) ?? 0) * 12}px`,
                            }}
                          >
                            {technique.name}
                          </span>
                          <span className="ml-auto font-mono text-[10px] text-muted-foreground">
                            {technique.id}
                          </span>
                          {checked && (
                            <span className="sr-only">{", selected"}</span>
                          )}
                        </CommandItem>
                      )
                    })}
                  </CommandGroup>
                )
              })}
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
    </div>
  )
}
