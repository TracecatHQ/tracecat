import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { useEffect, useState } from "react"
import type { ScopeRead } from "@/client"
import { PermissionsEditor } from "@/components/rbac/permissions-editor"

jest.mock("@tanstack/react-virtual", () => ({
  useVirtualizer: ({
    count,
    estimateSize,
  }: {
    count: number
    estimateSize: (index: number) => number
  }) => ({
    getTotalSize: () => count * 40,
    getVirtualItems: () =>
      Array.from({ length: count }, (_, index) => ({
        index,
        key: index,
        size: estimateSize(index),
        start: index * 40,
      })),
  }),
}))

const baseScope = {
  description: null,
  source: "platform" as const,
  source_ref: null,
  organization_id: null,
  created_at: "",
  updated_at: "",
}

function toScope(name: string): ScopeRead {
  return {
    ...baseScope,
    id: name,
    name,
    resource: name.slice(0, name.lastIndexOf(":")),
    action: name.slice(name.lastIndexOf(":") + 1),
  }
}

function toActionScope(key: string): ScopeRead {
  return {
    ...baseScope,
    id: `action:${key}:execute`,
    name: `action:${key}:execute`,
    resource: "action",
    action: "execute",
    source_ref: key.includes("*") ? null : key,
  }
}

const SCOPES = [
  ...[
    "workflow:read",
    "workflow:create",
    "workflow:update",
    "workflow:delete",
    "workflow:execute",
    "workflow:terminate",
  ].map(toScope),
  toActionScope("*"),
  toActionScope("tools.okta.list_users"),
  toActionScope("tools.okta.suspend_user"),
  toActionScope("core.http_request"),
]

function renderEditor(initial: string[] = []) {
  const latest: { current: Set<string> } = { current: new Set(initial) }
  function Harness() {
    const [selected, setSelected] = useState(new Set(initial))
    useEffect(() => {
      latest.current = selected
    }, [selected])
    return (
      <PermissionsEditor
        scopes={SCOPES}
        selectedScopeIds={selected}
        onSelectedScopeIdsChange={setSelected}
      />
    )
  }
  render(<Harness />)
  return latest
}

describe("PermissionsEditor", () => {
  it("grants every workflow scope when Admin is picked", async () => {
    const user = userEvent.setup()
    const latest = renderEditor()

    await user.click(
      screen.getByRole("button", { name: "Workflows access: None" })
    )
    await user.click(screen.getByRole("menuitemradio", { name: /Admin/ }))

    expect([...latest.current].sort()).toEqual([
      "workflow:create",
      "workflow:delete",
      "workflow:execute",
      "workflow:read",
      "workflow:terminate",
      "workflow:update",
    ])
    expect(
      screen.getByRole("button", { name: "Workflows access: Admin" })
    ).toBeInTheDocument()
  })

  it("grants all actions through the wildcard scope", async () => {
    const user = userEvent.setup()
    const latest = renderEditor(["action:tools.okta.list_users:execute"])

    await user.click(
      screen.getByRole("button", { name: "Actions access: Selected" })
    )
    await user.click(screen.getByRole("menuitemradio", { name: /All actions/ }))

    expect([...latest.current]).toEqual(["action:*:execute"])
  })

  it("picks one integration's actions in the picker", async () => {
    const user = userEvent.setup()
    const latest = renderEditor()

    await user.click(
      screen.getByRole("button", { name: "Actions access: None" })
    )
    await user.click(screen.getByRole("menuitemradio", { name: /Selected/ }))
    const picker = await screen.findByRole("dialog", { name: "Choose actions" })
    await user.click(
      within(picker).getByRole("checkbox", { name: "All tools.okta actions" })
    )
    await user.click(within(picker).getByRole("button", { name: "Done" }))

    expect([...latest.current].sort()).toEqual([
      "action:tools.okta.list_users:execute",
      "action:tools.okta.suspend_user:execute",
    ])
  })

  it("does not submit the surrounding form on Enter in the filter", async () => {
    const user = userEvent.setup()
    const onSubmit = jest.fn((event: React.FormEvent) => event.preventDefault())
    function Harness() {
      const [selected, setSelected] = useState(new Set<string>())
      return (
        <form onSubmit={onSubmit}>
          <PermissionsEditor
            scopes={SCOPES}
            selectedScopeIds={selected}
            onSelectedScopeIdsChange={setSelected}
          />
          <button type="submit">Save</button>
        </form>
      )
    }
    render(<Harness />)

    await user.type(screen.getByLabelText("Filter scopes"), "workflow{Enter}")

    expect(onSubmit).not.toHaveBeenCalled()
  })

  it("keeps All when the picker closes with nothing picked", async () => {
    const user = userEvent.setup()
    const latest = renderEditor(["action:*:execute"])

    await user.click(
      screen.getByRole("button", { name: "Actions access: All actions" })
    )
    await user.click(screen.getByRole("menuitemradio", { name: /Selected/ }))
    const picker = await screen.findByRole("dialog", { name: "Choose actions" })
    await user.click(within(picker).getByRole("button", { name: "Done" }))

    expect([...latest.current]).toEqual(["action:*:execute"])
  })

  it("selects only the actions a search shows", async () => {
    const user = userEvent.setup()
    const latest = renderEditor()

    await user.click(
      screen.getByRole("button", { name: "Actions access: None" })
    )
    await user.click(screen.getByRole("menuitemradio", { name: /Selected/ }))
    const picker = await screen.findByRole("dialog", { name: "Choose actions" })
    await user.type(within(picker).getByLabelText("Search actions"), "suspend")
    await user.click(
      within(picker).getByRole("checkbox", { name: "All tools.okta actions" })
    )
    await user.click(within(picker).getByRole("button", { name: "Done" }))

    expect([...latest.current]).toEqual([
      "action:tools.okta.suspend_user:execute",
    ])
  })

  it("shows matching scopes while filtering", async () => {
    const user = userEvent.setup()
    renderEditor()

    await user.type(screen.getByLabelText("Filter scopes"), "terminate")

    expect(
      screen.getByRole("checkbox", { name: "workflow:terminate" })
    ).toBeInTheDocument()
  })
})
