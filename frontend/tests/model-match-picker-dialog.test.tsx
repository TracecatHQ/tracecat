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
  reasoning_levels: ["off"],
}

function renderPicker(
  entry: MatchableCatalogRow,
  overrides: {
    onSaveOverride?: jest.Mock<Promise<void>, [string, string]>
    onClear?: jest.Mock<Promise<void>, [string]>
    onOpenChange?: jest.Mock<void, [boolean]>
  } = {}
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const onSaveOverride =
    overrides.onSaveOverride ?? jest.fn().mockResolvedValue(undefined)
  const onClear = overrides.onClear ?? jest.fn().mockResolvedValue(undefined)
  const onOpenChange = overrides.onOpenChange ?? jest.fn()

  render(
    <QueryClientProvider client={queryClient}>
      <ModelMatchPickerDialog
        entry={entry}
        open
        onClear={onClear}
        onSaveOverride={onSaveOverride}
        onOpenChange={onOpenChange}
      />
    </QueryClientProvider>
  )

  return { onSaveOverride, onClear, onOpenChange }
}

beforeEach(() => {
  jest.clearAllMocks()
  jest.mocked(getCatalogModelMatch).mockResolvedValue({
    catalog_id: "cat-1",
    model_provider: "custom-model-provider",
    model_name: "claude-sonnet-4-6",
    matched_model_id: null,
    match_source: "auto",
    cleared_by_user: false,
    override_unavailable: false,
    matched_entry: ANTHROPIC_CANDIDATE,
    suggestions: [ANTHROPIC_CANDIDATE, BEDROCK_CANDIDATE],
  } as never)
})

