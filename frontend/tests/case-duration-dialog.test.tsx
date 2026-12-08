/**
 * @jest-environment jsdom
 */

import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  anchorToFormValues,
  createEmptyAnchorFormValues,
  formValuesToAnchor,
} from "@/components/cases/case-duration-anchors"
import {
  CaseDurationDialog,
  type CaseDurationFormValues,
} from "@/components/cases/case-duration-dialog"

jest.mock("@/lib/hooks", () => ({
  useCaseDropdownDefinitions: () => ({ dropdownDefinitions: [] }),
  useCaseFields: () => ({
    caseFields: [
      { id: "first_reference", display_name: "Shared name", reserved: false },
      { id: "second_reference", display_name: "Shared name", reserved: false },
    ],
  }),
  useCaseTagCatalog: () => ({ caseTags: [] }),
}))

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceMembers: () => ({ members: [] }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false
  Element.prototype.setPointerCapture = () => {}
  Element.prototype.releasePointerCapture = () => {}
})

function renderDialog(
  initialValues: CaseDurationFormValues,
  onSubmit = jest.fn()
) {
  render(
    <CaseDurationDialog
      open
      onOpenChange={jest.fn()}
      onSubmit={onSubmit}
      title="Create duration"
      description="Track elapsed time"
      submitLabel="Create duration"
      initialValues={initialValues}
    />
  )
  return onSubmit
}

const initialValues: CaseDurationFormValues = {
  name: "Time to resolution",
  description: "",
  start: createEmptyAnchorFormValues({ kind: "change", field: "" }),
  end: createEmptyAnchorFormValues({
    kind: "change",
    field: "status",
    toValues: ["closed"],
  }),
}

it("distinguishes fields that share a display name", async () => {
  const user = userEvent.setup()
  renderDialog(initialValues)

  const from = screen.getByRole("region", { name: "From" })
  const fieldPicker = within(from).getAllByRole("combobox")[0]
  expect(fieldPicker).toHaveTextContent("Select field")
  await user.click(fieldPicker)

  const options = screen.getAllByRole("option", { name: /Shared name/ })
  expect(options).toHaveLength(2)
  expect(options[0]).toHaveTextContent("first_reference")
  expect(options[1]).toHaveTextContent("second_reference")
})

it("switches an anchor between a field change and an event", async () => {
  const user = userEvent.setup()
  const onSubmit = renderDialog({
    ...initialValues,
    start: createEmptyAnchorFormValues({
      kind: "change",
      field: "summary",
    }),
  })
  const from = screen.getByRole("region", { name: "From" })

  expect(within(from).getByText("Field")).toBeInTheDocument()
  expect(
    within(from).getByText("Matches any change to this field.")
  ).toBeInTheDocument()

  await user.click(within(from).getByRole("button", { name: "Event" }))

  expect(within(from).queryByText("Field")).not.toBeInTheDocument()
  expect(within(from).getAllByRole("combobox")[0]).toHaveTextContent(
    "Case created"
  )

  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalled())
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(values.start).toMatchObject({
    kind: "event",
    eventType: "case_created",
  })
  expect(values.end).toMatchObject({
    kind: "change",
    field: "status",
    toValues: ["closed"],
  })
})

it("shows from and to pickers for fields with known values", () => {
  renderDialog(initialValues)
  const to = screen.getByRole("region", { name: "To" })

  expect(within(to).getByText("From")).toBeInTheDocument()
  // The To picker shows the selected status.
  expect(within(to).getByText("Closed")).toBeInTheDocument()
})

it("offers ignoring creation values only for fields that have them", async () => {
  const user = userEvent.setup()
  const onSubmit = renderDialog({
    ...initialValues,
    start: createEmptyAnchorFormValues({
      kind: "change",
      field: "priority",
      ignoreCreation: true,
    }),
  })
  const from = screen.getByRole("region", { name: "From" })
  const to = screen.getByRole("region", { name: "To" })

  expect(
    within(from).getByRole("checkbox", {
      name: "Ignore values set at creation",
    })
  ).toBeChecked()
  // Status has no values set at creation.
  expect(
    within(to).queryByRole("checkbox", {
      name: "Ignore values set at creation",
    })
  ).not.toBeInTheDocument()

  await user.click(within(from).getAllByRole("combobox")[0])
  await user.click(screen.getByRole("option", { name: "Status" }))

  expect(
    within(from).queryByRole("checkbox", {
      name: "Ignore values set at creation",
    })
  ).not.toBeInTheDocument()

  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalled())
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(values.start).toMatchObject({ field: "status", ignoreCreation: false })
})

it("offers ignoring creation values for task attributes set at creation", async () => {
  const user = userEvent.setup()
  renderDialog(initialValues)
  const from = screen.getByRole("region", { name: "From" })
  const checkboxName = "Ignore values set at creation"

  await user.click(within(from).getAllByRole("combobox")[0])
  await user.click(screen.getByRole("option", { name: "Any task's priority" }))
  expect(
    within(from).getByRole("checkbox", { name: checkboxName })
  ).toBeInTheDocument()

  await user.click(within(from).getAllByRole("combobox")[0])
  await user.click(screen.getByRole("option", { name: "Any task's status" }))
  expect(
    within(from).queryByRole("checkbox", { name: checkboxName })
  ).not.toBeInTheDocument()
})

it("keeps ignore_creation on a converted task priority anchor", async () => {
  const user = userEvent.setup()
  // The API converts task_priority_changed anchors to this shape.
  const anchor = {
    kind: "change" as const,
    field: "task:*:priority",
    from_values: null,
    to_values: null,
    actor: null,
    ignore_creation: true,
    selection: "first" as const,
  }
  const onSubmit = renderDialog({
    ...initialValues,
    start: anchorToFormValues(anchor),
  })
  const from = screen.getByRole("region", { name: "From" })

  expect(
    within(from).getByRole("checkbox", {
      name: "Ignore values set at creation",
    })
  ).toBeChecked()

  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalled())
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(formValuesToAnchor(values.start)).toEqual(anchor)
})

it("keeps an unknown actor type through an unchanged save", async () => {
  const user = userEvent.setup()
  const onSubmit = renderDialog({
    ...initialValues,
    start: anchorToFormValues({
      kind: "change",
      field: "status",
      to_values: ["closed"],
      actor: { types: ["unknown"], via: [], overrides_only: false },
    }),
  })
  const from = screen.getByRole("region", { name: "From" })

  expect(within(from).getByText("Unknown")).toBeInTheDocument()

  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalled())
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(formValuesToAnchor(values.start)).toMatchObject({
    actor: { types: ["unknown"], via: [], overrides_only: false },
  })
})

it("describes attachment anchors converted from events", () => {
  renderDialog({
    ...initialValues,
    start: anchorToFormValues({
      kind: "change",
      field: "attachment:*",
      from_values: [null],
    }),
  })
  const from = screen.getByRole("region", { name: "From" })

  expect(
    within(from).getByText("Matches attachments being added.")
  ).toBeInTheDocument()
})

it("describes stored values on fields without a picker", () => {
  renderDialog({
    ...initialValues,
    start: anchorToFormValues({
      kind: "change",
      field: "summary",
      to_values: ["Resolved"],
    }),
  })
  const from = screen.getByRole("region", { name: "From" })

  expect(
    within(from).getByText("Matches changes from any value to Resolved.")
  ).toBeInTheDocument()
})
