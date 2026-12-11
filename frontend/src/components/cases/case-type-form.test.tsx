import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { useState } from "react"
import type { CaseFieldReadMinimal } from "@/client"
import { CaseTypeForm } from "@/components/cases/case-type-form"
import type { CaseTypeDraft } from "@/lib/case-type-yaml"

jest.mock("@/components/editor/codemirror/code-editor", () => ({
  CodeEditor: ({
    value,
    onChange,
    placeholder,
  }: {
    value: string
    onChange?: (value: string) => void
    placeholder?: string
  }) => (
    <textarea
      aria-label={
        placeholder?.startsWith("- title: Notify owner")
          ? "Tasks YAML"
          : "Task groups YAML"
      }
      value={value}
      placeholder={placeholder}
      onChange={(event) => onChange?.(event.currentTarget.value)}
    />
  ),
}))

const FIELDS: CaseFieldReadMinimal[] = [
  {
    id: "sender_domain",
    name: "sender_domain",
    display_name: "Sender domain",
    type: "TEXT",
    description: "",
    nullable: true,
    default: null,
    reserved: false,
  },
]

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false
  Element.prototype.setPointerCapture = () => {}
  Element.prototype.releasePointerCapture = () => {}
  Element.prototype.scrollIntoView = () => {}
})

function createDraft(): CaseTypeDraft {
  return {
    ref: "phishing",
    name: "Phishing",
    description: null,
    icon: null,
    icon_color: null,
    definition: {
      fields: [],
      tables: [],
      task_groups: [],
      tasks: [],
    },
  }
}

function ControlledCaseTypeForm({
  initialDraft,
  fields = [],
  isEdit = false,
  onChange,
  onValidChange,
}: {
  initialDraft: CaseTypeDraft
  fields?: CaseFieldReadMinimal[]
  isEdit?: boolean
  onChange: (draft: CaseTypeDraft) => void
  onValidChange?: (valid: boolean) => void
}) {
  const [draft, setDraft] = useState(initialDraft)
  return (
    <CaseTypeForm
      draft={draft}
      onChange={(next) => {
        onChange(next)
        setDraft(next)
      }}
      onValidChange={onValidChange}
      isEdit={isEdit}
      fields={fields}
      tables={[]}
      responseActions={[]}
    />
  )
}

describe("CaseTypeForm", () => {
  it("calls onChange when the name changes", async () => {
    const user = userEvent.setup()
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    render(
      <ControlledCaseTypeForm
        initialDraft={createDraft()}
        onChange={onChange}
      />
    )

    const name = screen.getByRole("textbox", { name: "Name" })
    await user.clear(name)
    await user.type(name, "Credential theft")

    expect(onChange.mock.calls.at(-1)?.[0].name).toBe("Credential theft")
  })

  it("disables the reference while editing", () => {
    render(
      <ControlledCaseTypeForm
        initialDraft={createDraft()}
        isEdit
        onChange={jest.fn()}
      />
    )

    expect(screen.getByRole("textbox", { name: "Reference" })).toBeDisabled()
  })

  it("adds the field slug when its checkbox is selected", async () => {
    const user = userEvent.setup()
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    render(
      <ControlledCaseTypeForm
        initialDraft={createDraft()}
        fields={FIELDS}
        onChange={onChange}
      />
    )

    await user.click(
      screen.getByRole("checkbox", { name: /Sender domain sender_domain/ })
    )

    expect(onChange.mock.calls.at(-1)?.[0].definition.fields).toEqual([
      "sender_domain",
    ])
  })

  it("updates tasks from valid YAML", () => {
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    render(
      <ControlledCaseTypeForm
        initialDraft={createDraft()}
        onChange={onChange}
      />
    )

    fireEvent.change(screen.getByRole("textbox", { name: "Tasks YAML" }), {
      target: {
        value:
          "- title: Notify owner\n  priority: high\n  args:\n    channel: email",
      },
    })

    expect(onChange.mock.calls.at(-1)?.[0].definition.tasks).toEqual([
      {
        title: "Notify owner",
        priority: "high",
        args: { channel: "email" },
      },
    ])
  })

  it("shows invalid YAML without changing the draft", () => {
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    render(
      <ControlledCaseTypeForm
        initialDraft={createDraft()}
        onChange={onChange}
      />
    )

    fireEvent.change(screen.getByRole("textbox", { name: "Tasks YAML" }), {
      target: { value: "- title: [" },
    })

    expect(screen.getByText("Invalid YAML")).toBeInTheDocument()
    expect(onChange).not.toHaveBeenCalled()
  })

  it("requires a list for task YAML", () => {
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    render(
      <ControlledCaseTypeForm
        initialDraft={createDraft()}
        onChange={onChange}
      />
    )

    fireEvent.change(screen.getByRole("textbox", { name: "Tasks YAML" }), {
      target: { value: "title: Notify owner" },
    })

    expect(screen.getByText("Must be a list of tasks")).toBeInTheDocument()
    expect(onChange).not.toHaveBeenCalled()
  })

  it("rejects task YAML lists containing invalid task entries", () => {
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    render(
      <ControlledCaseTypeForm
        initialDraft={createDraft()}
        onChange={onChange}
      />
    )

    fireEvent.change(screen.getByRole("textbox", { name: "Tasks YAML" }), {
      target: { value: "- title: Notify owner\n  priority: urgent" },
    })

    expect(screen.getByText("Must be a list of tasks")).toBeInTheDocument()
    expect(onChange).not.toHaveBeenCalled()
  })

  it("rejects task group YAML lists containing invalid group entries", () => {
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    render(
      <ControlledCaseTypeForm
        initialDraft={createDraft()}
        onChange={onChange}
      />
    )

    fireEvent.change(
      screen.getByRole("textbox", { name: "Task groups YAML" }),
      {
        target: { value: "- title: Triage\n  tasks:\n    - 123" },
      }
    )

    expect(
      screen.getByText("Must be a list of task groups")
    ).toBeInTheDocument()
    expect(onChange).not.toHaveBeenCalled()
  })

  it("reports form validity across both task editors and recovers once both are valid", () => {
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    const onValidChange = jest.fn<void, [boolean]>()
    const initialDraft = createDraft()
    initialDraft.definition.tasks = [{ title: "Original task" }]
    render(
      <ControlledCaseTypeForm
        initialDraft={initialDraft}
        onChange={onChange}
        onValidChange={onValidChange}
      />
    )

    const tasksInput = screen.getByRole("textbox", { name: "Tasks YAML" })
    const groupsInput = screen.getByRole("textbox", {
      name: "Task groups YAML",
    })

    // Invalidate tasks
    fireEvent.change(tasksInput, {
      target: { value: "- title: Replacement task\n  priority: urgent" },
    })
    expect(onValidChange).toHaveBeenLastCalledWith(false)

    // Also invalidate task groups, then fix only tasks -> still invalid
    fireEvent.change(groupsInput, {
      target: { value: "- title: Triage\n  tasks:\n    - 123" },
    })
    fireEvent.change(tasksInput, {
      target: { value: "- title: Replacement task\n  priority: high" },
    })
    expect(onValidChange).toHaveBeenLastCalledWith(false)

    // Fix task groups -> valid again
    fireEvent.change(groupsInput, {
      target: { value: "- title: Triage\n  tasks:\n    - title: Check" },
    })
    expect(onValidChange).toHaveBeenLastCalledWith(true)
  })
})