describe("ModelMatchPickerDialog", () => {
  it("formats estimated per-million pricing summaries including input-only embeddings", () => {
    expect(formatMatchPricingSummary(ANTHROPIC_CANDIDATE)).toBe(
      "est. $3.00 in / $15 out per 1M"
    )
    expect(
      formatMatchPricingSummary({
        input_cost_per_token: null,
        output_cost_per_token: null,
      })
    ).toBe("No price")
    expect(
      formatMatchPricingSummary({
        input_cost_per_token: 2e-8,
        output_cost_per_token: null,
      })
    ).toBe("est. $0.02 in per 1M")
  })

  it("marks auto-matched rows and allows clearing them to no price or overriding", async () => {
    const user = userEvent.setup()
    const onClearRow = jest.fn().mockResolvedValue(undefined)
    const onOpenPicker = jest.fn()
    const autoRow: MatchableCatalogRow = {
      id: "cat-1",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id:
        "anthropic|anthropic/claude-sonnet-4-6|claude-sonnet-4-6",
      matched_entry: ANTHROPIC_CANDIDATE,
      match_source: "auto",
      override_unavailable: false,
    }

    render(
      <ModelMatchStatusRow
        disabled={false}
        model={autoRow}
        onClearMatch={onClearRow}
        onOpenMatchPicker={onOpenPicker}
      />
    )
    expect(screen.getByText(/Auto-matched:/)).toBeInTheDocument()
    expect(
      screen.getByText(/est\. \$3\.00 in \/ \$15 out per 1M/)
    ).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull()
    expect(screen.getByRole("button", { name: "Change" })).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Clear" }))
    await waitFor(() => {
      expect(onClearRow).toHaveBeenCalledWith(autoRow)
    })
  })

  it("hides Clear when a row is already cleared to no price by the user", () => {
    const clearedRow: MatchableCatalogRow = {
      id: "cat-cleared",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id: null,
      matched_entry: null,
      match_source: "user",
      override_unavailable: false,
    }

    render(
      <ModelMatchStatusRow
        disabled={false}
        model={clearedRow}
        onClearMatch={jest.fn().mockResolvedValue(undefined)}
        onOpenMatchPicker={jest.fn()}
      />
    )
    expect(screen.getByText(/Set by you/)).toBeInTheDocument()
    expect(screen.getByText(/No price/)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull()
  })

  it("filters by provider rail, excludes off-only models from Reasoning tag, and saves an override", async () => {
    const user = userEvent.setup()
    const { onSaveOverride } = renderPicker({
      id: "cat-1",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id:
        "anthropic|anthropic/claude-sonnet-4-6|claude-sonnet-4-6",
      matched_entry: ANTHROPIC_CANDIDATE,
      match_source: "auto",
      override_unavailable: false,
    })

    const anthropicOption = await screen.findByRole("option", {
      name: /Anthropic.*est\. \$3\.00 in \/ \$15 out per 1M/,
    })
    expect(anthropicOption).toHaveTextContent("Reasoning")
    const bedrockBefore = screen.getByRole("option", {
      name: /Amazon Bedrock/,
    })
    expect(bedrockBefore).not.toHaveTextContent("Reasoning")

    await user.click(screen.getByRole("button", { name: /Amazon Bedrock/ }))
    expect(screen.queryByRole("option", { name: /Anthropic/ })).toBeNull()

    const bedrockOption = screen.getByRole("option", {
      name: /Amazon Bedrock/,
    })
    await user.click(bedrockOption)
    await user.click(screen.getByRole("button", { name: "Save override" }))

    await waitFor(() => {
      expect(onSaveOverride).toHaveBeenCalledWith(
        "cat-1",
        "amazon-bedrock:us.anthropic.claude-sonnet-4-6-v1:0"
      )
    })
  })

  it("shows Set by you, disables Save override when unchanged, and clears to no price", async () => {
    const user = userEvent.setup()
    jest.mocked(getCatalogModelMatch).mockResolvedValue({
      catalog_id: "cat-1",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id:
        "anthropic|anthropic/claude-sonnet-4-6|claude-sonnet-4-6",
      match_source: "user",
      cleared_by_user: false,
      override_unavailable: false,
      matched_entry: ANTHROPIC_CANDIDATE,
      suggestions: [ANTHROPIC_CANDIDATE, BEDROCK_CANDIDATE],
    } as never)

    const { onClear } = renderPicker({
      id: "cat-1",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id:
        "anthropic|anthropic/claude-sonnet-4-6|claude-sonnet-4-6",
      matched_entry: ANTHROPIC_CANDIDATE,
      match_source: "user",
      override_unavailable: false,
    })

    await screen.findByRole("option", { name: /Anthropic/ })
    expect(screen.getByText("Set by you")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Save override" })).toBeDisabled()

    await user.click(screen.getByRole("button", { name: "Clear (no price)" }))
    await waitFor(() => {
      expect(onClear).toHaveBeenCalledWith("cat-1")
    })
  })

  it("shows Your match is no longer in the catalog and prices nothing when a user override disappears", async () => {
    const onOpenMatchPicker = jest.fn()
    jest.mocked(getCatalogModelMatch).mockResolvedValue({
      catalog_id: "cat-gone",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id: "retired-provider|anthropic/claude-sonnet-4-6|old",
      match_source: "user",
      cleared_by_user: false,
      override_unavailable: true,
      matched_entry: null,
      suggestions: [ANTHROPIC_CANDIDATE, BEDROCK_CANDIDATE],
    } as never)

    const unavailableRow: MatchableCatalogRow = {
      id: "cat-gone",
      model_provider: "custom-model-provider",
      model_name: "claude-sonnet-4-6",
      matched_model_id: "retired-provider|anthropic/claude-sonnet-4-6|old",
      matched_entry: null,
      match_source: "user",
      override_unavailable: true,
    }

    render(
      <ModelMatchStatusRow
        disabled={false}
        model={unavailableRow}
        onOpenMatchPicker={onOpenMatchPicker}
      />
    )
    expect(
      screen.getByText(/Your match is no longer in the catalog/)
    ).toBeInTheDocument()
    expect(screen.getByText(/No price/)).toBeInTheDocument()
    expect(screen.queryByText(/Auto-matched:/)).toBeNull()
    expect(screen.getByRole("button", { name: "Change" })).toBeInTheDocument()

    renderPicker(unavailableRow)
    await screen.findByRole("option", { name: /Anthropic/ })
    expect(
      screen.getAllByText(
        /Your match is no longer in the catalog\. Pick a replacement or clear it\./
      ).length
    ).toBeGreaterThanOrEqual(1)
    expect(
      screen.getByRole("button", { name: "Clear (no price)" })
    ).not.toBeDisabled()
  })
})
