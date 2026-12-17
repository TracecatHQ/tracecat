"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { PlusIcon } from "lucide-react"
import { useState } from "react"
import { useForm } from "react-hook-form"
import type { z } from "zod"
import {
  buildTierLimitsFormValue,
  serializeTierLimitsFormValue,
  TierEntitlementsFormSection,
  TierLimitsFormSections,
  tierBaseFormSchema,
} from "@/components/admin/tier-form-sections"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import { toast } from "@/components/ui/use-toast"
import { useAdminTiers } from "@/hooks/use-admin"
import { useTierLicenseGate } from "@/hooks/use-tier-license-gate"
import { getApiErrorDetail } from "@/lib/errors"
import { withDefaultTierEntitlements } from "@/lib/tier-entitlements"

type CreateTierFormValues = z.infer<typeof tierBaseFormSchema>

function getDefaultCreateValues(): CreateTierFormValues {
  return {
    display_name: "",
    sort_order: 0,
    is_default: false,
    limits: buildTierLimitsFormValue(),
    entitlements: withDefaultTierEntitlements(),
  }
}

/** Dialog for creating a new subscription tier with resource limits and entitlements. */
export function CreateTierDialog() {
  const [open, setOpen] = useState(false)
  const { createTier, createPending } = useAdminTiers(true, open)

  const form = useForm<CreateTierFormValues>({
    resolver: zodResolver(tierBaseFormSchema),
    defaultValues: getDefaultCreateValues(),
  })

  function handleOpenChange(nextOpen: boolean) {
    setOpen(nextOpen)
    if (!nextOpen) {
      form.reset(getDefaultCreateValues())
    }
  }

  const isTierChangeBlocked = useTierLicenseGate()

  async function onSubmit(values: CreateTierFormValues) {
    if (isTierChangeBlocked()) {
      return
    }
    try {
      const limits = serializeTierLimitsFormValue(values.limits)
      await createTier({
        display_name: values.display_name,
        max_action_executions_per_workflow:
          limits.max_action_executions_per_workflow,
        max_concurrent_actions: limits.max_concurrent_actions,
        max_concurrent_tool_calls: limits.max_concurrent_tool_calls,
        max_concurrent_agent_turns: limits.max_concurrent_agent_turns,
        api_rate_limit: limits.api_rate_limit,
        api_burst_capacity: limits.api_burst_capacity,
        entitlements: values.entitlements,
        is_default: values.is_default,
        sort_order: values.sort_order,
      })
      toast({
        title: "Tier created",
        description: `${values.display_name} has been created.`,
      })
      form.reset(getDefaultCreateValues())
      setOpen(false)
    } catch (error) {
      console.error("Failed to create tier", error)
      toast({
        title: "Failed to create tier",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    }
  }

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogTrigger asChild>
        <Button
          variant="outline"
          size="sm"
          className="h-7 bg-background text-xs"
        >
          <PlusIcon className="mr-1 size-3.5" />
          Create tier
        </Button>
      </DialogTrigger>
      <DialogContent size="lg" className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>Create tier</DialogTitle>
          <DialogDescription>
            Create a tier with concurrency limits and feature entitlements.
          </DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form
            noValidate
            onSubmit={form.handleSubmit(onSubmit)}
            className="flex min-h-0 flex-1 flex-col"
          >
            <DialogBody>
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <FormField
                  control={form.control}
                  name="display_name"
                  render={({ field }) => (
                    <FormItem className="sm:col-span-2">
                      <FormLabel className="text-xs">Name</FormLabel>
                      <FormControl>
                        <Input
                          placeholder="Enterprise"
                          {...field}
                          className="h-8 text-xs focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                        />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
                <FormField
                  control={form.control}
                  name="sort_order"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel className="text-xs">Sort order</FormLabel>
                      <FormControl>
                        <Input
                          type="number"
                          min={0}
                          {...field}
                          className="h-8 text-xs tabular-nums focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                        />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
                <FormField
                  control={form.control}
                  name="is_default"
                  render={({ field }) => (
                    <FormItem className="flex items-center gap-2 space-y-0 sm:pt-6">
                      <FormControl>
                        <Checkbox
                          checked={field.value}
                          onCheckedChange={(checked) =>
                            field.onChange(checked === true)
                          }
                        />
                      </FormControl>
                      <FormLabel className="cursor-pointer text-xs font-normal">
                        Default tier
                      </FormLabel>
                    </FormItem>
                  )}
                />
              </div>

              <TierLimitsFormSections
                control={form.control}
                idPrefix="create-tier"
              />
              <TierEntitlementsFormSection control={form.control} />
            </DialogBody>
            <DialogFooter>
              <Button size="sm" type="submit" disabled={createPending}>
                {createPending ? "Creating..." : "Create tier"}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  )
}
