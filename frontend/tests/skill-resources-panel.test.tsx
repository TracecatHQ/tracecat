import { fireEvent, render, screen } from "@testing-library/react"
import { parse } from "yaml"
import { SkillResourcesPanel } from "@/components/skills/skill-resources-panel"
import { toast } from "@/components/ui/use-toast"
import {
  MAX_SKILL_RESOURCES,
  readSkillFrontmatterResources,
  updateSkillFrontmatterResources,
} from "@/lib/skill-resources"

const CASE_ID = "00000000-0000-4000-8000-0000000000aa"

type MockPickedCase = { id: string; short_id: string }
let mockPickedCases: MockPickedCase[] = []

jest.mock("@/components/cases/case-sub-cases", () => ({
  CasePickerDialog: ({
    open,
    onConfirm,
  }: {
    open: boolean
    onConfirm: (items: MockPickedCase[]) => unknown
  }) =>
    open ? (
      <button type="button" onClick={() => onConfirm(mockPickedCases)}>
        Confirm cases
      </button>
    ) : null,
}))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))
jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))
jest.mock("@/lib/hooks", () => ({
  useListTables: () => ({
    tables: [
      { id: "t-1", name: "alerts" },
      { id: "t-2", name: "assets" },
    ],
  }),
  useGetCase: () => ({ caseData: { short_id: "CASE-0042" } }),
}))

beforeAll(() => {
  // cmdk scrolls the active item into view.
  Element.prototype.scrollIntoView = jest.fn()
})

const FRONTMATTER = [
  "name: triage",
  "# keep me",
  "metadata:",
  '  tools: ["core.cases.get_case"]',
  "  resources:",
  "    tables:",
  "      - name: alerts",
  "        access: write",
  "    cases:",
  `      - id: ${CASE_ID}`,
].join("\n")

describe("skill frontmatter resources", () => {
  it("reads tables and cases with default read access", () => {
    expect(
      readSkillFrontmatterResources(
        `metadata:\n  resources:\n    tables:\n      - name: alerts\n`
      )
    ).toEqual({
      valid: true,
      resources: { tables: [{ name: "alerts", access: "read" }], cases: [] },
    })
  })

  it.each([
    "    tables:\n      - id: x\n",
    "    tables: null\n",
    "    tables:\n",
    "    cases: null\n",
    "    tables:\n      - name: my-table\n",
  ])("rejects entries the backend model would reject: %j", (resources) => {
    expect(
      readSkillFrontmatterResources(`metadata:\n  resources:\n${resources}`)
        .valid
    ).toBe(false)
  })

  it.each([
    "000000000000400080000000000000AA",
    "{00000000-0000-4000-8000-0000000000AA}",
    "urn:uuid:00000000-0000-4000-8000-0000000000aa",
  ])("accepts case IDs the backend parses, canonicalized: %s", (id) => {
    const state = readSkillFrontmatterResources(
      `metadata:\n  resources:\n    cases:\n      - id: "${id}"\n`
    )
    expect(state).toEqual({
      valid: true,
      resources: { tables: [], cases: [{ id: CASE_ID, access: "read" }] },
    })
  })

  it("creates metadata.resources and keeps unrelated YAML", () => {
    const next = updateSkillFrontmatterResources(
      "name: triage # keep\nmetadata:\n  tools: []\n",
      { tables: [{ name: "alerts", access: "read" }], cases: [] }
    )
    expect(next).toContain("name: triage # keep")
    expect(parse(next).metadata).toEqual({
      tools: [],
      resources: { tables: [{ name: "alerts", access: "read" }] },
    })
  })
})

