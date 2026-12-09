import type { CaseDurationAnchor_Output } from "@/client"
import {
  anchorFormSchema,
  anchorToFormValues,
  createEmptyAnchorFormValues,
  decodeChangeValue,
  encodeChangeValue,
  formValuesToAnchor,
  getAttachmentChange,
  getChangeValuePicker,
  isBuilderEventType,
  summarizeChangeAnchor,
} from "@/components/cases/case-duration-anchors"
import {
  buildChangeFieldGroups,
  type CaseDurationLookups,
  fieldHasCreationValues,
  formatChangeField,
  getChangeFieldLabel,
  type KnownChangeField,
  parseChangeField,
} from "@/components/cases/case-duration-fields"

const TAG_ID = "11111111-1111-4111-8111-111111111111"
const DROPDOWN_ID = "22222222-2222-4222-8222-222222222222"
const MEMBER_ID = "33333333-3333-4333-8333-333333333333"

const lookups: CaseDurationLookups = {
  tags: [{ id: TAG_ID, ref: "phishing", name: "Phishing" }],
  fields: [
    { id: "sender_domain", display_name: "Sender domain", reserved: false },
    { id: "created_at", display_name: "Created at", reserved: true },
  ],
  dropdowns: [
    {
      id: DROPDOWN_ID,
      name: "Team",
      options: [
        { id: "option-red", label: "Red", ref: "red", position: 0 },
        { id: "option-blue", label: "Blue", ref: "blue", position: 1 },
      ],
    },
  ],
  members: [
    {
      user_id: MEMBER_ID,
      email: "analyst@example.com",
      first_name: "Ada",
      last_name: "Analyst",
    },
  ],
}

describe("formValuesToAnchor", () => {
  it("builds a change anchor with values, nulls and an actor filter", () => {
    const anchor = formValuesToAnchor(
      createEmptyAnchorFormValues({
        kind: "change",
        field: "assignee",
        fromValues: [null],
        toValues: [MEMBER_ID],
        actorTypes: ["user"],
        actorVia: ["mcp"],
        overridesOnly: true,
        ignoreCreation: true,
        selection: "last",
      })
    )
    expect(anchor).toEqual({
      kind: "change",
      field: "assignee",
      from_values: [null],
      to_values: [MEMBER_ID],
      actor: { types: ["user"], via: ["mcp"], overrides_only: true },
      ignore_creation: true,
      selection: "last",
    })
  })

  it("omits empty value lists and an empty actor filter", () => {
    const anchor = formValuesToAnchor(
      createEmptyAnchorFormValues({ kind: "change", field: "summary" })
    )
    expect(anchor).toEqual({
      kind: "change",
      field: "summary",
      from_values: null,
      to_values: null,
      actor: null,
      ignore_creation: false,
      selection: "first",
    })
  })

  it("never sends ignore_creation for fields without creation values", () => {
    for (const field of ["status", "payload", `tag:${TAG_ID}`, "row:*"]) {
      expect(
        formValuesToAnchor(
          createEmptyAnchorFormValues({
            kind: "change",
            field,
            ignoreCreation: true,
          })
        )
      ).toMatchObject({ ignore_creation: false })
    }
    for (const field of ["field:sender_domain", "task:*:priority"]) {
      expect(
        formValuesToAnchor(
          createEmptyAnchorFormValues({
            kind: "change",
            field,
            ignoreCreation: true,
          })
        )
      ).toMatchObject({ ignore_creation: true })
    }
    expect(
      formValuesToAnchor(
        createEmptyAnchorFormValues({
          kind: "change",
          field: "task:*:status",
          ignoreCreation: true,
        })
      )
    ).toMatchObject({ ignore_creation: false })
  })

  it("keeps boolean tag values", () => {
    const anchor = formValuesToAnchor(
      createEmptyAnchorFormValues({
        kind: "change",
        field: `tag:${TAG_ID}`,
        toValues: [false],
      })
    )
    expect(anchor).toMatchObject({ to_values: [false], from_values: null })
  })

  it("builds an event anchor without filters", () => {
    expect(
      formValuesToAnchor(
        createEmptyAnchorFormValues({
          kind: "event",
          eventType: "comment_created",
          // Change fields left over from switching kinds are dropped.
          field: "status",
          toValues: ["closed"],
        })
      )
    ).toEqual({
      // No kind: API versions from before change anchors reject it.
      event_type: "comment_created",
      selection: "first",
    })
  })
})

