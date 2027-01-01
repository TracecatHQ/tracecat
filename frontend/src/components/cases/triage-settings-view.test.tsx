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
      require_payload: false,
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
      screen.getByRole("switch", { name: "Require payload" })
    )
    expect(updateTriageSettings).toHaveBeenCalledWith({ require_payload: true })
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
})
