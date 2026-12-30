import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { HypothesisCardsView } from "@/components/cases/hypothesis-cards-view"
import {
  useHypothesisCardMutations,
  useHypothesisCards,
  useMitreCatalog,
} from "@/hooks/use-hypothesis-cards"

jest.mock("@/hooks/use-hypothesis-cards", () => ({
  useHypothesisCards: jest.fn(),
  useHypothesisCardMutations: jest.fn(),
  useMitreCatalog: jest.fn(),
}))
jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "ws-1",
}))

const mockCards = jest.mocked(useHypothesisCards)
const mockMutations = jest.mocked(useHypothesisCardMutations)
const mockCatalog = jest.mocked(useMitreCatalog)
const updateCard = jest.fn()

const BUILTIN = {
  id: "card-1",
  slug: "encoded-command",
  title: "Encoded command line",
  description: "A shell ran a base64 payload.",
  kind: "malicious",
  mitre_tactic: "execution",
  mitre_technique: "T1059",
  level: "high",
  enabled: true,
  source: "builtin",
}
const CUSTOM = {
  ...BUILTIN,
  id: "card-2",
  slug: "team-rule",
  title: "Team rule",
  source: "custom",
}

beforeEach(() => {
  jest.clearAllMocks()
  updateCard.mockResolvedValue({})
  mockCards.mockReturnValue({
    cardsPage: { items: [BUILTIN, CUSTOM], next_cursor: null, total: 66 },
    cardsIsLoading: false,
    cardsError: null,
  } as unknown as ReturnType<typeof useHypothesisCards>)
  mockMutations.mockReturnValue({
    createCard: jest.fn(),
    updateCard,
    deleteCard: jest.fn(),
    isCreating: false,
    isUpdating: false,
    isDeleting: false,
  })
  mockCatalog.mockReturnValue({
    mitreCatalog: {
      version: "test",
      tactics: [{ key: "execution", id: "TA0002", name: "Execution" }],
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
  })
})

describe("HypothesisCardsView", () => {
  it("lists cards with their tactic, technique, level, and source", () => {
    render(<HypothesisCardsView />)
    const row = screen.getByText("Encoded command line").closest("tr")
    expect(row).not.toBeNull()
    const cells = within(row as HTMLElement)
    expect(cells.getByText("Execution")).toBeInTheDocument()
    expect(cells.getByText("T1059")).toBeInTheDocument()
    expect(cells.getByText("High")).toBeInTheDocument()
    expect(cells.getByText("Built-in")).toBeInTheDocument()
  })

  it("shows only the title in the title cell", () => {
    render(<HypothesisCardsView />)
    expect(screen.getByText("Encoded command line")).toBeInTheDocument()
    expect(
      screen.queryByText("A shell ran a base64 payload.")
    ).not.toBeInTheDocument()
  })

  it("toggles a built-in card and only lets its menu mark it decisive", async () => {
    render(<HypothesisCardsView />)
    await userEvent.click(
      screen.getByRole("switch", { name: "Enable Encoded command line" })
    )
    expect(updateCard).toHaveBeenCalledWith({
      cardId: "card-1",
      requestBody: { enabled: false },
    })
    await userEvent.click(
      screen.getByRole("button", {
        name: "Open menu for Encoded command line",
      })
    )
    expect(
      screen.queryByRole("menuitem", { name: "Edit" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("menuitem", { name: "Delete" })
    ).not.toBeInTheDocument()
    await userEvent.click(
      screen.getByRole("menuitem", { name: "Mark as decisive" })
    )
    expect(updateCard).toHaveBeenLastCalledWith({
      cardId: "card-1",
      requestBody: { level: "decisive" },
    })
  })

  it("offers edit and delete on a custom card", async () => {
    render(<HypothesisCardsView />)
    await userEvent.click(
      screen.getByRole("button", { name: "Open menu for Team rule" })
    )
    expect(screen.getByRole("menuitem", { name: "Edit" })).toBeInTheDocument()
    expect(screen.getByRole("menuitem", { name: "Delete" })).toBeInTheDocument()
  })

  it("opens a drawer with the full card when a row is clicked", async () => {
    mockCards.mockReturnValue({
      cardsPage: {
        items: [
          {
            ...BUILTIN,
            log_source: "Process creation",
            false_positives: ["Installer scripts"],
            reference: "https://example.com/rule",
          },
          { ...CUSTOM, reference: "javascript:alert(1)" },
        ],
        next_cursor: null,
        total: 2,
      },
      cardsIsLoading: false,
      cardsError: null,
    } as unknown as ReturnType<typeof useHypothesisCards>)
    render(<HypothesisCardsView />)
    await userEvent.click(screen.getByText("Encoded command line"))
    const drawer = screen.getByRole("dialog")
    expect(drawer).toHaveTextContent("A shell ran a base64 payload.")
    expect(drawer).toHaveTextContent("T1059 Command and Scripting Interpreter")
    expect(drawer).toHaveTextContent("Process creation")
    expect(drawer).toHaveTextContent("Installer scripts")
    expect(
      within(drawer).getByRole("link", { name: "https://example.com/rule" })
    ).toHaveAttribute("rel", "noopener noreferrer")
    expect(
      within(drawer).getByRole("button", { name: "Mark as decisive" })
    ).toBeInTheDocument()
  })

  it("renders a non-web reference as text and offers edit in the drawer", async () => {
    mockCards.mockReturnValue({
      cardsPage: {
        items: [{ ...CUSTOM, reference: "javascript:alert(1)" }],
        next_cursor: null,
        total: 1,
      },
      cardsIsLoading: false,
      cardsError: null,
    } as unknown as ReturnType<typeof useHypothesisCards>)
    render(<HypothesisCardsView />)
    const row = screen.getByText("Team rule").closest("tr")
    row?.focus()
    await userEvent.keyboard("{Enter}")
    const drawer = screen.getByRole("dialog")
    expect(drawer).toHaveTextContent("javascript:alert(1)")
    expect(within(drawer).queryByRole("link")).not.toBeInTheDocument()
    expect(
      within(drawer).getByRole("button", { name: "Edit" })
    ).toBeInTheDocument()
  })

  it("does not open the drawer from the switch or the row menu", async () => {
    render(<HypothesisCardsView />)
    await userEvent.click(
      screen.getByRole("switch", { name: "Enable Encoded command line" })
    )
    await userEvent.click(
      screen.getByRole("button", {
        name: "Open menu for Encoded command line",
      })
    )
    await userEvent.click(
      screen.getByRole("menuitem", { name: "Mark as decisive" })
    )
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
  })
})
