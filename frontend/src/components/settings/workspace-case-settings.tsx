"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { useForm } from "react-hook-form"
import { z } from "zod"
import type { WorkspaceRead } from "@/client"
import { Button } from "@/components/ui/button"
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
} from "@/components/ui/form"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import {
  DEFAULT_CASE_LIST_LAYOUT,
  isCaseListLayout,
} from "@/hooks/use-case-list-layout"
import { useWorkspaceSettings } from "@/lib/hooks"

const caseSettingsSchema = z.object({
  close_sub_cases_with_parent: z.boolean(),
  default_case_layout: z.enum(["minimal", "columns"]),
})

type CaseSettingsForm = z.infer<typeof caseSettingsSchema>

interface WorkspaceCaseSettingsProps {
  workspace: WorkspaceRead
}

export function WorkspaceCaseSettings({
  workspace,
}: WorkspaceCaseSettingsProps) {
  const { updateWorkspace, isUpdating } = useWorkspaceSettings(workspace.id)

  const form = useForm<CaseSettingsForm>({
    resolver: zodResolver(caseSettingsSchema),
    defaultValues: {
      close_sub_cases_with_parent:
        workspace.settings?.close_sub_cases_with_parent ?? true,
      default_case_layout: isCaseListLayout(
        workspace.settings?.default_case_layout
      )
        ? workspace.settings.default_case_layout
        : DEFAULT_CASE_LIST_LAYOUT,
    },
  })

  async function onSubmit(values: CaseSettingsForm) {
    // Send only changed settings so a stale form never overwrites another edit.
    const { dirtyFields } = form.formState
    const settings: Partial<CaseSettingsForm> = {}
    if (dirtyFields.close_sub_cases_with_parent) {
      settings.close_sub_cases_with_parent = values.close_sub_cases_with_parent
    }
    if (dirtyFields.default_case_layout) {
      settings.default_case_layout = values.default_case_layout
    }
    await updateWorkspace({ settings })
    form.reset(values)
  }

  return (
    <Form {...form}>
      <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
        <FormField
          control={form.control}
          name="close_sub_cases_with_parent"
          render={({ field }) => (
            <FormItem className="flex flex-row items-center justify-between rounded-lg border p-4">
              <div className="space-y-0.5">
                <FormLabel>Close sub-cases with parent</FormLabel>
                <FormDescription>
                  When a parent case is closed or resolved, close its open
                  sub-cases with the same status and fill their empty
                  required-on-closure fields from the parent.
                </FormDescription>
              </div>
              <FormControl>
                <Switch
                  checked={field.value}
                  onCheckedChange={field.onChange}
                />
              </FormControl>
            </FormItem>
          )}
        />

        <FormField
          control={form.control}
          name="default_case_layout"
          render={({ field }) => (
            <FormItem className="flex flex-row items-center justify-between rounded-lg border p-4">
              <div className="space-y-0.5">
                <FormLabel>Default case layout</FormLabel>
                <FormDescription>
                  The cases list layout members see until they pick their own in
                  Display.
                </FormDescription>
              </div>
              <Select value={field.value} onValueChange={field.onChange}>
                <FormControl>
                  <SelectTrigger className="w-40">
                    <SelectValue />
                  </SelectTrigger>
                </FormControl>
                <SelectContent>
                  <SelectItem value="minimal">Minimal</SelectItem>
                  <SelectItem value="columns">Columns</SelectItem>
                </SelectContent>
              </Select>
            </FormItem>
          )}
        />

        <Button type="submit" disabled={isUpdating} size="sm">
          {isUpdating ? "Saving..." : "Save"}
        </Button>
      </form>
    </Form>
  )
}
