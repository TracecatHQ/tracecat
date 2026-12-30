"use client"

import type { MitreTactic } from "@/client"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useMitreCatalog } from "@/hooks/use-hypothesis-cards"
import { useWorkspaceId } from "@/providers/workspace-id"

const NONE = "__NONE__"

/** A MITRE ATT&CK tactic and parent technique pair. */
export interface MitreSelection {
  tactic: MitreTactic | null
  technique: string | null
}

/** Props for {@link MitreFields}. */
export interface MitreFieldsProps extends MitreSelection {
  onChange: (selection: MitreSelection) => void
  disabled?: boolean
}

/**
 * Tactic and technique selects backed by the server's bundled MITRE ATT&CK
 * catalog. The technique list narrows to the chosen tactic, and changing the
 * tactic clears a technique that does not belong to it.
 */
export function MitreFields({
  tactic,
  technique,
  onChange,
  disabled,
}: MitreFieldsProps) {
  const workspaceId = useWorkspaceId()
  const { mitreCatalog, mitreCatalogIsLoading } = useMitreCatalog(workspaceId)
  const tactics = mitreCatalog?.tactics ?? []
  const techniques = (mitreCatalog?.techniques ?? []).filter(
    (item) => tactic === null || item.tactics.includes(tactic)
  )

  function handleTacticChange(value: string) {
    const next = tactics.find((item) => item.key === value)?.key ?? null
    const keepsTechnique =
      technique !== null &&
      (next === null ||
        mitreCatalog?.techniques.some(
          (item) => item.id === technique && item.tactics.includes(next)
        ))
    onChange({ tactic: next, technique: keepsTechnique ? technique : null })
  }

  return (
    <div className="grid grid-cols-2 gap-3">
      <div className="flex min-w-0 flex-col gap-1.5">
        <Label className="text-xs">Tactic</Label>
        <Select
          value={tactic ?? NONE}
          disabled={disabled || mitreCatalogIsLoading}
          onValueChange={handleTacticChange}
        >
          <SelectTrigger aria-label="Tactic" className="h-8">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={NONE}>No tactic</SelectItem>
            {tactics.map((item) => (
              <SelectItem key={item.key} value={item.key}>
                {item.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <div className="flex min-w-0 flex-col gap-1.5">
        <Label className="text-xs">Technique</Label>
        <Select
          value={technique ?? NONE}
          disabled={disabled || mitreCatalogIsLoading}
          onValueChange={(value) =>
            onChange({ tactic, technique: value === NONE ? null : value })
          }
        >
          <SelectTrigger aria-label="Technique" className="h-8">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={NONE}>No technique</SelectItem>
            {techniques.map((item) => (
              <SelectItem key={item.id} value={item.id}>
                {item.id} {item.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    </div>
  )
}
