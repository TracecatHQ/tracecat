/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import type { ReactNode } from "react"
import type {
  AssigneeChangedEventRead,
  CommentCreatedEventRead,
  CommentReplyDeletedEventRead,
  CommentReplyUpdatedEventRead,
  TaskAssigneeChangedEventRead,
  UserMentionedEventRead,
} from "@/client"
import { CASE_EVENT_SUGGESTIONS } from "@/components/builder/panel/case-event-suggestions"
import {
  CASE_EVENT_OPTIONS,
  getCaseEventOption,
} from "@/components/cases/case-duration-options"
import {
  AssigneeChangedEvent,
  CommentCreatedEvent,
  CommentReplyDeletedEvent,
  CommentReplyUpdatedEvent,
  TaskAssigneeChangedEvent,
  UserMentionedEvent,
} from "@/components/cases/cases-feed-event"
import { User } from "@/lib/auth"

jest.mock("@/components/user-hover-card", () => ({
  UserHoverCard: ({ children }: { user: User; children?: ReactNode }) => (
    <>{children}</>
  ),
}))

const actor = new User({
  id: "user-1",
  email: "owner@example.com",
  role: "admin",
  first_name: "Owner",
  last_name: "One",
  settings: {},
})

function buildCommentCreatedEvent(): CommentCreatedEventRead {
  return {
    type: "comment_created",
    comment_id: "comment-1",
    parent_id: null,
    thread_root_id: "comment-1",
    created_at: "2026-03-08T00:00:00Z",
    user_id: "user-1",
    wf_exec_id: null,
    actor: {
      actor_type: "user",
      actor_id: "user-1",
    },
  }
}

function buildReplyUpdatedEvent(): CommentReplyUpdatedEventRead {
  return {
    type: "comment_reply_updated",
    comment_id: "comment-2",
    parent_id: "comment-1",
    thread_root_id: "comment-1",
    created_at: "2026-03-08T00:00:00Z",
    user_id: "user-1",
    wf_exec_id: null,
    actor: {
      actor_type: "user",
      actor_id: "user-1",
    },
  }
}

function buildReplyDeletedEvent(): CommentReplyDeletedEventRead {
  return {
    type: "comment_reply_deleted",
    comment_id: "comment-2",
    parent_id: "comment-1",
    thread_root_id: "comment-1",
    delete_mode: "hard",
    created_at: "2026-03-08T00:00:00Z",
    user_id: "user-1",
    wf_exec_id: null,
    actor: {
      actor_type: "user",
      actor_id: "user-1",
    },
  }
}

describe("case feed comment events", () => {
  it("renders comment activity copy in the feed", () => {
    render(
      <div>
        <CommentCreatedEvent event={buildCommentCreatedEvent()} actor={actor} />
        <CommentReplyUpdatedEvent
          event={buildReplyUpdatedEvent()}
          actor={actor}
        />
        <CommentReplyDeletedEvent
          event={buildReplyDeletedEvent()}
          actor={actor}
          userMap={{}}
        />
      </div>
    )

    expect(screen.getByText("created a comment")).toBeInTheDocument()
    expect(screen.getByText("edited a reply")).toBeInTheDocument()
    expect(screen.getByText("deleted a reply")).toBeInTheDocument()
  })

  it("names the comment author when someone else deleted it", () => {
    const author = new User({
      id: "user-2",
      email: "author@example.com",
      role: "basic",
      first_name: "Author",
      last_name: "Two",
      settings: {},
    })
    render(
      <CommentReplyDeletedEvent
        event={{ ...buildReplyDeletedEvent(), author_id: author.id }}
        actor={actor}
        userMap={{ [author.id]: author }}
      />
    )

    expect(screen.getByText(/deleted a reply/)).toBeInTheDocument()
    expect(screen.getByText("Author Two")).toBeInTheDocument()
  })

  it("omits the author when the actor deleted their own comment", () => {
    render(
      <CommentReplyDeletedEvent
        event={{ ...buildReplyDeletedEvent(), author_id: actor.id }}
        actor={actor}
        userMap={{ [actor.id]: actor }}
      />
    )

    expect(screen.queryByText(/ by /)).not.toBeInTheDocument()
  })

  it("offers comment events in both trigger suggestions and duration options", () => {
    const suggestionValues = new Set(
      CASE_EVENT_SUGGESTIONS.map(({ value }) => value)
    )
    const durationValues = new Set(CASE_EVENT_OPTIONS.map(({ value }) => value))

    expect(suggestionValues).toContain("comment_created")
    expect(suggestionValues).toContain("comment_reply_deleted")
    expect(durationValues).toContain("comment_created")
    expect(durationValues).toContain("comment_reply_deleted")
    expect(getCaseEventOption("comment_reply_updated").label).toBe(
      "Comment Reply Updated"
    )
  })
})

describe("case feed assignee events", () => {
  const deletedUserId = "user-deleted"
  const base = {
    created_at: "2026-03-08T00:00:00Z",
    user_id: "user-1",
    wf_exec_id: null,
    actor: { actor_type: "user" as const, actor_id: "user-1" },
  }

  it("names an assignee who was deleted since as a deleted user", () => {
    const event: AssigneeChangedEventRead = {
      ...base,
      type: "assignee_changed",
      old: null,
      new: deletedUserId,
    }
    render(
      <AssigneeChangedEvent
        event={event}
        actor={actor}
        userMap={{ [actor.id]: actor }}
      />
    )
    expect(screen.getByText(/assigned the case to/)).toBeInTheDocument()
    expect(screen.getByText("Deleted user")).toBeInTheDocument()
  })

  it("still says a task was assigned when its assignee was deleted since", () => {
    const event: TaskAssigneeChangedEventRead = {
      ...base,
      type: "task_assignee_changed",
      task_id: "task-1",
      title: "Isolate host",
      old: null,
      new: deletedUserId,
    }
    const { container } = render(
      <TaskAssigneeChangedEvent
        event={event}
        actor={actor}
        userMap={{ [actor.id]: actor }}
      />
    )
    expect(container.textContent?.replace(/\s+/g, " ")).toContain(
      "assigned Isolate host to Deleted user"
    )
  })
})

describe("UserMentionedEvent", () => {
  it("names everyone the comment mentioned", () => {
    const event: UserMentionedEventRead = {
      type: "user_mentioned",
      comment_id: "comment-1",
      parent_id: null,
      thread_root_id: "comment-1",
      user_ids: ["user-2", "user-3"],
      created_at: "2026-03-08T00:00:00Z",
      user_id: "user-1",
      wf_exec_id: null,
      actor: { actor_type: "user", actor_id: "user-1" },
    }
    const person = (id: string, firstName: string) =>
      new User({
        id,
        email: `${id}@example.com`,
        role: "basic",
        first_name: firstName,
        last_name: "Analyst",
        settings: {},
      })

    const { container } = render(
      <UserMentionedEvent
        event={event}
        actor={actor}
        userMap={{
          "user-2": person("user-2", "Second"),
          "user-3": person("user-3", "Third"),
        }}
      />
    )

    expect(container).toHaveTextContent(
      "Owner One mentioned Second Analyst, Third Analyst in a comment"
    )
  })
})
