/**
 * @jest-environment jsdom
 */

import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  anchorToFormValues,
  type CaseDurationFormValues,
  createEmptyAnchorFormValues,
  formValuesToAnchor,
} from "@/components/cases/case-duration-anchors"
import { CaseDurationDialog } from "@/components/cases/case-duration-dialog"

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
  useWorkspaceAssignees: () => ({ assignees: [] }),
  useWorkspaceAssigneeFilterOptions: () => ({
    assignees: [],
    filterAssignees: [],
  }),
  useWorkspaceMembers: () => ({ members: [] }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

const mockCapabilities = { changeAnchors: true, isLoaded: true }
const mockCapabilityCalls: { enabled?: boolean }[] = []

jest.mock("@/hooks/use-case-duration-capabilities", () => ({
  useCaseDurationCapabilities: (
    _workspaceId: string | undefined,
    options: { enabled?: boolean } = {}
  ) => {
    mockCapabilityCalls.push(options)
    return { ...mockCapabilities }
  },
}))

afterEach(() => {
  mockCapabilities.changeAnchors = true
  mockCapabilities.isLoaded = true
  mockCapabilityCalls.length = 0
})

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

/** The first multi-select trigger in `region` showing `text`. */
function pickerTrigger(region: HTMLElement, text: string): HTMLElement {
  const trigger = within(region).getAllByText(text)[0]?.closest("button")
  if (!trigger) {
    throw new Error(`No picker showing ${text}`)
  }
  return trigger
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

it("never offers or sends the unknown actor type", async () => {
  const user = userEvent.setup()
  const onSubmit = renderDialog({
    ...initialValues,
    start: anchorToFormValues({
      kind: "change",
      field: "status",
      to_values: ["closed"],
      actor: { types: ["agent", "unknown"], via: [], overrides_only: false },
    }),
  })
  const from = screen.getByRole("region", { name: "From" })

  await user.click(pickerTrigger(from, "Agent"))
  expect(screen.getByRole("option", { name: "User" })).toBeInTheDocument()
  expect(
    screen.queryByRole("option", { name: "Unknown" })
  ).not.toBeInTheDocument()

  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalled())
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(formValuesToAnchor(values.start)).toMatchObject({
    actor: { types: ["agent"], via: [], overrides_only: false },
  })
})

it("clears a value picker without submitting the form", async () => {
  const user = userEvent.setup()
  // A valid form, so a stray submit would reach onSubmit.
  const onSubmit = renderDialog({
    ...initialValues,
    start: createEmptyAnchorFormValues(),
  })
  const to = screen.getByRole("region", { name: "To" })

  await user.click(pickerTrigger(to, "Closed"))
  await user.click(screen.getByRole("button", { name: "Clear selection" }))

  expect(
    screen.queryByRole("button", { name: "Clear selection" })
  ).not.toBeInTheDocument()
  expect(onSubmit).not.toHaveBeenCalled()

  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1))
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(values.end).toMatchObject({ field: "status", toValues: [] })
})

it("shows a stored occurrence type the picker doesn't list by its label", async () => {
  const user = userEvent.setup()
  const anchor = {
    kind: "event" as const,
    event_type: "comment_updated" as const,
    selection: "first" as const,
  }
  const onSubmit = renderDialog({
    ...initialValues,
    start: anchorToFormValues(anchor),
  })
  const from = screen.getByRole("region", { name: "From" })

  expect(within(from).getAllByRole("combobox")[0]).toHaveTextContent(
    "Comment Updated"
  )
  expect(within(from).queryByText(/legacy/)).not.toBeInTheDocument()
  expect(within(from).queryByText(/kept as is/)).not.toBeInTheDocument()

  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalled())
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(formValuesToAnchor(values.start)).toEqual({
    event_type: "comment_updated",
    selection: "first",
  })
})

it("labels a stored value-change event type as legacy", () => {
  renderDialog({
    ...initialValues,
    start: anchorToFormValues({
      kind: "event",
      event_type: "tag_added",
      filters: { tag_refs: ["phishing"] },
      selection: "first",
    }),
  })
  const from = screen.getByRole("region", { name: "From" })

  expect(within(from).getAllByRole("combobox")[0]).toHaveTextContent(
    "Tag added (legacy)"
  )
  expect(within(from).getByText(/kept as is/)).toBeInTheDocument()
})