describe("anchorToFormValues", () => {
  it("round-trips a change anchor", () => {
    const anchor: CaseDurationAnchor_Output = {
      kind: "change",
      field: "priority",
      from_values: null,
      to_values: ["high", null],
      actor: { types: ["agent"], via: ["workflow"] },
      ignore_creation: true,
      selection: "last",
    }
    const values = anchorToFormValues(anchor)
    expect(values).toMatchObject({
      kind: "change",
      field: "priority",
      fromValues: [],
      toValues: ["high", null],
      actorTypes: ["agent"],
      actorVia: ["workflow"],
      overridesOnly: false,
      ignoreCreation: true,
      selection: "last",
    })
    expect(formValuesToAnchor(values)).toEqual({
      kind: "change",
      field: "priority",
      from_values: null,
      to_values: ["high", null],
      actor: {
        types: ["agent"],
        via: ["workflow"],
        overrides_only: false,
      },
      ignore_creation: true,
      selection: "last",
    })
  })

  it("drops the unknown actor type, which the API rejects", () => {
    const anchor: CaseDurationAnchor_Output = {
      kind: "change",
      field: "status",
      actor: { types: ["agent", "unknown"], via: [], overrides_only: false },
    }
    const values = anchorToFormValues(anchor)
    expect(values.actorTypes).toEqual(["agent"])
    expect(formValuesToAnchor(values)).toMatchObject({
      actor: { types: ["agent"], via: [], overrides_only: false },
    })
    expect(
      anchorFormSchema.safeParse({ ...values, actorTypes: ["unknown"] }).success
    ).toBe(false)
  })

  it("keeps ignore_creation on a converted task priority anchor", () => {
    // The API converts task_priority_changed anchors to this shape.
    const anchor: CaseDurationAnchor_Output = {
      kind: "change",
      field: "task:*:priority",
      from_values: null,
      to_values: null,
      actor: null,
      ignore_creation: true,
      selection: "first",
    }
    expect(formValuesToAnchor(anchorToFormValues(anchor))).toEqual(anchor)
  })

  it("keeps an attachment anchor's null values", () => {
    const anchor: CaseDurationAnchor_Output = {
      kind: "change",
      field: "attachment:*",
      from_values: [null],
      to_values: null,
      selection: "first",
    }
    expect(formValuesToAnchor(anchorToFormValues(anchor))).toEqual({
      kind: "change",
      field: "attachment:*",
      from_values: [null],
      to_values: null,
      actor: null,
      ignore_creation: false,
      selection: "first",
    })
  })

  it("round-trips an occurrence event anchor", () => {
    const values = anchorToFormValues({
      kind: "event",
      event_type: "case_viewed",
      filters: {},
      selection: "first",
    })
    expect(values).toMatchObject({
      kind: "event",
      eventType: "case_viewed",
      legacyFilters: undefined,
    })
    expect(formValuesToAnchor(values)).toEqual({
      event_type: "case_viewed",
      selection: "first",
    })
  })

  it.each([
    "case_deleted",
    "comment_updated",
    "comment_reply_updated",
  ] as const)("round-trips a %s occurrence anchor unchanged", (eventType) => {
    expect(isBuilderEventType(eventType)).toBe(true)
    const anchor: CaseDurationAnchor_Output = {
      kind: "event",
      event_type: eventType,
      selection: "last",
    }
    expect(formValuesToAnchor(anchorToFormValues(anchor))).toEqual({
      event_type: eventType,
      selection: "last",
    })
  })

  it("keeps a legacy event anchor's filters until its type changes", () => {
    const values = anchorToFormValues({
      kind: "event",
      event_type: "tag_added",
      filters: { tag_refs: ["phishing"] },
      selection: "first",
    })
    expect(formValuesToAnchor(values)).toEqual({
      event_type: "tag_added",
      filters: { tag_refs: ["phishing"] },
      selection: "first",
    })
  })
})

