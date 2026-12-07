"use client"

import { MousePointerClickIcon, Plus, WorkflowIcon } from "lucide-react"
import { useMemo, useState } from "react"
import type { ApiError, ResponseActionCreate } from "@/client"
import { getIcon } from "@/components/icons"
import { RUN_PROMPT_PLACEHOLDER } from "@/components/response-actions/response-action-agent-dialog"
import {
  parseResponseActionAgent,
  ResponseActionAgentFields,
  type ResponseActionAgentValue,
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
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { toast } from "@/components/ui/use-toast"
import {
  useAllResponseActions,
  useResponseActionMutations,
} from "@/hooks/use-response-actions"
import { useRegistryActions, useWorkflowManager } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

type CandidateKind = "workflow" | "action" | "agent"

/** Cap on rendered rows; the registry holds thousands of actions. */
const MAX_VISIBLE_CANDIDATES = 50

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

/** Dialog that adds a workflow, registry action or agent as a response action. */
export function CreateResponseActionDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const workspaceId = useWorkspaceId()
  const [kind, setKind] = useState<CandidateKind>("workflow")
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
    if (kind === "agent") {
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

  function handleAddAgent() {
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
      onSuccess: () => {
        toast({ title: "Response action added", description })
        onOpenChange(false)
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

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>New response action</DialogTitle>
          <DialogDescription>
            Add a workflow, action or agent that case tasks and comment commands
            can run.
          </DialogDescription>
        </DialogHeader>
        <DialogBody>
          <Tabs
            value={kind}
            onValueChange={(value) => {
              setKind(value as CandidateKind)
              setSearch("")
            }}
          >
            <TabsList className="mb-3 h-8">
              <TabsTrigger value="workflow" className="text-xs">
                Workflows
              </TabsTrigger>
              <TabsTrigger value="action" className="text-xs">
                Actions
              </TabsTrigger>
              <TabsTrigger value="agent" className="gap-1.5 text-xs">
                <MousePointerClickIcon className="size-3.5" />
                Agents
              </TabsTrigger>
            </TabsList>
          </Tabs>
          {kind === "agent" ? (
            <div className="space-y-4">
              <ResponseActionAgentFields
                value={agent}
                onChange={setAgent}
                placeholder={RUN_PROMPT_PLACEHOLDER}
                idPrefix="create-response-action"
              />
              {agentError ? (
                <p className="text-xs text-destructive">{agentError}</p>
              ) : null}
            </div>
          ) : (
            <Command shouldFilter={false} className="rounded-md border">
              <CommandInput
                value={search}
                onValueChange={setSearch}
                placeholder={
                  kind === "workflow"
                    ? "Search workflows..."
                    : "Search actions..."
                }
              />
              <CommandList className="max-h-none">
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
                      <span className="truncate text-xs">
                        {candidate.title}
                      </span>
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
                    Showing {visible.length} of {matches.length}. Search to
                    narrow the list.
                  </div>
                ) : null}
              </CommandList>
            </Command>
          )}
        </DialogBody>
        {kind === "agent" ? (
          <DialogFooter>
            <Button
              size="sm"
              disabled={createResponseAction.isPending}
              onClick={handleAddAgent}
            >
              Add
            </Button>
          </DialogFooter>
        ) : null}
      </DialogContent>
    </Dialog>
  )
}