it("offers task status values for any task's status", async () => {
  const user = userEvent.setup()
  renderDialog(initialValues)
  const from = screen.getByRole("region", { name: "From" })

  await user.click(within(from).getAllByRole("combobox")[0])
  await user.click(screen.getByRole("option", { name: "Any task's status" }))

  await user.click(pickerTrigger(from, "Any value"))
  expect(
    screen.getByRole("option", { name: "In progress" })
  ).toBeInTheDocument()
  expect(screen.getByRole("option", { name: "Blocked" })).toBeInTheDocument()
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

it("drops a hidden from-value when the membership direction changes", async () => {
  const user = userEvent.setup()
  const onSubmit = renderDialog({
    ...initialValues,
    start: anchorToFormValues({
      kind: "change",
      field: "sub_case:*",
      from_values: [false],
      to_values: [true],
    }),
  })
  const from = screen.getByRole("region", { name: "From" })

  await user.click(within(from).getByRole("combobox", { name: "Change" }))
  await user.click(screen.getByRole("option", { name: "Removed" }))
  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalled())
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(formValuesToAnchor(values.start)).toMatchObject({
    field: "sub_case:*",
    from_values: null,
    to_values: [false],
  })
})

it("offers only events until field changes are available", async () => {
  mockCapabilities.changeAnchors = false
  const user = userEvent.setup()
  const onSubmit = jest.fn()
  render(
    <CaseDurationDialog
      open
      onOpenChange={jest.fn()}
      onSubmit={onSubmit}
      title="Create duration"
      description="Track elapsed time"
      submitLabel="Create duration"
    />
  )
  const from = screen.getByRole("region", { name: "From" })
  const to = screen.getByRole("region", { name: "To" })

  expect(
    screen.queryByRole("button", { name: "Field change" })
  ).not.toBeInTheDocument()
  expect(within(from).getAllByRole("combobox")[0]).toHaveTextContent(
    "Case created"
  )
  const toEvent = within(to).getAllByRole("combobox")[0]
  expect(toEvent).toHaveTextContent("Case closed")
  expect(toEvent).not.toHaveTextContent("legacy")
  await user.click(toEvent)
  expect(screen.getByRole("option", { name: "Case reopened" })).toBeVisible()
  await user.keyboard("{Escape}")

  await user.type(screen.getByLabelText("Name"), "Time to close")
  await user.click(screen.getByRole("button", { name: "Create duration" }))

  await waitFor(() => expect(onSubmit).toHaveBeenCalled())
  const values = onSubmit.mock.calls[0][0] as CaseDurationFormValues
  expect(formValuesToAnchor(values.end)).toEqual({
    event_type: "case_closed",
    selection: "first",
  })
})

it("waits for the capability, then keeps edits when it changes", async () => {
  mockCapabilities.isLoaded = false
  mockCapabilities.changeAnchors = false
  const user = userEvent.setup()
  // A new element each time, so a rerender reads the capability again.
  const dialog = () => (
    <CaseDurationDialog
      open
      onOpenChange={jest.fn()}
      onSubmit={jest.fn()}
      title="Create duration"
      description="Track elapsed time"
      submitLabel="Create duration"
    />
  )
  const { rerender } = render(dialog())
  expect(screen.queryByLabelText("Name")).not.toBeInTheDocument()
  expect(screen.getByRole("button", { name: "Create duration" })).toBeDisabled()

  // The capability resolves: the form fills with its defaults once.
  mockCapabilities.isLoaded = true
  mockCapabilities.changeAnchors = true
  rerender(dialog())
  await user.type(await screen.findByLabelText("Name"), "Time to close")
  const to = screen.getByRole("region", { name: "To" })
  expect(within(to).getByText("Field")).toBeInTheDocument()

  // A later fetch with another value leaves the user's edits alone.
  mockCapabilities.changeAnchors = false
  rerender(dialog())
  expect(screen.getByLabelText("Name")).toHaveValue("Time to close")
})

it("fills an update from its values without waiting for the capability", () => {
  mockCapabilities.isLoaded = false
  renderDialog(initialValues)
  expect(screen.getByLabelText("Name")).toHaveValue("Time to resolution")
})

it("checks the capability only while open", () => {
  render(
    <CaseDurationDialog
      open={false}
      onOpenChange={jest.fn()}
      onSubmit={jest.fn()}
      title="Create duration"
      description="Track elapsed time"
      submitLabel="Create duration"
    />
  )
  expect(mockCapabilityCalls.length).toBeGreaterThan(0)
  expect(mockCapabilityCalls.every((call) => call.enabled === false)).toBe(true)
})
