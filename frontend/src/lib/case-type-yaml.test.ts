import type { CaseTypeRead } from "@/client"
import {
  responseActionCompletionChange,
  responseActionIdAt,
} from "@/components/cases/case-type-completion"
import {
  CASE_TYPE_SCHEMA_KEYS,
  type CaseTypeDraft,
  caseTypeDraftToYaml,
  caseTypeToYaml,
  caseTypeYamlRange,
  caseTypeYamlSlot,
  compactCaseTypeTask,
  duplicateCaseTypeName,
  duplicateCaseTypeRef,
  missingCaseTypeKeys,
  parseCaseTypeTaskGroups,
  parseCaseTypeTasks,
  parseCaseTypeYaml,
  readCaseTypeYamlDraft,
} from "@/lib/case-type-yaml"

jest.mock("@/components/dynamic-lucide-icon", () => ({
  isValidIconName: (name: string) => name === "shield-check",
}))

const VALID = `ref: phishing
name: Phishing
icon: lucide:shield-check
icon_color: "#ef4444"
fields: [sender_domain]
tasks:
  - title: Review
`

function messages(text: string, lockedRef?: string): string[] {
  return parseCaseTypeYaml(text, lockedRef).problems.map((p) => p.message)
}

describe("parseCaseTypeYaml", () => {
  it("reads a valid case type", () => {
    const { draft, problems } = parseCaseTypeYaml(VALID)
    expect(problems).toEqual([])
    expect(draft).toMatchObject({
      ref: "phishing",
      name: "Phishing",
      description: null,
      icon: "lucide:shield-check",
      icon_color: "#ef4444",
      definition: {
        fields: ["sender_domain"],
        tables: [],
        task_groups: [],
        tasks: [{ title: "Review" }],
      },
    })
  })

  it("reports syntax errors on the text", () => {
    const { draft, problems } = parseCaseTypeYaml("ref: [phishing\nname: x\n")
    expect(draft).toBeNull()
    expect(problems.length).toBeGreaterThan(0)
  })

  it("caps the name at 64 characters", () => {
    expect(messages(VALID.replace("Phishing", "x".repeat(64)))).toEqual([])
    expect(messages(VALID.replace("Phishing", "x".repeat(65)))[0]).toContain(
      "at most 64"
    )
  })

  it("rejects unknown icons, bad colors, unknown keys and a changed ref", () => {
    expect(messages(VALID.replace("shield-check", "nope"))[0]).toContain(
      "not a Lucide icon"
    )
    expect(
      messages(VALID.replace("lucide:shield-check", "shield"))[0]
    ).toContain("lucide:<icon name>")
    expect(messages(VALID.replace('"#ef4444"', "red"))[0]).toContain("hex")
    expect(messages(`${VALID}version: 2\n`)[0]).toContain("Unknown key")
    expect(messages(VALID, "malware")[0]).toContain("cannot change")
  })

  it("marks a problem on the key that caused it", () => {
    const text = VALID.replace('"#ef4444"', "red")
    const [problem] = parseCaseTypeYaml(text).problems
    expect(text.slice(problem.from, problem.to)).toBe("icon_color: red")
  })

  it("rejects non-string field and table entries", () => {
    const fieldText = VALID.replace("fields: [sender_domain]", "fields: [123]")
    const fieldResult = parseCaseTypeYaml(fieldText)
    expect(fieldResult.draft).toBeNull()
    expect(fieldResult.problems).toHaveLength(1)
    expect(fieldResult.problems[0].message).toContain("Expected string")
    expect(
      fieldText.slice(fieldResult.problems[0].from, fieldResult.problems[0].to)
    ).toBe("123")

    const tableResult = parseCaseTypeYaml(`${VALID}tables: [true]\n`)
    expect(tableResult.draft).toBeNull()
    expect(tableResult.problems[0].message).toContain("Expected string")
  })

  it("validates task and task_group element shapes", () => {
    const badPriority = `${VALID}    priority: urgent\n`
    const priorityResult = parseCaseTypeYaml(badPriority)
    expect(priorityResult.draft).toBeNull()
    expect(priorityResult.problems[0].message).toContain("Invalid enum value")
    expect(
      badPriority.slice(
        priorityResult.problems[0].from,
        priorityResult.problems[0].to
      )
    ).toBe("urgent")

    const unknownTaskKey = `${VALID}    extra_key: nope\n`
    expect(messages(unknownTaskKey)[0]).toContain("Unrecognized key")

    const badArgs = `${VALID}    args: [1, 2]\n`
    expect(messages(badArgs)[0]).toContain("Expected object")

    const badGroup = `${VALID}task_groups:\n  - title: Triage\n    tasks:\n      - 123\n`
    expect(messages(badGroup)[0]).toContain("Expected object")
  })
})

