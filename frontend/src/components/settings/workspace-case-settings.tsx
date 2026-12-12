"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { ChevronDown } from "lucide-react"
import { useForm } from "react-hook-form"
import { z } from "zod"
import type { WorkspaceRead } from "@/client"
import {
  CASE_COMMENT_TAB_KEYS,
  CASE_PANELS,
  type CaseCommentTabKey,
} from "@/components/cases/case-panels"
import {
  SETTINGS_ROW_CLASS_NAME,
  SettingsCard,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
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
  case_comment_tabs: z.array(z.enum(CASE_COMMENT_TAB_KEYS)),
})

type CaseSettingsForm = z.infer<typeof caseSettingsSchema>

const CASE_PANEL_LABELS = new Map(
  CASE_PANELS.map((panel) => [panel.key, panel.label])
)

/** Drops unknown keys and returns the rest in tab display order. */
function toCommentTabs(
  tabs: readonly string[] | null | undefined
): CaseCommentTabKey[] {
  return CASE_COMMENT_TAB_KEYS.filter((key) => tabs?.includes(key))
}

/** Trigger label: the Comments tab is always on, so it always leads. */
function commentTabsLabel(tabs: readonly CaseCommentTabKey[]): string {
  if (tabs.length === 0) {
    return "Comments only"
  }
  return ["Comments", ...tabs.map((tab) => CASE_PANEL_LABELS.get(tab))].join(
    ", "
  )
}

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
      case_comment_tabs: toCommentTabs(workspace.settings?.case_comment_tabs),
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
    if (dirtyFields.case_comment_tabs) {
      settings.case_comment_tabs = values.case_comment_tabs
    }
    await updateWorkspace({ settings })
    form.reset(values)
  }

  return (
    <Form {...form}>
      <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-3">
        <SettingsCard>
          <FormField
            control={form.control}
            name="close_sub_cases_with_parent"
            render={({ field }) => (
              <FormItem className={SETTINGS_ROW_CLASS_NAME}>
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
              <FormItem className={SETTINGS_ROW_CLASS_NAME}>
                <div className="space-y-0.5">
                  <FormLabel>Default case layout</FormLabel>
                  <FormDescription>
                    The cases list layout members see until they pick their own
                    in Display.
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

          <FormField
            control={form.control}
            name="case_comment_tabs"
            render={({ field }) => (
              <FormItem className={SETTINGS_ROW_CLASS_NAME}>
                <div className="space-y-0.5">
                  <FormLabel>Show comments in tabs</FormLabel>
                  <FormDescription>
                    Case tabs that show comments below their content. The
                    Comments tab always shows them.
                  </FormDescription>
                </div>
                <DropdownMenu>
                  <FormControl>
                    <DropdownMenuTrigger asChild>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="w-56 shrink-0 justify-between font-normal"
                      >
                        <span className="truncate">
                          {commentTabsLabel(field.value)}
                        </span>
                        <ChevronDown className="size-4 shrink-0 opacity-50" />
                      </Button>
                    </DropdownMenuTrigger>
                  </FormControl>
                  <DropdownMenuContent align="end" className="w-56">
                    <DropdownMenuCheckboxItem checked disabled>
                      Comments
                    </DropdownMenuCheckboxItem>
                    {CASE_COMMENT_TAB_KEYS.map((key) => (
                      <DropdownMenuCheckboxItem
                        key={key}
                        checked={field.value.includes(key)}
                        onSelect={(event) => event.preventDefault()}
                        onCheckedChange={(checked) => {
                          const next = new Set(field.value)
                          if (checked) {
                            next.add(key)
                          } else {
                            next.delete(key)
                          }
                          field.onChange(toCommentTabs([...next]))
                        }}
                      >
                        {CASE_PANEL_LABELS.get(key)}
                      </DropdownMenuCheckboxItem>
                    ))}
                  </DropdownMenuContent>
                </DropdownMenu>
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
