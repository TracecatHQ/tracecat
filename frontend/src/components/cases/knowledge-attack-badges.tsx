"use client"

import type { MitreTechniqueRead } from "@/client"
import { Badge } from "@/components/ui/badge"
import { useMitreCatalog } from "@/hooks/use-case-triage"
import { useWorkspaceId } from "@/providers/workspace-id"

/** The name of a technique; the catalog names a sub-technique by its parent. */
function techniqueName(
  id: string,
  techniques: readonly MitreTechniqueRead[]
): string | undefined {
  const parentId = id.split(".")[0]
  return techniques.find((item) => item.id === parentId)?.name
}

/** Props for {@link KnowledgeAttackBadges}. */
export interface KnowledgeAttackBadgesProps {
  /** ATT&CK technique and sub-technique IDs. */
  ids: readonly string[]
  /** How many to show before counting the rest. Defaults to all. */
  max?: number
  /** Write the technique's name beside its ID rather than on hover. */
  showNames?: boolean
}

/** ATT&CK techniques as chips. */
export function KnowledgeAttackBadges({
  ids,
  max = ids.length,
  showNames = false,
}: KnowledgeAttackBadgesProps) {
  const workspaceId = useWorkspaceId()
  const { mitreCatalog } = useMitreCatalog(workspaceId, ids.length > 0)
  const techniques = mitreCatalog?.techniques ?? []
  const hidden = ids.slice(max)
  return (
    <span
      className={showNames ? "flex flex-wrap gap-1" : "flex items-center gap-1"}
    >
      {ids.slice(0, max).map((id) => {
        const name = techniqueName(id, techniques)
        return (
          <Badge
            key={id}
            variant="outline"
            title={name}
            className="h-5 gap-1 px-1.5 text-[11px] font-normal"
          >
            <span className="font-mono">{id}</span>
            {showNames && name ? <span>{name}</span> : null}
          </Badge>
        )
      })}
      {hidden.length > 0 ? (
        <span
          title={hidden.join(", ")}
          className="text-[11px] tabular-nums text-muted-foreground"
        >
          +{hidden.length}
        </span>
      ) : null}
    </span>
  )
}
