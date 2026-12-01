"use client"

import { ChevronDown, ChevronRight, X } from "lucide-react"
import { type ReactNode, useState } from "react"
import {
  $ResourceKind,
  type AgentPresetResourceBindingRead,
  type AgentPresetResourceToolRead,
  type AgentPresetSkillResourceBindingRead,
  type ResourceAccess,
  type ResourceKind,
} from "@/client"
import {
  ApprovalButton,
  LogoTile,
  RAIL_FOCUS,
  RAIL_LIST_ROW,
  RAIL_REMOVE_BUTTON,
  RailEmpty,
  RailSectionHeader,
} from "@/components/agents/agent-preset-rail-primitives"
import {
  ACCESS_LABELS,
  RESOURCE_KIND_UI,
  ResourceAccessSelect,
} from "@/components/agents/resource-binding-controls"
import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"

export type ResourceBindingFormValue = {
  kind: ResourceKind
  resourceId: string
  access: ResourceAccess
  /** Table name or case short ID, shown in the rail. */
  name: string
}

/** One `tool_approvals` entry as the preset form holds it. */
export type ToolApprovalRule = { tool: string; allow: boolean }

const NO_SAVED: AgentPresetResourceBindingRead[] = []
const NO_SKILL_BINDINGS: AgentPresetSkillResourceBindingRead[] = []

/**
 * Whether a resource tool needs approval: the first of its `rule_names` with a
 * rule, else its action's rule, else the action's registry default.
 */
export function resourceToolAsks(
  rules: ToolApprovalRule[],
  tool: AgentPresetResourceToolRead
): boolean {
  for (const name of tool.rule_names) {
    const rule = rules.find((candidate) => candidate.tool === name)
    if (rule) return rule.allow
  }
  return (
    rules.find((rule) => rule.tool === tool.action)?.allow ??
    tool.requires_approval
  )
}

/** Sets a tool's rule and drops rules left under its older names. */
function setRule(
  rules: ToolApprovalRule[],
  tool: AgentPresetResourceToolRead,
  allow: boolean
): ToolApprovalRule[] {
  const older = new Set(tool.rule_names.filter((name) => name !== tool.name))
  const kept = rules.filter((rule) => !older.has(rule.tool))
  const position = kept.findIndex((rule) => rule.tool === tool.name)
  if (position < 0) return [...kept, { tool: tool.name, allow }]
  return kept.map((rule, i) =>
    i === position ? { tool: tool.name, allow } : rule
  )
}

/** Drops the rules of tools a binding no longer generates, under any name. */
export function dropToolRules(
  rules: ToolApprovalRule[],
  tools: AgentPresetResourceToolRead[]
): ToolApprovalRule[] {
  const names = new Set(tools.flatMap((tool) => tool.rule_names))
  return rules.filter((rule) => !names.has(rule.tool))
}

/** Drops rules of a detached skill's resource tools nothing else still generates. */
export function dropDetachedSkillRules(
  rules: ToolApprovalRule[],
  detached: AgentPresetSkillResourceBindingRead[],
  attached: AgentPresetSkillResourceBindingRead[],
  bindings: ResourceBindingFormValue[],
  savedBindings: AgentPresetResourceBindingRead[]
): ToolApprovalRule[] {
  const generated = new Set(
    [
      ...attached.flatMap((binding) => binding.tools),
      ...savedBindings.flatMap((saved) => {
        const bound = bindings.find(
          (binding) =>
            binding.kind === saved.kind &&
            binding.resourceId === saved.resource_id
        )
        return bound
          ? saved.tools.filter(
              (tool) => tool.access === "read" || bound.access === "write"
            )
          : []
      }),
    ].map((tool) => tool.name)
  )
  return dropToolRules(
    rules,
    detached
      .flatMap((binding) => binding.tools)
      .filter((tool) => !generated.has(tool.name))
  )
}

