import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { getCatalogModelMatch, type ModelMatchCandidateRead } from "@/client"
import {
  formatMatchPricingSummary,
  type MatchableCatalogRow,
  ModelMatchPickerDialog,
  ModelMatchStatusRow,
} from "@/components/organization/model-match-picker-dialog"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  ...jest.requireActual("@/client"),
  getCatalogModelMatch: jest.fn(),
}))

const ANTHROPIC_CANDIDATE: ModelMatchCandidateRead = {
  match_id: "anthropic:claude-sonnet-4-6",
  base_model: "anthropic/claude-sonnet-4-6",
  provider_slug: "anthropic",
  provider_name: "Anthropic",
  provider_model_id: "claude-sonnet-4-6",
  name: "Claude Sonnet 4.6",
  score: 1.0,
  input_cost_per_token: 3e-6,
  output_cost_per_token: 15e-6,
  has_long_context_pricing: true,
  max_input_tokens: 200000,
  max_output_tokens: 64000,
  reasoning_levels: ["off", "low", "medium", "high", "max"],
}

const BEDROCK_CANDIDATE: ModelMatchCandidateRead = {
  match_id: "amazon-bedrock:us.anthropic.claude-sonnet-4-6-v1:0",
  base_model: "anthropic/claude-sonnet-4-6",
  provider_slug: "amazon-bedrock",
  provider_name: "Amazon Bedrock",
  provider_model_id: "us.anthropic.claude-sonnet-4-6-v1:0",
  name: "Claude Sonnet 4.6",
  score: 1.0,
  input_cost_per_token: 3.3e-6,
  output_cost_per_token: 16.5e-6,
  has_long_context_pricing: true,
  max_input_tokens: 200000,
  max_output_tokens: 64000,
  reasoning_levels: ["off", "low", "medium", "high", "max"],
}

function renderPicker(
  entry: MatchableCatalogRow,
  overrides: {
    onConfirm?: jest.Mock<Promise<void>, [string, string]>
    onClear?: jest.Mock<Promise<void>, [string]>
    onOpenChange?: jest.Mock<void, [boolean]>
  } = {}
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const onConfirm =
    overrides.onConfirm ?? jest.fn().mockResolvedValue(undefined)
  const onClear = overrides.onClear ?? jest.fn().mockResolvedValue(undefined)
  const onOpenChange = overrides.onOpenChange ?? jest.fn()

  render(
    <QueryClientProvider client={queryClient}>
      <ModelMatchPickerDialog
        entry={entry}
        open
        onClear={onClear}
        onConfirm={onConfirm}
        onOpenChange={onOpenChange}
      />
    </QueryClientProvider>
  )

  return { onConfirm, onClear, onOpenChange }
}

beforeEach(() => {
  jest.clearAllMocks()
  jest.mocked(getCatalogModelMatch).mockResolvedValue({
    catalog_id: "cat-1",
    model_provider: "custom-model-provider",
    model_name: "claude-sonnet-4-6",
    matched_model_id: null,
    match_suggestions_dismissed: false,
    matched_entry: null,
    suggestions: [ANTHROPIC_CANDIDATE, BEDROCK_CANDIDATE],
  } as never)
})