describe("caseTypeToYaml", () => {
  it("round-trips through the parser", () => {
    const caseType = {
      id: "3c1f6f0e-6d0b-4f0e-9a51-0e9b7f1d2a44",
      ref: "phishing",
      name: "Phishing",
      description: "Reported phishing email.",
      icon: "lucide:shield-check",
      icon_color: "#ef4444",
      version: 2,
      latest_version: 2,
      definition: {
        fields: ["sender_domain"],
        tables: ["iocs"],
        task_groups: [{ title: "Triage", tasks: [{ title: "Review" }] }],
        tasks: [],
      },
      eligible_fields: [],
    } as unknown as CaseTypeRead
    const { draft, problems } = parseCaseTypeYaml(caseTypeToYaml(caseType))
    expect(problems).toEqual([])
    expect(draft).toMatchObject({
      ref: "phishing",
      description: "Reported phishing email.",
      icon_color: "#ef4444",
      definition: caseType.definition,
    })
  })

  it("preserves the existing YAML output", () => {
    const caseType = {
      id: "3c1f6f0e-6d0b-4f0e-9a51-0e9b7f1d2a44",
      ref: "phishing",
      name: "Phishing",
      description: "Reported phishing email.",
      icon: "lucide:shield-check",
      icon_color: "#ef4444",
      version: 2,
      latest_version: 2,
      definition: {
        fields: ["sender_domain"],
        tables: ["iocs"],
        task_groups: [{ title: "Triage", tasks: [{ title: "Review" }] }],
        tasks: [],
      },
      eligible_fields: [],
    } as unknown as CaseTypeRead
    expect(caseTypeToYaml(caseType)).toBe(
      `ref: phishing
name: Phishing
description: Reported phishing email.
icon: lucide:shield-check
icon_color: "#ef4444"
fields:
  - sender_domain
tables:
  - iocs
task_groups:
  - title: Triage
    tasks:
      - title: Review
tasks: []
`
    )
  })

  it("round-trips a draft with groups and task values", () => {
    const draft = {
      ref: "phishing",
      name: "Phishing",
      description: "Reported phishing email.",
      icon: "lucide:shield-check",
      icon_color: "#ef4444",
      definition: {
        fields: ["sender_domain"],
        tables: ["iocs"],
        task_groups: [
          {
            title: "Triage",
            tasks: [
              {
                title: "Review",
                description: "Review the report",
                priority: "high" as const,
                response_action: "action-id",
                args: { channel: "security", nested: { enabled: true } },
              },
            ],
          },
        ],
        tasks: [
          { title: "Close", priority: "low" as const, args: { done: true } },
        ],
      },
    }
    expect(parseCaseTypeYaml(caseTypeDraftToYaml(draft)).draft).toEqual(draft)
  })

  it("comments known response actions in grouped and ungrouped tasks", () => {
    const draft: CaseTypeDraft = {
      ref: "phishing",
      name: "Phishing",
      description: null,
      icon: null,
      icon_color: null,
      definition: {
        fields: [],
        tables: [],
        task_groups: [
          {
            title: "Triage",
            tasks: [{ title: "Review", response_action: "action-id" }],
          },
        ],
        tasks: [
          { title: "Notify", response_action: "action-id" },
          { title: "Close", response_action: "missing-action" },
        ],
      },
    }
    const yaml = caseTypeDraftToYaml(
      draft,
      new Map([["action-id", "Review\nincident"]])
    )

    expect(
      yaml.match(/response_action: action-id # Review incident/g)
    ).toHaveLength(2)
    expect(yaml).toContain("response_action: missing-action\n")
    expect(yaml).not.toContain("response_action: missing-action #")
    const parsed = parseCaseTypeYaml(yaml)
    expect(parsed.problems).toEqual([])
    expect(parsed.draft?.definition).toEqual(draft.definition)
  })

  it("omits empty optional task values while keeping configured values", () => {
    const draft: CaseTypeDraft = {
      ref: "phishing",
      name: "Phishing",
      description: null,
      icon: null,
      icon_color: null,
      definition: {
        fields: [],
        tables: [],
        task_groups: [
          {
            title: "Triage",
            tasks: [
              {
                title: "Minimal",
                description: null,
                priority: "unknown",
                response_action: null,
                args: null,
              },
              {
                title: "Configured",
                priority: "high",
                response_action: "action-id",
                args: { channel: "security" },
              },
              { title: "No args", args: {} },
            ],
          },
        ],
        tasks: [
          {
            title: "Standalone",
            description: "",
            priority: "unknown",
            args: {},
          },
        ],
      },
    }
    const yaml = caseTypeDraftToYaml(draft)
    expect(yaml).not.toMatch(/description|unknown|args: \{\}|null/)
    expect(parseCaseTypeYaml(yaml).draft?.definition).toMatchObject({
      task_groups: [
        {
          title: "Triage",
          tasks: [
            { title: "Minimal" },
            {
              title: "Configured",
              priority: "high",
              response_action: "action-id",
              args: { channel: "security" },
            },
            { title: "No args" },
          ],
        },
      ],
      tasks: [{ title: "Standalone" }],
    })
    expect(yaml).not.toContain("priority: unknown")
    expect(yaml).not.toContain("args: {}")
  })

  it("compacts task values without changing key order", () => {
    const compacted = compactCaseTypeTask({
      title: "Review",
      response_action: "isolate_host",
      description: null,
      priority: "high",
      args: {},
    })
    expect(compacted).toEqual({
      title: "Review",
      response_action: "isolate_host",
      priority: "high",
    })
    expect(Object.keys(compacted)).toEqual([
      "title",
      "response_action",
      "priority",
    ])
  })

  it("rejects an unquoted hex color, which YAML reads as a comment", () => {
    const { draft, problems } = parseCaseTypeYaml(
      "ref: phishing\nname: Phishing\nicon_color: #ef4444\n"
    )
    expect(draft).toBeNull()
    expect(problems.map((problem) => problem.message)).toEqual([
      expect.stringContaining("quoted six-digit hex"),
    ])
  })
})

describe("readCaseTypeYamlDraft", () => {
  const draft = {
    ref: "phishing",
    name: "Phishing",
    description: "Reported phishing email.",
    icon: "lucide:shield-check",
    icon_color: "#ef4444",
    definition: {
      fields: ["sender_domain"],
      tables: ["iocs"],
      task_groups: [],
      tasks: [],
    },
  }

  it.each([
    {
      name: "",
      ref: "phishing",
      icon: "lucide:shield-check",
      icon_color: "#ef4444",
    },
    {
      name: "Email ",
      ref: "phishing",
      icon: "lucide:shield-check",
      icon_color: "#ef4444",
    },
    {
      name: "Phishing",
      ref: "",
      icon: "lucide:shield-check",
      icon_color: "#ef4444",
    },
    {
      name: "Phishing",
      ref: "phishing",
      icon: "lucide:sh",
      icon_color: "#ef4444",
    },
    {
      name: "Phishing",
      ref: "phishing",
      icon: "lucide:shield-check",
      icon_color: "#ef",
    },
  ])("preserves incomplete form values %#", (values) => {
    const expected = { ...draft, ...values }
    expect(readCaseTypeYamlDraft(caseTypeDraftToYaml(expected))).toEqual(
      expected
    )
  })

  it("returns null for YAML syntax errors and invalid definition lists", () => {
    expect(readCaseTypeYamlDraft("tasks: [")).toBeNull()
    expect(readCaseTypeYamlDraft("tasks: 3")).toBeNull()
    expect(readCaseTypeYamlDraft("fields: [123]")).toBeNull()
    expect(readCaseTypeYamlDraft("tasks:\n  - 123\n")).toBeNull()
    expect(
      readCaseTypeYamlDraft("task_groups:\n  - title: Triage\n    tasks: bad\n")
    ).toBeNull()
  })

  it("parses valid task and task group arrays and rejects invalid elements", () => {
    expect(parseCaseTypeTasks([{ title: "Review", priority: "high" }])).toEqual(
      [{ title: "Review", priority: "high" }]
    )
    expect(
      parseCaseTypeTasks([{ title: "Review", priority: "bogus" }])
    ).toBeNull()
    expect(parseCaseTypeTasks(["not-an-object"])).toBeNull()
    expect(
      parseCaseTypeTaskGroups([{ title: "Triage", tasks: [{ title: "Look" }] }])
    ).toEqual([{ title: "Triage", tasks: [{ title: "Look" }] }])
    expect(
      parseCaseTypeTaskGroups([{ title: "Triage", tasks: [123] }])
    ).toBeNull()
  })
})

describe("caseTypeYamlRange", () => {
  const text = [
    "ref: phishing",
    "name: Phishing",
    "fields:",
    "  - sender_domain",
    "  - missing_field",
    "tasks:",
    "  - title: Look",
    "    response_action: 00000000-0000-0000-0000-000000000000",
    "",
  ].join("\n")

  it("locates a server problem by its definition path", () => {
    const { from, to } = caseTypeYamlRange(text, ["fields", 1])
    expect(text.slice(from, to)).toBe("missing_field")
    const action = caseTypeYamlRange(text, ["tasks", 0, "response_action"])
    expect(text.slice(action.from, action.to)).toBe(
      "00000000-0000-0000-0000-000000000000"
    )
  })

  it("falls back to the deepest node that exists, then the first line", () => {
    const task = caseTypeYamlRange(text, ["tasks", 0, "description"])
    expect(text.slice(task.from, task.to)).toContain("title: Look")
    expect(caseTypeYamlRange(text, [])).toEqual({ from: 0, to: 13 })
  })
})

describe("duplicateCaseTypeRef", () => {
  it("adds _copy and counts past taken refs", () => {
    expect(duplicateCaseTypeRef("phishing", new Set())).toBe("phishing_copy")
    expect(duplicateCaseTypeRef("phishing", new Set(["phishing_copy"]))).toBe(
      "phishing_copy_2"
    )
  })

  it("stays within 64 characters", () => {
    expect(duplicateCaseTypeRef("a".repeat(64), new Set())).toHaveLength(64)
  })
})

describe("duplicateCaseTypeName", () => {
  it("adds (copy) within the name limit", () => {
    expect(duplicateCaseTypeName("Phishing")).toBe("Phishing (copy)")
    expect(duplicateCaseTypeName("x".repeat(64))).toHaveLength(64)
  })
})

describe("missingCaseTypeKeys", () => {
  it("filters keys already declared at the top level", () => {
    const missing = missingCaseTypeKeys(
      "ref : phishing\n  name: nested\n",
      CASE_TYPE_SCHEMA_KEYS
    )

    expect(missing.map(({ key }) => key)).not.toContain("ref")
    expect(missing.map(({ key }) => key)).toContain("name")
  })
})

describe("caseTypeYamlSlot", () => {
  function slotAtEnd(text: string) {
    return caseTypeYamlSlot(text, text.length)
  }

  it("finds top-level keys", () => {
    expect(slotAtEnd("ref: a\nfi")).toEqual({ kind: "key", from: 7 })
  })

  it("finds field and table items, block and flow", () => {
    expect(slotAtEnd("fields:\n  - sen")?.kind).toBe("fields")
    expect(slotAtEnd("tables:\n  - a\n  - i")?.kind).toBe("tables")
    expect(slotAtEnd("fields: [a, se")).toEqual({ kind: "fields", from: 12 })
  })

  it("finds task keys in grouped and ungrouped tasks", () => {
    expect(slotAtEnd("tasks:\n  - title: x\n    pri")?.kind).toBe("task_key")
    expect(
      slotAtEnd(
        "task_groups:\n  - title: T\n    tasks:\n      - title: x\n        de"
      )?.kind
    ).toBe("task_key")
    expect(slotAtEnd("task_groups:\n  - title: T\n    ta")).toBeNull()
  })

  it("finds task slots within standalone task editors", () => {
    expect(caseTypeYamlSlot("- ti", 4, "tasks")?.kind).toBe("task_key")
    expect(caseTypeYamlSlot("  priority: h", 13, "tasks")?.kind).toBe(
      "priority"
    )
    expect(
      caseTypeYamlSlot("  tasks:\n    - ti", 17, "task_groups")?.kind
    ).toBe("task_key")
    expect(caseTypeYamlSlot("ti", 2, "task_groups")).toBeNull()
  })

  it("finds response action and priority values", () => {
    expect(slotAtEnd("tasks:\n  - response_action: ab")).toEqual({
      kind: "response_action",
      from: 28,
    })
    expect(slotAtEnd("tasks:\n  - priority: h")?.kind).toBe("priority")
  })
})

describe("responseActionIdAt", () => {
  const id = "00000000-0000-0000-0000-000000000000"

  it("returns the UUID range only for offsets inside the value", () => {
    const line = `response_action: ${id} # Triage`
    const from = "response_action: ".length

    expect(responseActionIdAt(line, from + 10)).toEqual({
      id,
      from,
      to: from + id.length,
    })
    expect(responseActionIdAt(line, from - 1)).toBeNull()
    expect(responseActionIdAt(line, from + id.length)).toBeNull()
  })

  it("supports a response action list item", () => {
    const line = `  - response_action: ${id}`
    const from = "  - response_action: ".length

    expect(responseActionIdAt(line, from + 1)).toEqual({
      id,
      from,
      to: from + id.length,
    })
  })

  it("finds a ref", () => {
    const line = "  - response_action: isolate_host # Isolate host"
    const from = "  - response_action: ".length

    expect(responseActionIdAt(line, from + 3)).toEqual({
      id: "isolate_host",
      from,
      to: from + "isolate_host".length,
    })
  })

  it("ignores values that are neither a ref nor UUID-shaped", () => {
    expect(responseActionIdAt("response_action: action-id", 20)).toBeNull()
  })
})

describe("responseActionCompletionChange", () => {
  it("replaces an existing trailing comment with the selected title", () => {
    const id = "00000000-0000-0000-0000-000000000000"
    const line = `  response_action: ${id} # old\nnext: value`
    const from = line.indexOf(id)
    const change = responseActionCompletionChange(line, from, {
      ref: "review_incident",
      title: "Review\nincident",
    })

    expect(change).toEqual({
      from,
      to: line.indexOf("\n"),
      insert: "review_incident # Review incident",
    })
    expect(
      line.slice(0, change.from) + change.insert + line.slice(change.to)
    ).toBe("  response_action: review_incident # Review incident\nnext: value")
  })
})
