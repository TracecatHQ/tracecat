"use client"

import { MousePointerClickIcon } from "lucide-react"
import type { KeyboardEvent } from "react"
import { $ResponseActionCall } from "@/client"
import { ExpressionTextArea } from "@/components/editor/expression-input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useAgentPresets } from "@/hooks/use-agent-presets"
import { useWorkspaceId } from "@/providers/workspace-id"

/** Example prompt for an agent a response action runs. */
export const RUN_PROMPT_PLACEHOLDER =
  "Isolate host ${{ TRIGGER.host_id }} and report what you did."

function getPromptMaxLength(): number {
  for (const branch of $ResponseActionCall.properties.prompt.anyOf) {
    if ("maxLength" in branch) {
      return branch.maxLength
    }
  }
  throw new Error(
    "Generated $ResponseActionCall.properties.prompt schema is missing maxLength"
  )
}

/** Longest prompt the API accepts. */
export const RESPONSE_ACTION_PROMPT_MAX_LENGTH = getPromptMaxLength()

/**
 * Submit a form on Cmd+Enter or Ctrl+Enter.
 *
 * A plain Enter adds a line to the prompt, so it cannot save the form.
 */
export function submitOnModEnter(event: KeyboardEvent<HTMLFormElement>): void {
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
    event.preventDefault()
    event.currentTarget.requestSubmit()
  }
}

/** An agent a response action runs: the agent's slug and what it is asked to do. */
export interface ResponseActionAgentValue {
  agent: string
  prompt: string
}

/**
 * Check an agent and prompt before they are saved.
 *
 * Returns the trimmed value, and throws with what is missing.
 */
export function parseResponseActionAgent(
  value: ResponseActionAgentValue
): ResponseActionAgentValue {
  if (!value.agent) {
    throw new Error("Choose an agent")
  }
  const prompt = value.prompt.trim()
  if (!prompt) {
    throw new Error("Enter a prompt")
  }
  if (prompt.length > RESPONSE_ACTION_PROMPT_MAX_LENGTH) {
    throw new Error(
      `Prompt is longer than ${RESPONSE_ACTION_PROMPT_MAX_LENGTH.toLocaleString()} characters`
    )
  }
  return { agent: value.agent, prompt }
}

/** Props for {@link ResponseActionAgentFields}. */
export interface ResponseActionAgentFieldsProps {
  value: ResponseActionAgentValue
  onChange: (value: ResponseActionAgentValue) => void
  /** Name of the saved agent, shown when it is no longer in the list. */
  savedAgentName?: string | null
  /** Example prompt, with the expressions the prompt may use. */
  placeholder: string
  /** Prefix that keeps the field IDs unique on the page. */
  idPrefix: string
}

/** The agent a response action runs and the prompt it is given. */
export function ResponseActionAgentFields({
  value,
  onChange,
  savedAgentName,
  placeholder,
  idPrefix,
}: ResponseActionAgentFieldsProps) {
  const workspaceId = useWorkspaceId()
  const { presets, presetsIsLoading } = useAgentPresets(workspaceId)
  const savedIsListed = presets?.some((preset) => preset.slug === value.agent)
  let agentPlaceholder = "Choose an agent"
  if (presetsIsLoading) {
    agentPlaceholder = "Loading agents…"
  } else if (!presets?.length) {
    agentPlaceholder = "No agents in this workspace"
  }
  return (
    <>
      <div className="space-y-2">
        <Label htmlFor={`${idPrefix}-agent`} className="text-xs">
          Agent
        </Label>
        <Select
          value={value.agent}
          onValueChange={(agent) => onChange({ ...value, agent })}
        >
          <SelectTrigger id={`${idPrefix}-agent`} className="text-xs">
            <SelectValue placeholder={agentPlaceholder} />
          </SelectTrigger>
          <SelectContent>
            {value.agent && !savedIsListed ? (
              <SelectItem value={value.agent}>
                {savedAgentName ?? value.agent}
              </SelectItem>
            ) : null}
            {presets?.map((preset) => (
              <SelectItem key={preset.id} value={preset.slug}>
                <span className="flex items-center gap-2">
                  <MousePointerClickIcon className="size-3.5 shrink-0 text-muted-foreground" />
                  {preset.name}
                  <span className="font-mono text-muted-foreground">
                    {preset.slug}
                  </span>
                </span>
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className="text-xs text-muted-foreground">
          The agent keeps its own instructions, skills, tools and tool
          approvals.
        </p>
      </div>
      <div className="space-y-2">
        <Label className="text-xs">Prompt</Label>
        <ExpressionTextArea
          value={value.prompt}
          placeholder={placeholder}
          ariaLabel="Prompt"
          onChange={(prompt) => onChange({ ...value, prompt })}
        />
      </div>
    </>
  )
}