describe("ModelMatchPickerDialog", () => {
  it("formats per-million pricing summaries and shows No price when unpriceable", () => {
    expect(formatMatchPricingSummary(ANTHROPIC_CANDIDATE)).toBe(
      "$3.00 in / $15 out per 1M"
    )
    expect(
      formatMatchPricingSummary({
        input_cost_per_token: null,
        output_cost_per_token: null,
      })
    ).toBe("No price")
    expect(
      formatMatchPricingSummary({
        input_cost_per_token: 3e-6,
        output_cost_per_token: null,
      })
    ).toBe("No price")
  })

  it("preselects the top suggestion without confirming until clicked", async () => {
    const user = userEvent.setup()
    const { onConfirm } = renderPicker({
      id: "cat-1",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id: null,
      match_suggestions_dismissed: false,
      matched_entry: null,
      suggested_match: ANTHROPIC_CANDIDATE,
    })

    const anthropicOption = await screen.findByRole("option", {
      name: /Anthropic.*\$3\.00 in \/ \$15 out per 1M/,
    })
    expect(anthropicOption).toHaveAttribute("aria-selected", "true")
    expect(onConfirm).not.toHaveBeenCalled()

    await user.click(screen.getByRole("button", { name: "Confirm match" }))

    await waitFor(() => {
      expect(onConfirm).toHaveBeenCalledWith(
        "cat-1",
        "anthropic:claude-sonnet-4-6"
      )
    })
  })

  it("does not preselect or badge a suggestion on a cleared row", async () => {
    renderPicker({
      id: "cat-1",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id: null,
      match_suggestions_dismissed: true,
      matched_entry: null,
      suggested_match: null,
    })

    const options = await screen.findAllByRole("option")
    expect(options).toHaveLength(2)
    for (const option of options) {
      expect(option).toHaveAttribute("aria-selected", "false")
    }
    expect(screen.queryByText("Suggested")).toBeNull()
    expect(screen.getByRole("button", { name: "Confirm match" })).toBeDisabled()
  })

  it("filters by provider rail and confirms a different provider entry", async () => {
    const user = userEvent.setup()
    const { onConfirm } = renderPicker({
      id: "cat-1",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id: null,
      match_suggestions_dismissed: false,
      matched_entry: null,
      suggested_match: ANTHROPIC_CANDIDATE,
    })

    await screen.findByRole("option", { name: /Amazon Bedrock/ })

    await user.click(screen.getByRole("button", { name: /Amazon Bedrock/ }))
    expect(screen.queryByRole("option", { name: /Anthropic/ })).toBeNull()

    const bedrockOption = screen.getByRole("option", {
      name: /Amazon Bedrock/,
    })
    await user.click(bedrockOption)
    await user.click(screen.getByRole("button", { name: "Confirm match" }))

    await waitFor(() => {
      expect(onConfirm).toHaveBeenCalledWith(
        "cat-1",
        "amazon-bedrock:us.anthropic.claude-sonnet-4-6-v1:0"
      )
    })
  })

  it("shows Clear match for an already-matched entry and disables Confirm when unchanged", async () => {
    const user = userEvent.setup()
    const { onClear } = renderPicker({
      id: "cat-1",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id: "anthropic:claude-sonnet-4-6",
      match_suggestions_dismissed: false,
      matched_entry: ANTHROPIC_CANDIDATE,
      suggested_match: null,
    })

    await screen.findByRole("option", { name: /Anthropic/ })
    expect(screen.getByRole("button", { name: "Confirm match" })).toBeDisabled()

    await user.click(screen.getByRole("button", { name: "Clear match" }))
    await waitFor(() => {
      expect(onClear).toHaveBeenCalledWith("cat-1")
    })
  })

  it("shows an unavailable stored match clearly in both the row and dialog", async () => {
    const onOpenMatchPicker = jest.fn()
    const unavailableRow: MatchableCatalogRow = {
      id: "cat-gone",
      model_provider: "custom-model-provider",
      model_name: "legacy-alias",
      matched_model_id: "retired-provider:retired-model",
      match_suggestions_dismissed: false,
      matched_entry: null,
      suggested_match: null,
    }

    render(
      <ModelMatchStatusRow
        disabled={false}
        model={unavailableRow}
        onOpenMatchPicker={onOpenMatchPicker}
      />
    )
    expect(
      screen.getByText(/Matched model unavailable.*no price or inherited facts/)
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Choose match" })
    ).toBeInTheDocument()

    renderPicker(unavailableRow)
    await screen.findByRole("option", { name: /Anthropic/ })
    expect(
      screen.getByText(
        /Previously matched entry \(retired-provider:retired-model\) is no longer in the bundled catalog/
      )
    ).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Confirm match" })).toBeDisabled()
    expect(
      screen.getByRole("button", { name: "Clear match" })
    ).not.toBeDisabled()
  })
})
