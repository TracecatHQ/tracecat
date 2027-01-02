import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { TriageSettingsView } from "@/components/cases/triage-settings-view"
import { useAgentPresets } from "@/hooks/use-agent-presets"
import {
  useCaseTriageSettings,
  useUpdateCaseTriageSettings,
} from "@/hooks/use-case-triage"

jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriageSettings: jest.fn(),
  useUpdateCaseTriageSettings: jest.fn(),
}))
jest.mock("@/hooks/use-agent-presets", () => ({
  useAgentPresets: jest.fn(),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

const mockSettings = jest.mocked(useCaseTriageSettings)
const mockUpdate = jest.mocked(useUpdateCaseTriageSettings)
const mockPresets = jest.mocked(useAgentPresets)
const updateTriageSettings = jest.fn()

function setSettings(overrides: Record<string, unknown> = {}) {
  mockSettings.mockReturnValue({
    triageSettings: {
      agent_preset_id: null,
      retriage_on_payload_change: true,
      search_past_cases: true,
      search_knowledge_enabled: true,
      auto_close_rules: [],
      ...overrides,
    },
    triageSettingsIsLoading: false,
    triageSettingsError: null,
  } as ReturnType<typeof useCaseTriageSettings>)
}

beforeEach(() => {
  jest.clearAllMocks()
  updateTriageSettings.mockResolvedValue({})
  mockUpdate.mockReturnValue({ updateTriageSettings, isUpdating: false })
  mockPresets.mockReturnValue({
    presets: [{ id: "preset-1", name: "Triage agent one" }],
    presetsIsLoading: false,
  } as unknown as ReturnType<typeof useAgentPresets>)
})

describe("TriageSettingsView", () => {
  it("saves a switch on change", async () => {
    setSettings()
    render(<TriageSettingsView />)
    await userEvent.click(
      screen.getByRole("switch", { name: "Re-triage on payload change" })
    )
    expect(updateTriageSettings).toHaveBeenCalledWith({
      retriage_on_payload_change: false,
    })
  })

  it("turns past case search off", async () => {
    setSettings()
    render(<TriageSettingsView />)
    await userEvent.click(
      screen.getByRole("switch", { name: "Search past cases" })
    )
    expect(updateTriageSettings).toHaveBeenCalledWith({
      search_past_cases: false,
    })
  })

  it("adds and removes auto-close rules", async () => {
    setSettings({
      auto_close_rules: [
        { verdict: "false_positive", min_confidence_bps: 9500 },
      ],
    })
    render(<TriageSettingsView />)
    expect(screen.getByLabelText("Rule 1 minimum confidence")).toHaveValue("95")
    await userEvent.click(screen.getByRole("button", { name: "Add rule" }))
    expect(updateTriageSettings).toHaveBeenLastCalledWith({
      auto_close_rules: [
        { verdict: "false_positive", min_confidence_bps: 9500 },
        { verdict: "benign", min_confidence_bps: 9900 },
      ],
    })
    await userEvent.click(screen.getByRole("button", { name: "Remove rule 1" }))
    expect(updateTriageSettings).toHaveBeenLastCalledWith({
      auto_close_rules: [],
    })
  })

  it("saves a cut-off in basis points and refuses one below 50%", async () => {
    setSettings({ malicious_min_confidence_bps: 9000 })
    render(<TriageSettingsView />)
    const input = screen.getByLabelText("Malicious cut-off")
    expect(input).toHaveValue("90")

    await userEvent.clear(input)
    await userEvent.type(input, "40{Enter}")
    expect(
      screen.getByText("Enter a number from 50 to 100.")
    ).toBeInTheDocument()
    expect(updateTriageSettings).not.toHaveBeenCalled()

    await userEvent.clear(input)
    await userEvent.type(input, "85.5{Enter}")
    expect(updateTriageSettings).toHaveBeenCalledWith({
      malicious_min_confidence_bps: 8550,
    })
  })

  it("picks needs-review verdicts with unknown always on", async () => {
    setSettings({ needs_review_verdicts: ["suspicious", "unknown"] })
    render(<TriageSettingsView />)
    expect(screen.getAllByRole("checkbox")).toHaveLength(4)
    const unknown = screen.getByRole("checkbox", {
      name: "Unknown needs review",
    })
    expect(unknown).toBeChecked()
    expect(unknown).toBeDisabled()

    await userEvent.click(
      screen.getByRole("checkbox", { name: "True positive needs review" })
    )
    expect(updateTriageSettings).toHaveBeenLastCalledWith({
      needs_review_verdicts: ["true_positive", "suspicious", "unknown"],
    })
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Suspicious needs review" })
    )
    expect(updateTriageSettings).toHaveBeenLastCalledWith({
      needs_review_verdicts: ["unknown"],
    })
  })

  it("shows the server's reason when a verdict conflicts with an auto-close rule", async () => {
    const detail =
      "Invalid triage settings: auto-close rule 1 (benign at 9500 bps) targets a needs-review verdict"
    updateTriageSettings.mockRejectedValue(
      Object.assign(new Error("Bad Request"), { body: { detail } })
    )
    setSettings({
      auto_close_rules: [{ verdict: "benign", min_confidence_bps: 9500 }],
    })
    render(<TriageSettingsView />)
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Benign needs review" })
    )
    expect(await screen.findByRole("alert")).toHaveTextContent(detail)
  })

  it("shows a refused auto-close rule under the rules", async () => {
    const detail =
      "Invalid triage settings: auto-close rule 1 (suspicious at 9900 bps) targets a needs-review verdict"
    updateTriageSettings.mockRejectedValue(
      Object.assign(new Error("Bad Request"), { body: { detail } })
    )
    setSettings()
    render(<TriageSettingsView />)
    await userEvent.click(screen.getByRole("button", { name: "Add rule" }))
    expect(await screen.findByRole("alert")).toHaveTextContent(detail)
  })
})
