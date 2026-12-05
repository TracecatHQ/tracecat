import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { useState } from "react"
import type { CaseFieldReadMinimal } from "@/client"
import { CaseTypeForm } from "@/components/cases/case-type-form"
import type { CaseTypeDraft } from "@/lib/case-type-yaml"

const FIELDS: CaseFieldReadMinimal[] = [
  {
    id: "sender_domain",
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
}: {
  initialDraft: CaseTypeDraft
  fields?: CaseFieldReadMinimal[]
  isEdit?: boolean
  onChange: (draft: CaseTypeDraft) => void
}) {
  const [draft, setDraft] = useState(initialDraft)
  return (
    <CaseTypeForm
      draft={draft}
      onChange={(next) => {
        onChange(next)
        setDraft(next)
      }}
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

  it("changes only the selected task priority", async () => {
    const user = userEvent.setup()
    const draft = createDraft()
    draft.definition.tasks = [
      { title: "Review", priority: "low", args: { keep: true } },
      { title: "Close", priority: "medium" },
    ]
    const onChange = jest.fn<void, [CaseTypeDraft]>()
    render(<ControlledCaseTypeForm initialDraft={draft} onChange={onChange} />)

    await user.click(
      screen.getByRole("combobox", { name: "Ungrouped task 1 priority" })
    )
    await user.click(screen.getByRole("option", { name: "Critical" }))

    const tasks = onChange.mock.calls.at(-1)?.[0].definition.tasks
    expect(tasks?.[0]).toEqual({
      title: "Review",
      priority: "critical",
      args: { keep: true },
    })
    expect(tasks?.[1]).toEqual({ title: "Close", priority: "medium" })
  })
})