/** Expandable rail row whose drop-down lists the resource's tools. */
function ResourceRow({
  kind,
  label,
  title,
  tools,
  via,
  pendingNote,
  toolApprovals,
  onToolApprovalsChange,
  isSaving,
  children,
}: {
  kind: ResourceKind
  label: string
  title?: string
  tools: AgentPresetResourceToolRead[]
  /** Secondary "via skill ..." annotation. */
  via?: string
  /** Shown when the saved preset does not yet have every tool. */
  pendingNote?: string
  toolApprovals: ToolApprovalRule[]
  onToolApprovalsChange: (next: ToolApprovalRule[]) => void
  isSaving: boolean
  children?: ReactNode
}) {
  const [open, setOpen] = useState(false)
  const Icon = RESOURCE_KIND_UI[kind].icon
  const Chevron = open ? ChevronDown : ChevronRight
  return (
    <div>
      <div className={RAIL_LIST_ROW}>
        <button
          type="button"
          aria-expanded={open}
          aria-label={`${open ? "Hide" : "Show"} tools for ${label}`}
          onClick={() => setOpen(!open)}
          className={cn(
            "-ml-1 flex size-5 shrink-0 items-center justify-center rounded text-muted-foreground",
            RAIL_FOCUS
          )}
        >
          <Chevron className="size-3.5" />
        </button>
        <LogoTile>
          <Icon />
        </LogoTile>
        <span
          className="min-w-0 shrink truncate font-mono text-[12.5px]"
          title={title}
        >
          {label}
        </span>
        <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground/70">
          {via}
        </span>
        {children}
      </div>
      {open ? (
        <div className="pb-1 pl-7">
          {tools.map((tool) => {
            const ask = resourceToolAsks(toolApprovals, tool)
            return (
              <div key={tool.name} className={cn(RAIL_LIST_ROW, "h-8 py-0")}>
                <span
                  className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-muted-foreground"
                  title={tool.name}
                >
                  {tool.operation}
                </span>
                <ApprovalButton
                  tool={tool.name}
                  ask={ask}
                  disabled={isSaving}
                  onToggle={() =>
                    onToolApprovalsChange(setRule(toolApprovals, tool, !ask))
                  }
                />
              </div>
            )
          })}
          {pendingNote ? (
            <p className="px-2 py-1 text-xs text-muted-foreground/70">
              {pendingNote}
            </p>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

/** Skill-declared bindings of one resource, across every skill declaring it. */
type SkillResourceGroup = {
  kind: ResourceKind
  resourceId: string
  name: string
  access: ResourceAccess
  skillNames: string[]
  tools: AgentPresetResourceToolRead[]
}

function skillKey(kind: ResourceKind, resourceId: string): string {
  return `${kind}:${resourceId}`
}

function viaLabel(skillNames: string[]): string {
  return `via skill ${skillNames.join(", ")}`
}

/** Union by tool name, keeping first-seen order. */
function mergeTools(
  ...groups: AgentPresetResourceToolRead[][]
): AgentPresetResourceToolRead[] {
  const byName = new Map<string, AgentPresetResourceToolRead>()
  for (const tool of groups.flat()) {
    if (!byName.has(tool.name)) byName.set(tool.name, tool)
  }
  return [...byName.values()]
}

/** One group per resource; the widest access wins, as at run time. */
function groupSkillBindings(
  bindings: AgentPresetSkillResourceBindingRead[]
): Map<string, SkillResourceGroup> {
  const groups = new Map<string, SkillResourceGroup>()
  for (const binding of bindings) {
    const key = skillKey(binding.kind, binding.resource_id)
    const group = groups.get(key)
    if (!group) {
      groups.set(key, {
        kind: binding.kind,
        resourceId: binding.resource_id,
        // Null when the viewer cannot read the resource.
        name: binding.name ?? binding.resource_id,
        access: binding.access,
        skillNames: [binding.skill_name],
        tools: binding.tools,
      })
      continue
    }
    if (!group.skillNames.includes(binding.skill_name))
      group.skillNames.push(binding.skill_name)
    if (binding.access === "write") group.access = "write"
    group.tools = mergeTools(group.tools, binding.tools)
  }
  return groups
}

/** Tables and cases the agent gets pinned tools for. */
export function AgentPresetResourcesPanel({
  workspaceId,
  value,
  onChange,
  isSaving,
  savedBindings = NO_SAVED,
  skillBindings = NO_SKILL_BINDINGS,
  toolApprovals,
  onToolApprovalsChange,
}: {
  workspaceId: string
  value: ResourceBindingFormValue[]
  onChange: (next: ResourceBindingFormValue[]) => void
  isSaving: boolean
  /** Saved bindings with their generated tools, from the preset read. */
  savedBindings?: AgentPresetResourceBindingRead[]
  /** Resources the attached skills declare, from the preset read. */
  skillBindings?: AgentPresetSkillResourceBindingRead[]
  toolApprovals: ToolApprovalRule[]
  onToolApprovalsChange: (next: ToolApprovalRule[]) => void
}) {
  const [pickerKind, setPickerKind] = useState<ResourceKind | null>(null)
  const boundIds = new Set(value.map((binding) => binding.resourceId))
  const viaSkill = groupSkillBindings(skillBindings)

  /** Tools of a saved binding that `access` drops, minus ones a skill still gives. */
  function orphanedTools(
    binding: ResourceBindingFormValue,
    access: ResourceAccess | null
  ): AgentPresetResourceToolRead[] {
    const saved = findSaved(binding)
    const fromSkills = new Set(
      viaSkill
        .get(skillKey(binding.kind, binding.resourceId))
        ?.tools.map((tool) => tool.name)
    )
    return (saved?.tools ?? []).filter(
      (tool) =>
        !fromSkills.has(tool.name) &&
        (access === null || (access === "read" && tool.access === "write"))
    )
  }

  function dropOrphanedRules(
    binding: ResourceBindingFormValue,
    access: ResourceAccess | null
  ) {
    const orphaned = orphanedTools(binding, access)
    if (orphaned.length === 0) return
    const next = dropToolRules(toolApprovals, orphaned)
    if (next.length !== toolApprovals.length) onToolApprovalsChange(next)
  }

  function setAccess(
    binding: ResourceBindingFormValue,
    access: ResourceAccess
  ) {
    onChange(
      value.map((candidate) =>
        candidate.resourceId === binding.resourceId
          ? { ...candidate, access }
          : candidate
      )
    )
    dropOrphanedRules(binding, access)
  }

  function remove(binding: ResourceBindingFormValue) {
    onChange(
      value.filter((candidate) => candidate.resourceId !== binding.resourceId)
    )
    dropOrphanedRules(binding, null)
  }

  function findSaved(
    binding: ResourceBindingFormValue
  ): AgentPresetResourceBindingRead | undefined {
    return savedBindings.find(
      (candidate) =>
        candidate.kind === binding.kind &&
        candidate.resource_id === binding.resourceId
    )
  }

  function renderRow(binding: ResourceBindingFormValue) {
    const label = binding.name || binding.resourceId
    const skills = viaSkill.get(skillKey(binding.kind, binding.resourceId))
    const saved = findSaved(binding)
    // Tool names come only from the server, so unsaved tools cannot be listed.
    const tools = mergeTools(
      (saved?.tools ?? []).filter(
        (tool) => tool.access === "read" || binding.access === "write"
      ),
      skills?.tools ?? []
    )
    const pending =
      !saved || (binding.access === "write" && saved.access === "read")
    return (
      <ResourceRow
        key={binding.resourceId}
        kind={binding.kind}
        label={label}
        title={binding.resourceId}
        tools={tools}
        via={skills ? viaLabel(skills.skillNames) : undefined}
        pendingNote={
          pending ? "Save to set approvals for its new tools." : undefined
        }
        toolApprovals={toolApprovals}
        onToolApprovalsChange={onToolApprovalsChange}
        isSaving={isSaving}
      >
        <ResourceAccessSelect
          value={binding.access}
          label={label}
          disabled={isSaving}
          onChange={(access) => setAccess(binding, access)}
        />
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className={RAIL_REMOVE_BUTTON}
          onClick={() => remove(binding)}
          disabled={isSaving}
          aria-label={`Remove ${label}`}
        >
          <X className="size-3" />
        </Button>
      </ResourceRow>
    )
  }

  function renderSkillRow(group: SkillResourceGroup) {
    return (
      <ResourceRow
        key={skillKey(group.kind, group.resourceId)}
        kind={group.kind}
        label={group.name}
        title={group.resourceId}
        tools={group.tools}
        via={`${viaLabel(group.skillNames)} · ${ACCESS_LABELS[group.access]}`}
        toolApprovals={toolApprovals}
        onToolApprovalsChange={onToolApprovalsChange}
        isSaving={isSaving}
      />
    )
  }

  return (
    <div className="flex flex-col gap-6">
      <p className="px-2 text-[12.5px] text-muted-foreground">
        The agent gets tools fixed to each table and case. Read &amp; write also
        adds tools that change them.
      </p>
      {$ResourceKind.enum.map((kind) => {
        const ui = RESOURCE_KIND_UI[kind]
        const bound = value.filter((binding) => binding.kind === kind)
        // A resource bound directly shows once, as the editable row.
        const skillOnly = [...viaSkill.values()].filter(
          (group) => group.kind === kind && !boundIds.has(group.resourceId)
        )
        const count = bound.length + skillOnly.length
        return (
          <section key={kind}>
            <RailSectionHeader
              title={ui.title}
              count={count}
              addLabel={ui.addLabel}
              onAdd={() => setPickerKind(kind)}
              addDisabled={isSaving}
            />
            {count === 0 ? <RailEmpty /> : null}
            {bound.map(renderRow)}
            {skillOnly.map(renderSkillRow)}
            <ui.Picker
              open={pickerKind === kind}
              onOpenChange={(open) => setPickerKind(open ? kind : null)}
              workspaceId={workspaceId}
              isBound={({ id }) => boundIds.has(id)}
              onPick={(picked) =>
                onChange([
                  ...value,
                  ...picked.map(
                    ({ id, name }): ResourceBindingFormValue => ({
                      kind,
                      resourceId: id,
                      access: "read",
                      name,
                    })
                  ),
                ])
              }
            />
          </section>
        )
      })}
    </div>
  )
}
