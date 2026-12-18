import { redirect } from "next/navigation"

/**
 * MCP servers moved into Integrations. Links that still point here, such as
 * the MCP OAuth callback, keep their query parameters.
 */
export default async function McpServersPage({
  params,
  searchParams,
}: {
  params: Promise<{ workspaceId: string }>
  searchParams: Promise<Record<string, string | string[] | undefined>>
}) {
  const { workspaceId } = await params
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(await searchParams)) {
    if (typeof value === "string") {
      query.set(key, value)
    } else if (value) {
      for (const item of value) query.append(key, item)
    }
  }
  if (!query.has("vendor")) {
    query.set("tab", "mcp")
  }
  const suffix = query.toString()
  redirect(`/workspaces/${workspaceId}/integrations?${suffix}`)
}
