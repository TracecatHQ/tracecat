/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen } from "@testing-library/react"
import type { ResponseActionRead } from "@/client"
import { ResponseActionAgentDialog } from "@/components/response-actions/response-action-agent-dialog"
import { RESPONSE_ACTION_PROMPT_MAX_LENGTH } from "@/components/response-actions/response-action-agent-fields"

const mockMutate = jest.fn()

jest.mock("@/hooks/use-response-actions", () => ({
  useResponseActionMutations: () => ({
    updateResponseActionAgent: { mutate: mockMutate, isPending: false },
  }),
}))

jest.mock("@/hooks/use-agent-presets", () => ({
  useAgentPresets: () => ({ presets: [], presetsIsLoading: false }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-test",
}))

jest.mock("@/components/editor/expression-input", () => ({
  ExpressionTextArea: ({
    value,
    onChange,
  }: {
    value: string
    onChange: (value: string) => void
  }) => (
    <textarea
      aria-label="Prompt"
      value={value}
      onChange={(event) => onChange(event.target.value)}
    />
  ),
}))

const RESPONSE_ACTION = {
  id: "response-action-1",
  title: "Delete database",
  agent: "rds-operator",
  agent_name: "Rds operator",
  prompt: "Delete the database.",
} as ResponseActionRead

describe("ResponseActionAgentDialog", () => {
  beforeEach(() => {
    mockMutate.mockClear()
  })

  it("saves on Ctrl+Enter and on Cmd+Enter, not on Enter", () => {
    render(
      <ResponseActionAgentDialog
        responseAction={RESPONSE_ACTION}
        onClose={jest.fn()}
      />
    )
    const prompt = screen.getByLabelText("Prompt")

    fireEvent.keyDown(prompt, { key: "Enter" })
    expect(mockMutate).not.toHaveBeenCalled()

    fireEvent.keyDown(prompt, { key: "Enter", ctrlKey: true })
    fireEvent.keyDown(prompt, { key: "Enter", metaKey: true })
    expect(mockMutate).toHaveBeenCalledTimes(2)
    expect(mockMutate).toHaveBeenLastCalledWith(
      {
        responseActionId: "response-action-1",
        agent: "rds-operator",
        prompt: "Delete the database.",
      },
      expect.anything()
    )
  })

  it("saves from the Save button", () => {
    render(
      <ResponseActionAgentDialog
        responseAction={RESPONSE_ACTION}
        onClose={jest.fn()}
      />
    )
    fireEvent.click(screen.getByRole("button", { name: "Save" }))
    expect(mockMutate).toHaveBeenCalledTimes(1)
  })

  it("clears the prompt error once the prompt is typed", () => {
    render(
      <ResponseActionAgentDialog
        responseAction={RESPONSE_ACTION}
        onClose={jest.fn()}
      />
    )
    const prompt = screen.getByLabelText("Prompt")

    fireEvent.change(prompt, { target: { value: "" } })
    fireEvent.click(screen.getByRole("button", { name: "Save" }))
    expect(screen.getByText("Enter a prompt")).toBeInTheDocument()
    expect(mockMutate).not.toHaveBeenCalled()

    fireEvent.change(prompt, { target: { value: "Delete it." } })
    expect(screen.queryByText("Enter a prompt")).not.toBeInTheDocument()
  })

  it("takes the prompt limit from the API schema", () => {
    expect(RESPONSE_ACTION_PROMPT_MAX_LENGTH).toBe(20000)
  })
})
