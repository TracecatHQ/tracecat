"use client"

import { ChevronDown } from "lucide-react"
import type { WorkspaceRead, WorkspaceSettingsUpdate } from "@/client"
import {
  CASE_COMMENT_TAB_KEYS,
  CASE_PANELS,
  type CaseCommentTabKey,
} from "@/components/cases/case-panels"
import {
  SettingsCard,
  SettingsRow,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Label } from "@/components/ui/label"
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
  const { updateWorkspace, isUpdating } = useWorkspaceSettings(
    workspace.id,
    undefined,
    { quiet: true }
  )
  const closeSubCases = workspace.settings?.close_sub_cases_with_parent ?? true
  const storedLayout = workspace.settings?.default_case_layout
  const layout = isCaseListLayout(storedLayout)
    ? storedLayout
    : DEFAULT_CASE_LIST_LAYOUT
  const commentTabs = toCommentTabs(workspace.settings?.case_comment_tabs)

  function save(settings: WorkspaceSettingsUpdate) {
    void updateWorkspace({ settings }).catch(() => undefined)
  }

  return (
    <SettingsCard>
      <SettingsRow
        label={
          <Label htmlFor="close-sub-cases">Close sub-cases with parent</Label>
        }
        description="Close open sub-cases with their parent’s status and copy any missing closure fields."
      >
        <Switch
          id="close-sub-cases"
          checked={closeSubCases}
          disabled={isUpdating}
          onCheckedChange={(checked) => {
            if (checked !== closeSubCases) {
              save({ close_sub_cases_with_parent: checked })
            }
          }}
        />
      </SettingsRow>
      <SettingsRow
        label={<Label htmlFor="case-layout">Default case layout</Label>}
        description="The layout members see until they choose their own."
      >
        <Select
          value={layout}
          disabled={isUpdating}
          onValueChange={(value) => {
            if (isCaseListLayout(value) && value !== layout) {
              save({ default_case_layout: value })
            }
          }}
        >
          <SelectTrigger id="case-layout" className="w-40">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="minimal">Minimal</SelectItem>
            <SelectItem value="columns">Columns</SelectItem>
          </SelectContent>
        </Select>
      </SettingsRow>
      <SettingsRow
        label={<span id="case-comment-tabs">Show comments in tabs</span>}
        description="Show comments below selected tabs as well as in Comments."
      >
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="outline"
              size="sm"
              aria-labelledby="case-comment-tabs case-comment-tabs-value"
              className="w-56 justify-between font-normal"
            >
              <span id="case-comment-tabs-value" className="truncate">
                {commentTabsLabel(commentTabs)}
              </span>
              <ChevronDown className="size-4 shrink-0 opacity-50" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-56">
            <DropdownMenuCheckboxItem checked disabled>
              Comments
            </DropdownMenuCheckboxItem>
            {CASE_COMMENT_TAB_KEYS.map((key) => (
              <DropdownMenuCheckboxItem
                key={key}
                checked={commentTabs.includes(key)}
                disabled={isUpdating}
                onSelect={(event) => event.preventDefault()}
                onCheckedChange={(checked) => {
                  if (checked !== commentTabs.includes(key)) {
                    save({
                      case_comment_tabs: toCommentTabs(
                        checked
                          ? [...commentTabs, key]
                          : commentTabs.filter((tab) => tab !== key)
                      ),
                    })
                  }
                }}
              >
                {CASE_PANEL_LABELS.get(key)}
              </DropdownMenuCheckboxItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      </SettingsRow>
    </SettingsCard>
  )
}
