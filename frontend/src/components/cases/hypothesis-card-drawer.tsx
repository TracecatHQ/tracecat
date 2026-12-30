"use client"

import type { ReactNode } from "react"
import type { HypothesisCardRead } from "@/client"
import { Button } from "@/components/ui/button"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Switch } from "@/components/ui/switch"
import {
  EMPTY_VALUE,
  EVIDENCE_LEVEL_LABELS,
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
 * A right-side drawer with one known hypothesis's full specification and the
 * same actions as its row menu.
 */
export function HypothesisCardDrawer({
  card,
  techniqueName,
  sourceLabel,
  onOpenChange,
  onToggle,
  onSetDecisive,
  onEdit,
  onDelete,
}: {
  card: HypothesisCardRead | null
  techniqueName: string | undefined
  sourceLabel: string
  onOpenChange: (open: boolean) => void
  onToggle: (card: HypothesisCardRead, checked: boolean) => void
  onSetDecisive: (card: HypothesisCardRead, decisive: boolean) => void
  onEdit: (card: HypothesisCardRead) => void
  onDelete: (card: HypothesisCardRead) => void
}) {
  const isDecisive = card?.level === "decisive"
  const falsePositives = card?.false_positives ?? []
  const link = card?.reference ? webLink(card.reference) : null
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
                {EVIDENCE_LEVEL_LABELS[card.level ?? "medium"]}
                {isDecisive ? (
                  <span className="block text-muted-foreground">
                    One counted fact settles the verdict.
                  </span>
                ) : null}
              </Field>
              <Field label="False positives">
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
              <Field label="Source">{sourceLabel}</Field>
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
              <Field label="Enabled">
                <Switch
                  aria-label={`Enable ${card.title} from details`}
                  checked={card.enabled ?? true}
                  onCheckedChange={(checked) => onToggle(card, checked)}
                />
              </Field>
            </dl>
            <div className="flex flex-wrap gap-2">
              {card.source === "custom" ? (
                <>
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
                </>
              ) : (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => onSetDecisive(card, !isDecisive)}
                >
                  {isDecisive ? "Remove decisive level" : "Mark as decisive"}
                </Button>
              )}
            </div>
          </>
        ) : null}
      </SheetContent>
    </Sheet>
  )
}
