import type { NotificationRead } from "@/client"

/** The app pages a notification may link to, by first path segment. */
const APP_LINK_PREFIXES = new Set(["workspaces", "organization"])

function decodeSegment(segment: string): string | null {
  try {
    return decodeURIComponent(segment)
  } catch {
    return null
  }
}

/**
 * Whether a notification link is a page of the Tracecat app.
 *
 * Applies the same rule as the server: only paths under `/workspaces/` and
 * `/organization/`, with every segment decoded and no empty or dot segments,
 * so the inbox never navigates to another site, an API route or another
 * service behind the proxy, even if a stored link slipped through.
 */
export function isAppLink(link: string): boolean {
  // Browsers drop tabs and newlines from URLs, so "/\t/host" means "//host".
  if (/[\s\u0000-\u001f\u007f\\]/u.test(link)) return false
  if (!link.startsWith("/")) return false
  const path = link.split("#", 1)[0].split("?", 1)[0]
  const segments = path.slice(1).split("/").map(decodeSegment)
  const last = segments.length - 1
  for (const [index, segment] of segments.entries()) {
    if (segment === null) return false
    if (segment === "" && index !== last) return false
    if (segment === "." || segment === "..") return false
    if (segment.includes("/") || segment.includes("\\")) return false
  }
  return segments.length > 1 && APP_LINK_PREFIXES.has(segments[0] ?? "")
}

/** Describe who sent a notification, e.g. "Alex Kim via a workflow". */
export function describeSender(
  item: Pick<NotificationRead, "actor_type" | "actor_name" | "actor_via">
): string {
  let sender: string
  switch (item.actor_type) {
    case "user":
      sender = item.actor_name ?? "A user"
      break
    case "agent":
      sender = item.actor_name ?? "An agent"
      break
    case "service_account":
      sender = item.actor_name ?? "A service account"
      break
    default:
      sender = "Tracecat"
  }
  if (item.actor_via === "workflow") return `${sender} via a workflow`
  if (item.actor_via === "mcp") return `${sender} via MCP`
  return sender
}

/** Initials of a sender's name, e.g. "Alex Kim" -> "AK". */
export function senderInitials(name: string): string {
  const words = name.trim().split(/\s+/).filter(Boolean)
  if (words.length === 0) return "?"
  return words
    .slice(0, 2)
    .map((word) => word.charAt(0).toUpperCase())
    .join("")
}

/** The largest count the Inbox badge shows before switching to "99+". */
export const MAX_UNREAD_BADGE_COUNT = 99

/** Format an unread count for the Inbox badge, capping it at "99+". */
export function formatUnreadCount(count: number): string {
  if (count > MAX_UNREAD_BADGE_COUNT) {
    return `${MAX_UNREAD_BADGE_COUNT}+`
  }
  return count.toString()
}

/** Describe an unread count for screen readers. */
export function describeUnreadCount(count: number): string {
  if (count === 0) {
    return "No unread notifications"
  }
  return `${count} unread notification${count === 1 ? "" : "s"}`
}