describe("SkillResourcesPanel", () => {
  it("lists declared tables by name and cases by number", () => {
    render(
      <SkillResourcesPanel
        workspaceId="ws"
        frontmatter={FRONTMATTER}
        onChange={jest.fn()}
      />
    )
    expect(screen.getByText("alerts")).toBeInTheDocument()
    expect(screen.getByText("CASE-0042")).toBeInTheDocument()
  })

  it("filters rows by table name or case number, and clearing restores them", () => {
    render(
      <SkillResourcesPanel
        workspaceId="ws"
        frontmatter={FRONTMATTER}
        onChange={jest.fn()}
      />
    )
    fireEvent.click(screen.getByRole("button", { name: "Search resources" }))
    const input = screen.getByRole("textbox", { name: "Filter resources" })

    fireEvent.change(input, { target: { value: "case-00" } })
    expect(screen.queryByText("alerts")).toBeNull()
    expect(screen.getByText("CASE-0042")).toBeInTheDocument()

    fireEvent.change(input, { target: { value: "ALE" } })
    expect(screen.getByText("alerts")).toBeInTheDocument()
    expect(screen.queryByText("CASE-0042")).toBeNull()

    fireEvent.change(input, { target: { value: "" } })
    expect(screen.getByText("alerts")).toBeInTheDocument()
    expect(screen.getByText("CASE-0042")).toBeInTheDocument()

    fireEvent.change(input, { target: { value: "ale" } })
    fireEvent.keyDown(input, { key: "Escape" })
    expect(
      screen.queryByRole("textbox", { name: "Filter resources" })
    ).toBeNull()
    expect(screen.getByText("CASE-0042")).toBeInTheDocument()
  })

  it("writes metadata.resources when a table is removed", () => {
    const onChange = jest.fn()
    render(
      <SkillResourcesPanel
        workspaceId="ws"
        frontmatter={FRONTMATTER}
        onChange={onChange}
      />
    )
    fireEvent.click(screen.getByRole("button", { name: "Remove alerts" }))

    const next: string = onChange.mock.calls[0][0]
    expect(next).toContain("# keep me")
    expect(parse(next).metadata).toEqual({
      tools: ["core.cases.get_case"],
      resources: { cases: [{ id: CASE_ID, access: "read" }] },
    })
  })

  it("adds a picked table with read access", async () => {
    const onChange = jest.fn()
    render(
      <SkillResourcesPanel
        workspaceId="ws"
        frontmatter={FRONTMATTER}
        onChange={onChange}
      />
    )
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), {
      key: "Enter",
    })
    fireEvent.click(await screen.findByRole("menuitem", { name: "Add table" }))
    // Already declared tables are not offered again.
    expect(screen.queryByRole("option", { name: "alerts" })).toBeNull()
    fireEvent.click(screen.getByRole("option", { name: "assets" }))

    expect(parse(onChange.mock.calls[0][0]).metadata.resources.tables).toEqual([
      { name: "alerts", access: "write" },
      { name: "assets", access: "read" },
    ])
  })

  it("adds picked cases with read access", async () => {
    mockPickedCases = [
      { id: "00000000-0000-4000-8000-0000000000bb", short_id: "CASE-0043" },
    ]
    const onChange = jest.fn()
    render(
      <SkillResourcesPanel
        workspaceId="ws"
        frontmatter={FRONTMATTER}
        onChange={onChange}
      />
    )
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), {
      key: "Enter",
    })
    fireEvent.click(await screen.findByRole("menuitem", { name: "Add case" }))
    fireEvent.click(screen.getByRole("button", { name: "Confirm cases" }))

    expect(parse(onChange.mock.calls[0][0]).metadata.resources.cases).toEqual([
      { id: CASE_ID, access: "read" },
      { id: "00000000-0000-4000-8000-0000000000bb", access: "read" },
    ])
    expect(toast).not.toHaveBeenCalled()
  })

  it("tells the user how many cases went over the cap", async () => {
    mockPickedCases = Array.from(
      { length: MAX_SKILL_RESOURCES + 1 },
      (_, i) => ({
        id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`,
        short_id: `CASE-${i + 1}`,
      })
    )
    const onChange = jest.fn()
    render(
      <SkillResourcesPanel
        workspaceId="ws"
        frontmatter={FRONTMATTER}
        onChange={onChange}
      />
    )
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), {
      key: "Enter",
    })
    fireEvent.click(await screen.findByRole("menuitem", { name: "Add case" }))
    fireEvent.click(screen.getByRole("button", { name: "Confirm cases" }))

    const cases = parse(onChange.mock.calls[0][0]).metadata.resources.cases
    expect(cases).toHaveLength(MAX_SKILL_RESOURCES)
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "2 cases were not added" })
    )
  })
})
