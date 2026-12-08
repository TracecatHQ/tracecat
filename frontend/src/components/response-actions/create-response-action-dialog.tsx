"use client"

import {
  ArrowLeftIcon,
  ChevronRightIcon,
  type LucideIcon,
  MousePointerClickIcon,
  Plus,
  WorkflowIcon,
  ZapIcon,
} from "lucide-react"
import { useRouter } from "next/navigation"
import { type FormEvent, useMemo, useState } from "react"
import type { ApiError, ResponseActionCreate } from "@/client"
import { getIcon } from "@/components/icons"
import {
  parseResponseActionAgent,
  ResponseActionAgentFields,
  type ResponseActionAgentValue,
  RUN_PROMPT_PLACEHOLDER,
  submitOnModEnter,
} from "@/components/response-actions/response-action-agent-fields"
import { Button } from "@/components/ui/button"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { toast } from "@/components/ui/use-toast"
import {
  RESPONSE_ACTION_EDIT_PARAM,
  useAllResponseActions,
  useResponseActionMutations,
} from "@/hooks/use-response-actions"
import { useRegistryActions, useWorkflowManager } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

type CandidateKind = "workflow" | "action" | "agent"

interface KindStep {
  icon: LucideIcon
  /** Name of the type in the first step. */
  label: string
  /** One line on the type in the first step. */
  summary: string
  /** Heading and line under it once the type is chosen. */
  title: string
  description: string
}

const KIND_ORDER: CandidateKind[] = ["workflow", "action", "agent"]

const KIND_STEPS: Record<CandidateKind, KindStep> = {
  workflow: {
    icon: WorkflowIcon,
    label: "Workflow",
    summary: "Run a workflow from this workspace.",
    title: "Add a workflow",
    description: "Choose the workflow this response action runs.",
  },
  action: {
    icon: ZapIcon,
    label: "Action",
    summary: "Run a single action from the registry.",
    title: "Add an action",
    description: "Choose the action this response action runs.",
  },
  agent: {
    icon: MousePointerClickIcon,
    label: "Agent",
    summary: "Give an agent a prompt to carry out.",
    title: "Add an agent",
    description:
      "The agent starts a session with this prompt. Read the case, task, or comment it runs from with TRIGGER expressions.",
  },
}

/** Cap on rendered rows; the registry holds thousands of actions. */
const MAX_VISIBLE_CANDIDATES = 50

const AGENT_FORM_ID = "create-response-action-agent-form"

interface Candidate {
  key: string
  title: string
  subtitle: string | null
  searchText: string
  /** Registry action name; unset for workflows. */
  actionName?: string
  request: ResponseActionCreate
}

function errorDetail(error: ApiError): string {
  const body = error.body as { detail?: unknown } | undefined
  const detail = body?.detail
  if (typeof detail === "string") return detail
  if (detail && typeof detail === "object" && "message" in detail) {
    return String(detail.message)
  }
  return error.message
}

/** Header button that opens the dialog for adding a workflow, action or agent to response actions. */
export function CreateResponseActionButton() {
  const [open, setOpen] = useState(false)
  return (
    <>
      <Button
        variant="outline"
        size="sm"
        className="h-7 bg-background"
        onClick={() => setOpen(true)}
      >
        <Plus className="mr-1 h-3.5 w-3.5" />
        New response action
      </Button>
      {open ? <CreateResponseActionDialog open onOpenChange={setOpen} /> : null}
    </>
  )
}

/**
 * Dialog that adds a response action in two steps: choose whether it runs a
 * workflow, a registry action or an agent, then choose or describe the target.
 */
