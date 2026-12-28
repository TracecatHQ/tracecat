import { render, screen } from "@testing-library/react"
import { MentionHint } from "@/components/mentions/mention-hint"
import { MentionPopover } from "@/components/mentions/mention-popover"

describe("MentionPopover", () => {
  it("lists people above the agent lock when agents are not entitled", () => {
    render(
      <MentionPopover
        open
        kind="agent"
        caret={undefined}
        sections={[
          {
            section: "users",
            label: "People",
            items: [{ id: "user-1", kind: "user", label: "Synthetic Analyst" }],
          },
        ]}
        itemCount={1}
        activeIndex={0}
        isLoading={false}
        agentsLocked
        onSelect={jest.fn()}
      >
        <textarea />
      </MentionPopover>
    )

    expect(
      screen.getByRole("button", { name: "Synthetic Analyst" })
    ).toBeInTheDocument()
    expect(
      screen.getByText("Agent mentions are an Enterprise feature")
    ).toBeInTheDocument()
  })
})

describe("MentionHint", () => {
  it.each([
    ["enabled", "enabled", "Mention person or agent"],
    ["enabled", "unavailable", "Mention person"],
    ["unavailable", "locked", "Mention agent"],
  ] as const)(
    "with people %s and agents %s says %s",
    (users, agents, label) => {
      render(
        <MentionHint
          show
          users={users}
          agents={agents}
          workflows="unavailable"
        />
      )

      expect(screen.getByText(label)).toBeInTheDocument()
    }
  )
})
