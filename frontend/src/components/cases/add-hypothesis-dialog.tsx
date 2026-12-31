"use client"

import { type FormEvent, useId, useState } from "react"
import type {
  HypothesisCardRead,
  HypothesisKind,
  HypothesisRead,
  MitreTactic,
} from "@/client"
import { MitreFields } from "@/components/cases/mitre-fields"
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
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import { useCreateCaseHypothesis } from "@/hooks/use-case-triage"
import { HYPOTHESIS_KIND_LABELS, isKeyOf } from "@/lib/triage"

const NONE = "__NONE__"

/** Props for {@link AddHypothesisDialog}. */
export interface AddHypothesisDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  caseId: string
  workspaceId: string
  /** The case's hypotheses, offered as parents. */
  hypotheses: readonly HypothesisRead[]
  /** Known hypotheses the new one can link to. */
  cards: readonly HypothesisCardRead[]
}

/**
 * Lets an analyst add a hypothesis to a case. Saving re-runs triage when the
 * workspace has a triage agent.
 */
export function AddHypothesisDialog({
  open,
  onOpenChange,
  ...formProps
}: AddHypothesisDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md">
        {open ? (
          <AddHypothesisForm
            {...formProps}
            onDone={() => onOpenChange(false)}
          />
        ) : null}
      </DialogContent>
    </Dialog>
  )
}

function AddHypothesisForm({
  caseId,
  workspaceId,
  hypotheses,
  cards,
  onDone,
}: Omit<AddHypothesisDialogProps, "open" | "onOpenChange"> & {
  onDone: () => void
}) {
  const formId = useId()
  const { createHypothesis, isCreating } = useCreateCaseHypothesis({
    workspaceId,
    caseId,
  })
  const [title, setTitle] = useState("")
  const [statement, setStatement] = useState("")
  const [kind, setKind] = useState<HypothesisKind>("malicious")
  const [parentId, setParentId] = useState<string | null>(null)
  const [cardId, setCardId] = useState<string | null>(null)
  const [tactic, setTactic] = useState<MitreTactic | null>(null)
  const [technique, setTechnique] = useState<string | null>(null)
  const [error, setError] = useState<string>()

  function handleCardChange(value: string) {
    const card = cards.find((item) => item.id === value)
    setCardId(card?.id ?? null)
    if (card) {
      // A known hypothesis carries its own kind and MITRE mapping.
      setKind(card.kind ?? "malicious")
      setTactic(card.mitre_tactic ?? null)
      setTechnique(card.mitre_technique ?? null)
      setTitle((current) => current || card.title)
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const trimmedTitle = title.trim()
    if (!trimmedTitle) {
      setError("Enter a title.")
      return
    }
    setError(undefined)
    try {
      const created = await createHypothesis({
        title: trimmedTitle,
        statement: statement.trim(),
        kind,
        parent_id: parentId,
        card_id: cardId,
        mitre_tactic: tactic,
        mitre_technique: technique,
      })
      toast({
        title: "Hypothesis added",
        description: created.triage_queued
          ? "Triage is re-running with your hypothesis."
          : "No triage agent is set, so triage did not run.",
      })
      onDone()
    } catch (submitError) {
      setError(
        submitError instanceof Error
          ? submitError.message
          : "Could not add the hypothesis."
      )
    }
  }

  return (
    <>
      <DialogHeader>
        <DialogTitle>Add hypothesis</DialogTitle>
        <DialogDescription>
          The triage agent looks for evidence for your hypothesis and scores the
          case again.
        </DialogDescription>
      </DialogHeader>
      <DialogBody>
        <form
          id={formId}
          className="flex flex-col gap-4"
          onSubmit={handleSubmit}
        >
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${formId}-title`} className="text-xs">
              Title
            </Label>
            <Input
              id={`${formId}-title`}
              value={title}
              maxLength={255}
              onChange={(event) => setTitle(event.target.value)}
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${formId}-statement`} className="text-xs">
              Statement
            </Label>
            <Textarea
              id={`${formId}-statement`}
              value={statement}
              rows={3}
              onChange={(event) => setStatement(event.target.value)}
            />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="flex min-w-0 flex-col gap-1.5">
              <Label className="text-xs">Kind</Label>
              <Select
                value={kind}
                onValueChange={(value) => {
                  if (isKeyOf(HYPOTHESIS_KIND_LABELS, value)) {
                    setKind(value)
                  }
                }}
              >
                <SelectTrigger aria-label="Kind" className="h-8">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="malicious">Malicious</SelectItem>
                  <SelectItem value="benign">Benign</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="flex min-w-0 flex-col gap-1.5">
              <Label className="text-xs">Parent hypothesis</Label>
              <Select
                value={parentId ?? NONE}
                onValueChange={(value) =>
                  setParentId(value === NONE ? null : value)
                }
              >
                <SelectTrigger aria-label="Parent hypothesis" className="h-8">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={NONE}>No parent</SelectItem>
                  {hypotheses.map((hypothesis) => (
                    <SelectItem key={hypothesis.id} value={hypothesis.id}>
                      {hypothesis.title}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="flex flex-col gap-1.5">
            <Label className="text-xs">Known hypothesis</Label>
            <Select value={cardId ?? NONE} onValueChange={handleCardChange}>
              <SelectTrigger aria-label="Known hypothesis" className="h-8">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NONE}>No known hypothesis</SelectItem>
                {cards.map((card) => (
                  <SelectItem key={card.id} value={card.id}>
                    {card.title}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <MitreFields
            tactic={tactic}
            technique={technique}
            onChange={(selection) => {
              setTactic(selection.tactic)
              setTechnique(selection.technique)
            }}
          />
          {error ? (
            <p role="alert" className="text-xs text-destructive">
              {error}
            </p>
          ) : null}
        </form>
      </DialogBody>
      <DialogFooter>
        <Button type="submit" form={formId} size="sm" disabled={isCreating}>
          Add hypothesis
        </Button>
      </DialogFooter>
    </>
  )
}
