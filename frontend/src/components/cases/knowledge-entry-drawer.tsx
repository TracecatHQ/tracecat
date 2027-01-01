"use client"

import type { ReactNode } from "react"
import type { HypothesisCardRead } from "@/client"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import {
  EMPTY_VALUE,
  HYPOTHESIS_CARD_LEVEL_LABELS,
  HYPOTHESIS_KIND_LABELS,
  MITRE_TACTIC_LABELS,
} from "@/lib/triage"

/** The reference as a URL when it is a plain web link, otherwise null. */
function webLink(reference: string): string | null {
  try {
    const url = new URL(reference)
    return url.protocol === "https:" || url.protocol === "http:"
      ? url.href
      : null
  } catch {
    return null
  }
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[120px_minmax(0,1fr)] gap-3 py-1.5 text-xs">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </div>
  )
}

/**
 * Right-side drawer displaying a knowledge entry's full details.
 * Built-in cards are read-only; custom cards can be edited or deleted.
 */
export function KnowledgeEntryDrawer({
  card,
  techniqueName,
  sourceLabel,
  onOpenChange,
  onEdit,
  onDelete,
}: {
  card: HypothesisCardRead | null
  techniqueName: string | undefined
  sourceLabel: string
  onOpenChange: (open: boolean) => void
  onEdit: (card: HypothesisCardRead) => void
  onDelete: (card: HypothesisCardRead) => void
}) {
  const falsePositives = card?.false_positives ?? []
  const link = card?.reference ? webLink(card.reference) : null
  const isCustom = card?.source === "custom"
  return (
    <Sheet open={card !== null} onOpenChange={onOpenChange}>
      <SheetContent className="flex w-[min(32rem,100vw)] flex-col gap-4 overflow-y-auto sm:max-w-none">
        {card ? (
          <>
            <SheetHeader>
              <SheetTitle className="pr-6 text-base">{card.title}</SheetTitle>
              <SheetDescription className="truncate font-mono text-xs">
                {card.slug}
              </SheetDescription>
            </SheetHeader>
            <p className="whitespace-pre-wrap text-sm">
              {card.description || "No description."}
            </p>
            {card.guidance ? (
              <div className="flex flex-col gap-1">
                <h4 className="text-xs font-medium text-muted-foreground">
                  Investigation guidance
                </h4>
                <p className="whitespace-pre-wrap rounded-md border bg-muted/30 p-3 text-xs">
                  {card.guidance}
                </p>
              </div>
            ) : null}
            <dl className="divide-y">
              <Field label="Kind">
                {HYPOTHESIS_KIND_LABELS[card.kind ?? "malicious"]}
              </Field>
              <Field label="Tactic">
                {card.mitre_tactic
                  ? MITRE_TACTIC_LABELS[card.mitre_tactic]
                  : EMPTY_VALUE}
              </Field>
              <Field label="Technique">
                {card.mitre_technique ? (
                  <>
                    <span className="font-mono">{card.mitre_technique}</span>
                    {techniqueName ? ` ${techniqueName}` : null}
                  </>
                ) : (
                  EMPTY_VALUE
                )}
              </Field>
              <Field label="Log source">{card.log_source || EMPTY_VALUE}</Field>
              <Field label="Level">
                {HYPOTHESIS_CARD_LEVEL_LABELS[card.level ?? "medium"]}
              </Field>
              <Field label="Benign alternatives">
                {falsePositives.length > 0 ? (
                  <ul className="list-disc space-y-1 pl-4">
                    {falsePositives.map((item) => (
                      <li key={item}>{item}</li>
                    ))}
                  </ul>
                ) : (
                  EMPTY_VALUE
                )}
              </Field>
              <Field label="Matching entities">
                {(card.entities ?? []).length > 0 ? (
                  <div className="flex flex-wrap gap-1">
                    {(card.entities ?? []).map((entity) => (
                      <Badge
                        key={entity}
                        variant="secondary"
                        className="font-mono text-[11px] font-normal"
                      >
                        {entity}
                      </Badge>
                    ))}
                  </div>
                ) : (
                  EMPTY_VALUE
                )}
              </Field>
              <Field label="Source">
                <Badge variant="outline" className="font-normal">
                  {sourceLabel}
                </Badge>
              </Field>
              <Field label="Reference">
                {link ? (
                  <a
                    href={link}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="break-all underline underline-offset-2"
                  >
                    {card.reference}
                  </a>
                ) : (
                  <span className="break-all">
                    {card.reference || EMPTY_VALUE}
                  </span>
                )}
              </Field>
            </dl>
            {isCustom ? (
              <div className="flex flex-wrap gap-2">
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => onEdit(card)}
                >
                  Edit
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  className="text-destructive hover:text-destructive"
                  onClick={() => onDelete(card)}
                >
                  Delete
                </Button>
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">
                Built-in knowledge entries are read-only.
              </p>
            )}
          </>
        ) : null}
      </SheetContent>
    </Sheet>
  )
}
