"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { useForm } from "react-hook-form"
import { z } from "zod"
import type { WorkspaceRead } from "@/client"
import {
  SETTINGS_ROW_CLASS_NAME,
  SettingsCard,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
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
import { useWorkspaceSettings } from "@/lib/hooks"

export const generalSettingsSchema = z.object({
  name: z.string().trim().min(1, "Workspace name is required"),
})

type GeneralSettingsForm = z.infer<typeof generalSettingsSchema>

interface WorkspaceGeneralSettingsProps {
  workspace: WorkspaceRead
}

export function WorkspaceGeneralSettings({
  workspace,
}: WorkspaceGeneralSettingsProps) {
  const { updateWorkspace, isUpdating } = useWorkspaceSettings(workspace.id)

  const form = useForm<GeneralSettingsForm>({
    resolver: zodResolver(generalSettingsSchema),
    mode: "onChange",
    defaultValues: {
      name: workspace.name,
    },
  })

  async function onSubmit(values: GeneralSettingsForm) {
    await updateWorkspace({ name: values.name })
  }

  return (
    <Form {...form}>
      <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-3">
        <SettingsCard>
          <FormField
            control={form.control}
            name="name"
            render={({ field }) => (
              <FormItem className={SETTINGS_ROW_CLASS_NAME}>
                <div className="space-y-0.5">
                  <FormLabel>Name</FormLabel>
                  <FormDescription>
                    Shown in the workspace switcher.
                  </FormDescription>
                  <FormMessage />
                </div>
                <FormControl>
                  <Input
                    {...field}
                    placeholder="Enter workspace name"
                    className="w-64"
                  />
                </FormControl>
              </FormItem>
            )}
          />
        </SettingsCard>
        <div className="flex justify-end">
          <Button type="submit" disabled={isUpdating} size="sm">
            {isUpdating ? "Saving..." : "Save"}
          </Button>
        </div>
      </form>
    </Form>
  )
}