export function CreateResponseActionDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const workspaceId = useWorkspaceId()
  const router = useRouter()
  const [kind, setKind] = useState<CandidateKind | null>(null)
  const [search, setSearch] = useState("")
  const { workflows } = useWorkflowManager()
  const { registryActions } = useRegistryActions()
  const { responseActions } = useAllResponseActions(workspaceId)
  const { createResponseAction } = useResponseActionMutations(workspaceId)

  const [agent, setAgent] = useState<ResponseActionAgentValue>({
    agent: "",
    prompt: "",
  })
  const [agentError, setAgentError] = useState<string | null>(null)

  const candidates = useMemo<Candidate[]>(() => {
    if (kind === null || kind === "agent") {
      return []
    }
    if (kind === "workflow") {
      const added = new Set(responseActions.map((item) => item.workflow_id))
      return (workflows ?? [])
        .filter((workflow) => !added.has(workflow.id))
        .map((workflow) => ({
          key: workflow.id,
          title: workflow.title,
          subtitle: workflow.alias ?? null,
          searchText: `${workflow.title} ${workflow.alias ?? ""}`.toLowerCase(),
          request: { workflow_id: workflow.id },
        }))
    }
    const added = new Set(responseActions.map((item) => item.action_name))
    return (registryActions ?? [])
      .filter(
        (action) => !added.has(action.action) && !action.availability?.locked
      )
      .map((action) => ({
        key: action.action,
        title: action.default_title ?? action.name,
        subtitle: action.action,
        searchText:
          `${action.default_title ?? ""} ${action.action}`.toLowerCase(),
        actionName: action.action,
        request: { action_name: action.action },
      }))
  }, [kind, registryActions, responseActions, workflows])

  const query = search.trim().toLowerCase()
  const matches = useMemo(
    () =>
      query
        ? candidates.filter((candidate) => candidate.searchText.includes(query))
        : candidates,
    [candidates, query]
  )
  const visible = matches.slice(0, MAX_VISIBLE_CANDIDATES)

  function selectKind(next: CandidateKind | null) {
    setKind(next)
    setSearch("")
    setAgentError(null)
  }

  function handleAddAgent(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    let request: ResponseActionAgentValue
    try {
      request = parseResponseActionAgent(agent)
    } catch (e) {
      setAgentError(e instanceof Error ? e.message : "Invalid agent")
      return
    }
    setAgentError(null)
    create(request, request.agent)
  }

  function handleSelect(candidate: Candidate) {
    create(candidate.request, candidate.title)
  }

  function create(request: ResponseActionCreate, description: string) {
    createResponseAction.mutate(request, {
      onSuccess: (created) => {
        toast({ title: "Response action added", description })
        onOpenChange(false)
        // Open the new response action so its check and revert can be set.
        router.push(
          `/workspaces/${workspaceId}/response-actions?${RESPONSE_ACTION_EDIT_PARAM}=${created.id}`
        )
      },
      onError: (error) => {
        toast({
          title: "Failed to add response action",
          description: errorDetail(error),
          variant: "destructive",
        })
      },
    })
  }

  const step = kind ? KIND_STEPS[kind] : null

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md" className={kind === null ? "h-auto" : undefined}>
        <DialogHeader>
          <DialogTitle>{step?.title ?? "New response action"}</DialogTitle>
          <DialogDescription>
            {step?.description ??
              "Choose what case tasks and comment commands can run."}
          </DialogDescription>
        </DialogHeader>
        {kind === null ? (
          <DialogBody className="gap-0 p-0">
            <ul aria-label="Response action type" className="divide-y">
              {KIND_ORDER.map((option) => {
                const { icon: Icon, label, summary } = KIND_STEPS[option]
                return (
                  <li key={option}>
                    <button
                      type="button"
                      onClick={() => selectKind(option)}
                      className="group flex w-full items-center gap-3 px-4 py-3 text-left outline-none transition-colors hover:bg-muted/50 focus-visible:bg-muted/50"
                    >
                      <span className="flex size-8 shrink-0 items-center justify-center rounded-md border">
                        <Icon className="size-4 text-muted-foreground" />
                      </span>
                      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                        <span className="text-sm font-medium">{label}</span>
                        <span className="text-xs text-muted-foreground">
                          {summary}
                        </span>
                      </span>
                      <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground transition-colors group-hover:text-foreground" />
                    </button>
                  </li>
                )
              })}
            </ul>
          </DialogBody>
        ) : null}
        {kind === "agent" ? (
          <DialogBody>
            <form
              id={AGENT_FORM_ID}
              className="space-y-4"
              onSubmit={handleAddAgent}
              onKeyDown={submitOnModEnter}
            >
              <ResponseActionAgentFields
                value={agent}
                onChange={(value) => {
                  setAgent(value)
                  setAgentError(null)
                }}
                placeholder={RUN_PROMPT_PLACEHOLDER}
                idPrefix="create-response-action"
              />
              {agentError ? (
                <p className="text-xs text-destructive">{agentError}</p>
              ) : null}
            </form>
          </DialogBody>
        ) : null}
        {kind === "workflow" || kind === "action" ? (
          <Command
            shouldFilter={false}
            className="min-h-0 flex-1 rounded-none bg-transparent"
          >
            <CommandInput
              autoFocus
              value={search}
              onValueChange={setSearch}
              placeholder={
                kind === "workflow"
                  ? "Search workflows..."
                  : "Search actions..."
              }
            />
            <CommandList className="max-h-none min-h-0 flex-1">
              <CommandEmpty>
                {kind === "workflow"
                  ? "No workflows to add."
                  : "No actions to add."}
              </CommandEmpty>
              <CommandGroup>
                {visible.map((candidate) => (
                  <CommandItem
                    key={candidate.key}
                    value={candidate.key}
                    disabled={createResponseAction.isPending}
                    onSelect={() => handleSelect(candidate)}
                    className="gap-2"
                  >
                    {candidate.actionName ? (
                      getIcon(candidate.actionName, {
                        className: "size-5 shrink-0 rounded border",
                      })
                    ) : (
                      <WorkflowIcon className="size-4 shrink-0 text-muted-foreground" />
                    )}
                    <span className="truncate text-xs">{candidate.title}</span>
                    {candidate.subtitle ? (
                      <span className="ml-auto truncate font-mono text-[11px] text-muted-foreground">
                        {candidate.subtitle}
                      </span>
                    ) : null}
                  </CommandItem>
                ))}
              </CommandGroup>
              {matches.length > visible.length ? (
                <div className="px-3 py-2 text-xs text-muted-foreground">
                  Showing {visible.length} of {matches.length}. Search to narrow
                  the list.
                </div>
              ) : null}
            </CommandList>
          </Command>
        ) : null}
        {kind !== null ? (
          <DialogFooter className="justify-between">
            <Button
              variant="ghost"
              size="sm"
              className="gap-1.5 text-muted-foreground"
              onClick={() => selectKind(null)}
            >
              <ArrowLeftIcon className="size-3.5" />
              Back
            </Button>
            {kind === "agent" ? (
              <Button
                size="sm"
                type="submit"
                form={AGENT_FORM_ID}
                disabled={createResponseAction.isPending}
              >
                Add
              </Button>
            ) : null}
          </DialogFooter>
        ) : null}
      </DialogContent>
    </Dialog>
  )
}