describe("parseChangeField", () => {
  it("parses every kind of field key", () => {
    expect(parseChangeField("status")).toEqual({
      kind: "fixed",
      name: "status",
    })
    expect(parseChangeField("field:sender_domain")).toEqual({
      kind: "custom",
      ref: "sender_domain",
    })
    expect(parseChangeField(`tag:${TAG_ID}`)).toEqual({
      kind: "tag",
      id: TAG_ID,
    })
    expect(parseChangeField(`dropdown:${DROPDOWN_ID}`)).toEqual({
      kind: "dropdown",
      id: DROPDOWN_ID,
    })
    expect(parseChangeField("task:*:response_action_id")).toEqual({
      kind: "task",
      attribute: "response_action_id",
    })
    expect(parseChangeField("attachment:*")).toEqual({
      kind: "wildcard",
      item: "attachment",
    })
    expect(parseChangeField("sub_case:*")).toEqual({
      kind: "wildcard",
      item: "sub_case",
    })
  })

  it("treats malformed keys as unknown", () => {
    for (const raw of [
      "",
      "tag:",
      "field:",
      "task:*:bogus",
      "task:abc:status",
      "attachment",
      "note:*",
      "Status",
      "tag:not-a-uuid",
      "dropdown:not-a-uuid",
      "field:bad-ref!",
      "field:status\n",
      "attachment:*:extra",
    ]) {
      expect(parseChangeField(raw)).toEqual({ kind: "unknown", raw })
    }
  })

  it("formats parsed keys back to the same string", () => {
    const fields: KnownChangeField[] = [
      { kind: "fixed", name: "parent" },
      { kind: "custom", ref: "sender_domain" },
      { kind: "tag", id: TAG_ID },
      { kind: "dropdown", id: DROPDOWN_ID },
      { kind: "task", attribute: "title" },
      { kind: "wildcard", item: "row" },
    ]
    for (const field of fields) {
      expect(parseChangeField(formatChangeField(field))).toEqual(field)
    }
  })
})

describe("fieldHasCreationValues", () => {
  it("is true for fields case or task creation writes values for", () => {
    for (const field of [
      "priority",
      "severity",
      "verdict",
      "assignee",
      "summary",
      "description",
      "field:sender_domain",
      "task:*:title",
      "task:*:description",
      "task:*:priority",
      "task:*:assignee",
      "task:*:response_action_id",
      "task:*:default_trigger_values",
    ]) {
      expect(fieldHasCreationValues(field)).toBe(true)
    }
  })

  it("is false for every other field", () => {
    for (const field of [
      "status",
      "payload",
      "parent",
      `tag:${TAG_ID}`,
      `dropdown:${DROPDOWN_ID}`,
      "task:*:status",
      "task:*:workflow",
      "attachment:*",
      "row:*",
      "sub_case:*",
      "",
    ]) {
      expect(fieldHasCreationValues(field)).toBe(false)
    }
  })
})

describe("getAttachmentChange", () => {
  it("reads added and removed attachment anchors", () => {
    expect(getAttachmentChange("attachment:*", [null], null)).toBe("added")
    expect(getAttachmentChange("attachment:*", [], [null])).toBe("removed")
    expect(getAttachmentChange("attachment:*", null, null)).toBeNull()
    expect(getAttachmentChange("attachment:*", [null], [null])).toBeNull()
    expect(getAttachmentChange("row:*", [null], null)).toBeNull()
  })
})

describe("anchorFormSchema", () => {
  it("requires a field for a change anchor", () => {
    const result = anchorFormSchema.safeParse(
      createEmptyAnchorFormValues({ kind: "change", field: "" })
    )
    expect(result.success).toBe(false)
    expect(result.error?.issues[0]?.path).toEqual(["field"])
  })

  it("accepts an event anchor with no field", () => {
    expect(
      anchorFormSchema.safeParse(createEmptyAnchorFormValues()).success
    ).toBe(true)
  })
})

describe("getChangeValuePicker", () => {
  it("offers members and no one for the assignee", () => {
    expect(getChangeValuePicker("assignee", lookups)).toEqual({
      kind: "options",
      options: [
        { value: null, label: "No one" },
        { value: MEMBER_ID, label: "Ada Analyst" },
      ],
    })
  })

  it("offers a dropdown's options and none", () => {
    expect(getChangeValuePicker(`dropdown:${DROPDOWN_ID}`, lookups)).toEqual({
      kind: "options",
      options: [
        { value: null, label: "None" },
        { value: "option-red", label: "Red" },
        { value: "option-blue", label: "Blue" },
      ],
    })
  })

  it("uses added or removed for tags, rows and sub-cases", () => {
    expect(getChangeValuePicker(`tag:${TAG_ID}`).kind).toBe("membership")
    expect(getChangeValuePicker("row:*").kind).toBe("membership")
    expect(getChangeValuePicker("sub_case:*").kind).toBe("membership")
  })

  it("offers the case-level values for task status, priority and assignee", () => {
    expect(getChangeValuePicker("task:*:status")).toEqual({
      kind: "options",
      options: [
        { value: "todo", label: "To do" },
        { value: "in_progress", label: "In progress" },
        { value: "completed", label: "Completed" },
        { value: "blocked", label: "Blocked" },
      ],
    })
    expect(getChangeValuePicker("task:*:priority")).toEqual(
      getChangeValuePicker("priority")
    )
    expect(getChangeValuePicker("task:*:assignee", lookups)).toEqual(
      getChangeValuePicker("assignee", lookups)
    )
  })

  it("has no picker for free-text fields", () => {
    for (const field of [
      "summary",
      "description",
      "payload",
      "field:sender_domain",
      "task:*:title",
      "task:*:workflow",
      "attachment:*",
    ]) {
      expect(getChangeValuePicker(field).kind).toBe("none")
    }
  })
})

