import { ChevronDownIcon } from "lucide-react"
import {
  createContext,
  type ReactNode,
  useContext,
  useLayoutEffect,
  useRef,
  useState,
} from "react"
import type { SessionChannelThread } from "@/client"
import {
  Message,
  MessageAvatar,
  MessageContent,
} from "@/components/ai-elements/message"
import {
  botMentions,
  ChannelMessageContext,
  channelMarkdownComponents,
  channelPerson,
  channelPersonClassName,
  channelSender,
  withChannelMentionNames,
} from "@/components/chat/channel-message-context"
import { SmoothResponse } from "@/components/chat/smooth-response"
import { SlackIcon } from "@/components/icons"
import { useChannelThreadChannel } from "@/hooks/use-agent-channel-bots"
import type { ChannelMessageData, MessageActor } from "@/lib/chat"
import { cn } from "@/lib/utils"
import { useOptionalWorkspaceId } from "@/providers/workspace-id"

/** The session's linked channel thread, which names where Slack messages came from. */
export const SessionChannelThreadContext =
  createContext<SessionChannelThread | null>(null)

/**
 * A user's message: its author, text, and a channel message's forwards and thread.
 * Earlier-thread lines that mention the bot come first, each as its own message;
 * the rest of the thread is agent context only.
 */
export function UserBubble(props: Parameters<typeof MessageBubble>[0]) {
  const { channelMessage } = props
  const botUserId = useContext(
    SessionChannelThreadContext
  )?.provider_bot_user_id
  if (!channelMessage || !botUserId) return <MessageBubble {...props} />
  return (
    <>
      {botMentions(channelMessage, botUserId).map((line, index) => (
        <MessageBubble
          key={index}
          text={withChannelMentionNames(line.text, channelMessage)}
          channelMessage={null}
          linksFrom={channelMessage}
          author={{
            ...(line.is_bot
              ? { name: line.author, linked: false }
              : channelPerson(channelMessage, line.author)),
            fromSlack: channelMessage.provider === "slack",
          }}
        />
      ))}
      <MessageBubble {...props} />
    </>
  )
}

/** One message: the recorded author names it; else a channel message's envelope sender. */
function MessageBubble({
  text,
  channelMessage,
  author,
  own = false,
  linksFrom = channelMessage,
}: {
  text: string
  channelMessage: ChannelMessageData | null
  /** The channel message whose links the text shows; an earlier-thread line borrows its parent's. */
  linksFrom?: ChannelMessageData | null
  author: MessageActor | null
  /** The viewer wrote this message. */
  own?: boolean
}) {
  // A recorded author (a linked sender) outranks the envelope's label.
  const actor = channelMessage
    ? author
      ? { ...author, fromSlack: channelMessage.provider === "slack" }
      : channelActor(channelMessage)
    : author
  const content = (
    <MessageContent variant="flat">
      {text && (
        <CollapsibleText>
          <SmoothResponse
            text={
              channelMessage
                ? withChannelMentionNames(text, channelMessage)
                : text
            }
            animate={false}
            components={
              linksFrom ? channelMarkdownComponents(linksFrom) : undefined
            }
          />
        </CollapsibleText>
      )}
      {channelMessage && <ChannelMessageContext message={channelMessage} />}
    </MessageContent>
  )
  if (own) {
    const fromSlack = channelMessage?.provider === "slack"
    return (
      <Message from="user" className="flex-col items-end gap-1">
        {fromSlack && <FromSlackLine />}
        {content}
      </Message>
    )
  }
  if (!actor) {
    return <Message from="user">{content}</Message>
  }
  return (
    <Message from="user" className="justify-start">
      <div className="flex min-w-0 flex-1 items-start gap-2.5">
        <MessageAvatar
          name={actor.name}
          aria-label={actor.name}
          badge={
            actor.fromSlack ? (
              <SlackIcon className="size-2.5" aria-hidden="true" />
            ) : undefined
          }
        />
        <div className="flex min-w-0 flex-1 flex-col items-start gap-1">
          <span className="text-sm leading-6 text-muted-foreground">
            <span className={channelPersonClassName(actor.linked)}>
              {actor.name}
            </span>
          </span>
          {content}
        </div>
      </div>
    </Message>
  )
}

/** Height a user message folds to; longer messages open with a toggle. */
export const COLLAPSED_MESSAGE_HEIGHT = 160

/** Folds long text to a few lines, with a toggle to read the rest. */
function CollapsibleText({ children }: { children: ReactNode }) {
  const contentRef = useRef<HTMLDivElement>(null)
  const [overflows, setOverflows] = useState(false)
  const [expanded, setExpanded] = useState(false)

  useLayoutEffect(() => {
    const content = contentRef.current
    if (!content) return
    const measure = () =>
      setOverflows(content.scrollHeight > COLLAPSED_MESSAGE_HEIGHT)
    measure()
    if (typeof ResizeObserver === "undefined") return
    const observer = new ResizeObserver(measure)
    observer.observe(content)
    return () => observer.disconnect()
  }, [])

  const collapsed = overflows && !expanded
  return (
    <div className="flex min-w-0 flex-col items-start gap-1">
      <div
        data-collapsed={collapsed ? "true" : undefined}
        className={cn(
          "w-full min-w-0",
          collapsed &&
            "overflow-hidden [mask-image:linear-gradient(to_bottom,black_60%,transparent)]"
        )}
        style={collapsed ? { maxHeight: COLLAPSED_MESSAGE_HEIGHT } : undefined}
        onFocus={collapsed ? () => setExpanded(true) : undefined}
      >
        <div ref={contentRef}>{children}</div>
      </div>
      {overflows ? (
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
          className="flex items-center gap-1 rounded-sm text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
        >
          {expanded ? "Show less" : "Show more"}
          <ChevronDownIcon
            className={cn(
              "size-3.5 transition-transform",
              expanded && "rotate-180"
            )}
          />
        </button>
      ) : null}
    </div>
  )
}

/** A channel message's sender, labelled by where they wrote from. */
function channelActor(message: ChannelMessageData): MessageActor {
  const sender = channelSender(message)
  return {
    name: sender.name,
    fromSlack: message.provider === "slack",
    linked: sender.linked,
  }
}

/** "From #channel" above the viewer's own Slack message; "From Slack" when unnamed. */
function FromSlackLine() {
  const thread = useContext(SessionChannelThreadContext)
  const workspaceId = useOptionalWorkspaceId()
  return (
    <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
      <SlackIcon className="size-3.5" aria-hidden="true" />
      {thread?.provider === "slack" && workspaceId ? (
        <ChannelName workspaceId={workspaceId} thread={thread} />
      ) : (
        "From Slack"
      )}
    </span>
  )
}

function ChannelName({
  workspaceId,
  thread,
}: {
  workspaceId: string
  thread: SessionChannelThread
}) {
  const channel = useChannelThreadChannel(workspaceId, thread)
  return channel ? `From #${channel.name}` : "From Slack"
}
