import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { HypothesisCardRead } from "@/client"
import { HypothesisCardsView } from "@/components/cases/hypothesis-cards-view"
import {
  useHypothesisCard,
  useHypothesisCardMutations,
  useHypothesisCards,
} from "@/hooks/use-hypothesis-cards"

const mockReplace = jest.fn()

jest.mock("next/navigation", () => ({
  useRouter: () => ({ replace: mockReplace }),
  usePathname: () => "/workspaces/ws-1/cases/hypotheses",
  useSearchParams: () => new URLSearchParams(),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

jest.mock("@/hooks/use-case-triage", () => ({
  useMitreCatalog: () => ({
    mitreCatalog: {
      tactics: [{ id: "execution", name: "Execution" }],
      techniques: [
        {
          id: "T1059",
          name: "Command and Scripting Interpreter",
          tactics: ["execution"],
        },
      ],
    },
    mitreCatalogIsLoading: false,
    mitreCatalogError: null,
  }),
}))

jest.mock("@/hooks/use-hypothesis-cards", () => ({
  useHypothesisCards: jest.fn(),
  useHypothesisCard: jest.fn(),
  useHypothesisCardMutations: jest.fn(),
}))

const mockUseCards = jest.mocked(useHypothesisCards)
const mockUseCard = jest.mocked(useHypothesisCard)
const mockMutations = jest.mocked(useHypothesisCardMutations)

const BUILTIN_CARD: HypothesisCardRead = {
  id: "00000000-0000-4000-8000-000000000001",
  slug: "tc_t1059_encoded_powershell",
  title: "Encoded PowerShell execution",
  description: "PowerShell launched with an encoded command.",
  guidance: "Decode the payload and inspect the parent process.",
  kind: "malicious",
  mitre_tactic: "execution",
  mitre_technique: "T1059",
  log_source: "windows / process_creation",
  false_positives: ["Legitimate IT management scripts"],
  entities: [],
  level: "high",
  source: "builtin",
  reference: null,
  created_at: "2027-01-01T00:00:00Z",
  updated_at: "2027-01-01T00:00:00Z",
}

const CUSTOM_BENIGN_CARD: HypothesisCardRead = {
  id: "00000000-0000-4000-8000-000000000002",
  slug: "edge_scanner",
  title: "Authorized edge vulnerability scanner",
  description: "Weekly external scan from our scanner CIDR.",
  guidance: "Confirm source IP is inside 203.0.113.0/24.",
  kind: "benign",
  mitre_tactic: null,
  mitre_technique: null,
  log_source: "firewall",
  false_positives: [],
  entities: ["203.0.113.0/24", "edge-scanner.corp.example"],
  level: "informational",
  source: "custom",
  reference: null,
  created_at: "2027-01-01T00:00:00Z",
  updated_at: "2027-01-01T00:00:00Z",
}

beforeEach(() => {
  jest.clearAllMocks()
  mockUseCards.mockReturnValue({
    cardsPage: {
      items: [BUILTIN_CARD, CUSTOM_BENIGN_CARD],
      next_cursor: null,
    },
    cardsIsLoading: false,
    cardsError: null,
  })
  mockUseCard.mockReturnValue({
    card: undefined,
    cardIsLoading: false,
    cardError: null,
  })
  mockMutations.mockReturnValue({
    createCard: jest.fn().mockResolvedValue(CUSTOM_BENIGN_CARD),
    updateCard: jest.fn().mockResolvedValue(CUSTOM_BENIGN_CARD),
    deleteCard: jest.fn().mockResolvedValue(undefined),
    isCreating: false,
    isUpdating: false,
    isDeleting: false,
  })
})

describe("HypothesisCardsView", () => {
  it("lists built-in and custom cards and hides edit/delete for built-in cards", async () => {
    render(<HypothesisCardsView />)

    expect(screen.getByText("Encoded PowerShell execution")).toBeInTheDocument()
    expect(
      screen.getByText("Authorized edge vulnerability scanner")
    ).toBeInTheDocument()

    await userEvent.click(screen.getByText("Encoded PowerShell execution"))
    expect(screen.getByText("Benign alternatives")).toBeInTheDocument()
    expect(
      screen.getByText("Legitimate IT management scripts")
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Edit" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Delete" })
    ).not.toBeInTheDocument()
  })

  it("shows entities and edit/delete controls for custom known-benign cards", async () => {
    render(<HypothesisCardsView />)

    await userEvent.click(
      screen.getByText("Authorized edge vulnerability scanner")
    )
    expect(screen.getByText("Matching entities")).toBeInTheDocument()
    expect(screen.getByText("203.0.113.0/24")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument()
  })
})
