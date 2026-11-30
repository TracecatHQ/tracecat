import { expect, type Page, test } from "@playwright/test"
import type { WorkspacesListWorkspacesResponse } from "@/client"

function sidebarLink(page: Page, name: string) {
  return page
    .locator('[data-sidebar="sidebar"]')
    .getByRole("link", { name, exact: true })
    .first()
}

function casesPrefetch(page: Page) {
  return page.waitForResponse((response) => {
    const url = new URL(response.url())
    return (
      url.pathname.endsWith("/cases") &&
      url.searchParams.has("_rsc") &&
      response.request().headers()["next-router-prefetch"] === "1"
    )
  })
}

function onCases(url: URL): boolean {
  return url.pathname.endsWith("/cases") && !url.search
}

test.describe("case navigation", () => {
  test("Cases opens after a client-side view navigation", async ({
    page,
    request,
  }) => {
    const workspaces = await request.get("/api/workspaces")
    await expect(workspaces).toBeOK()
    const [workspace] =
      (await workspaces.json()) as WorkspacesListWorkspacesResponse
    const workspaceId = workspace.id
    const prefetched = casesPrefetch(page)
    await page.goto(`/workspaces/${workspaceId}/workflows`)
    await prefetched

    // Client-side navigation into a view, like a pinned view in the sidebar.
    await page.evaluate((href) => {
      const next = (window as { next?: { router?: { push(h: string): void } } })
        .next
      next?.router?.push(href)
    }, `/workspaces/${workspaceId}/cases?view=assigned_to_me`)
    await page.waitForURL(/[?&]view=assigned_to_me/)
    await expect(
      page.getByRole("button", { name: "Custom case views" })
    ).toBeVisible()

    await sidebarLink(page, "Cases").click()
    await page.waitForURL(onCases, { timeout: 5_000 })
    await sidebarLink(page, "Workflows").click()
    await page.waitForURL(/\/workflows$/)
    await sidebarLink(page, "Cases").click()
    await page.waitForURL(onCases, { timeout: 5_000 })
  })
})