describe("field labels", () => {
  it("resolves tags, custom fields, dropdowns and task attributes", () => {
    expect(getChangeFieldLabel(`tag:${TAG_ID}`, lookups)).toBe("Tag: Phishing")
    expect(getChangeFieldLabel("field:sender_domain", lookups)).toBe(
      "Field: Sender domain"
    )
    expect(getChangeFieldLabel(`dropdown:${DROPDOWN_ID}`, lookups)).toBe(
      "Dropdown: Team"
    )
    expect(getChangeFieldLabel("task:*:response_action_id")).toBe(
      "Any task's response action"
    )
    expect(getChangeFieldLabel("parent")).toBe("Parent case")
  })

  it("falls back to the raw key for unknown items", () => {
    expect(getChangeFieldLabel(`tag:${TAG_ID}`)).toBe(`Tag: ${TAG_ID}`)
  })

  it("groups the fields a change anchor can name", () => {
    const groups = buildChangeFieldGroups(lookups)
    expect(groups.map((group) => group.label)).toEqual([
      "Case",
      "Custom fields",
      "Tags",
      "Dropdowns",
      "Tasks",
      "Other",
    ])
    // Reserved fields are left out.
    expect(groups[1]?.options).toEqual([
      {
        value: "field:sender_domain",
        label: "Sender domain",
        description: "sender_domain",
      },
    ])
    expect(groups[2]?.options).toEqual([
      { value: `tag:${TAG_ID}`, label: "Phishing" },
    ])
  })
})

describe("summarizeChangeAnchor", () => {
  it("names values, actors and creation handling", () => {
    expect(
      summarizeChangeAnchor(
        {
          kind: "change",
          field: "assignee",
          from_values: [null],
          to_values: [MEMBER_ID],
          actor: { types: ["user"], via: ["direct"], overrides_only: true },
          ignore_creation: true,
        },
        lookups
      )
    ).toEqual({
      field: "Assignee",
      title: "Assignee changed",
      attachmentChange: null,
      from: "No one",
      to: "Ada Analyst",
      actor: "User, directly, overrides only",
      ignoreCreation: true,
    })
  })

  it("labels tag changes as added or removed", () => {
    expect(
      summarizeChangeAnchor(
        { kind: "change", field: `tag:${TAG_ID}`, to_values: [true] },
        lookups
      )
    ).toMatchObject({ field: "Tag: Phishing", from: null, to: "Added" })
  })

  it("shows an empty-string value rather than nothing", () => {
    expect(
      summarizeChangeAnchor({
        kind: "change",
        field: "summary",
        from_values: [""],
      })
    ).toMatchObject({ from: '""', to: null })
  })

  it("names attachment anchors converted from events", () => {
    expect(
      summarizeChangeAnchor({
        kind: "change",
        field: "attachment:*",
        from_values: [null],
      })
    ).toMatchObject({
      title: "Attachment added",
      attachmentChange: "added",
      from: null,
      to: null,
    })
    expect(
      summarizeChangeAnchor({
        kind: "change",
        field: "attachment:*",
        to_values: [null],
      })
    ).toMatchObject({
      title: "Attachment removed",
      attachmentChange: "removed",
      from: null,
      to: null,
    })
  })
})

describe("change value encoding", () => {
  it("round-trips strings, booleans and null distinctly", () => {
    const values = ["true", true, null, "null", 3]
    const tokens = values.map(encodeChangeValue)
    expect(new Set(tokens).size).toBe(values.length)
    expect(tokens.map(decodeChangeValue)).toEqual(values)
  })
})
