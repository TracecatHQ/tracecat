"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { FlagTriangleRight, Timer } from "lucide-react"
import { type ReactNode, useEffect } from "react"
import { useForm } from "react-hook-form"
import { CaseDurationAnchorEditor } from "@/components/cases/case-duration-anchor-editor"
import {
  type CaseDurationFormValues,
  caseDurationFormSchema,
  createEmptyAnchorFormValues,
} from "@/components/cases/case-duration-anchors"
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
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import {
  useCaseDurationChangeAnchors,
  useCaseDurationLookups,
} from "@/hooks/use-case-duration-lookups"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Props for {@link CaseDurationDialog}. */
export interface CaseDurationDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  onSubmit: (values: CaseDurationFormValues) => void | Promise<void>
  title: ReactNode
  description: ReactNode
  submitLabel: string
  isSubmitting?: boolean
  initialValues?: CaseDurationFormValues
}

/**
 * Form values for a new duration: from case creation to the status changing
 * to closed, or the case closed event until field changes are available.
 */
export const createEmptyCaseDurationFormValues = (
  changeAnchors = true
): CaseDurationFormValues => ({
  name: "",
  description: "",
  start: createEmptyAnchorFormValues({
    kind: "event",
    eventType: "case_created",
  }),
  end: changeAnchors
    ? createEmptyAnchorFormValues({
        kind: "change",
        field: "status",
        toValues: ["closed"],
      })
    : createEmptyAnchorFormValues({
        kind: "event",
        eventType: "case_closed",
      }),
})

/** The shared create and update dialog for a case duration definition. */
export function CaseDurationDialog({
  open,
  onOpenChange,
  onSubmit,
  title,
  description,
  submitLabel,
  isSubmitting = false,
  initialValues,
}: CaseDurationDialogProps) {
  const workspaceId = useWorkspaceId()
  const changeAnchors = useCaseDurationChangeAnchors(workspaceId)
  const lookups = useCaseDurationLookups(workspaceId, { enabled: open })

  const form = useForm<CaseDurationFormValues>({
    resolver: zodResolver(caseDurationFormSchema),
    defaultValues:
      initialValues ?? createEmptyCaseDurationFormValues(changeAnchors),
  })

  useEffect(() => {
    if (open) {
      form.reset(
        initialValues ?? createEmptyCaseDurationFormValues(changeAnchors)
      )
    }
  }, [open, initialValues, form, changeAnchors])

  const nameValue = form.watch("name")
  const isSubmitDisabled = isSubmitting || !nameValue?.trim()

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form
            onSubmit={form.handleSubmit(onSubmit)}
            className="flex min-h-0 flex-1 flex-col"
          >
            <DialogBody>
              <FormField
                control={form.control}
                name="name"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Name</FormLabel>
                    <FormControl>
                      <Input placeholder="Time to resolution" {...field} />
                    </FormControl>
                    <FormDescription>
                      Choose a descriptive name for this duration metric.
                    </FormDescription>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <FormField
                control={form.control}
                name="description"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Description</FormLabel>
                    <FormControl>
                      <Textarea
                        className="min-h-[80px] text-xs"
                        placeholder="Optional context for this metric"
                        {...field}
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />

              <CaseDurationAnchorEditor
                side="start"
                title="From"
                icon={Timer}
                lookups={lookups}
                changeAnchors={changeAnchors}
              />
              <CaseDurationAnchorEditor
                side="end"
                title="To"
                icon={FlagTriangleRight}
                lookups={lookups}
                changeAnchors={changeAnchors}
              />
            </DialogBody>
            <DialogFooter>
              <Button size="sm" type="submit" disabled={isSubmitDisabled}>
                {submitLabel}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  )
}
