import {
  buildExpectedInputsTemplate,
  formatScheduleInputs,
  parseScheduleInputs,
  type ScheduleInputs,
  scheduleInputsToSettings,
} from "./schedule-form-fields"

describe("parseScheduleInputs", () => {
  it("returns null for empty or whitespace-only input", () => {
    expect(parseScheduleInputs(undefined)).toBeNull()
    expect(parseScheduleInputs("")).toBeNull()
    expect(parseScheduleInputs("   \n  ")).toBeNull()
    expect(parseScheduleInputs("# comment only\n")).toBeNull()
  })

  it("parses YAML and JSON mappings into objects", () => {
    expect(parseScheduleInputs("env: prod\nlimit: 10\ndry_run: false")).toEqual(
      {
        env: "prod",
        limit: 10,
        dry_run: false,
      }
    )
    expect(
      parseScheduleInputs('{"env": "staging", "tags": ["a", "b"]}')
    ).toEqual({
      env: "staging",
      tags: ["a", "b"],
    })
  })

  it("rejects non-mapping YAML values", () => {
    expect(() => parseScheduleInputs("- item1\n- item2")).toThrow(
      /YAML or JSON mapping/i
    )
    expect(() => parseScheduleInputs("just a string")).toThrow(
      /YAML or JSON mapping/i
    )
    expect(() => parseScheduleInputs("42")).toThrow(/YAML or JSON mapping/i)
  })
})

describe("formatScheduleInputs", () => {
  it("returns empty string for null, undefined, or empty objects", () => {
    expect(formatScheduleInputs(null)).toBe("")
    expect(formatScheduleInputs(undefined)).toBe("")
    expect(formatScheduleInputs({})).toBe("")
  })

  it("formats non-empty objects as YAML", () => {
    const formatted = formatScheduleInputs({ env: "prod", limit: 25 })
    expect(parseScheduleInputs(formatted)).toEqual({ env: "prod", limit: 25 })
  })
})

describe("buildExpectedInputsTemplate", () => {
  it("returns empty string when workflow has no expects", () => {
    expect(buildExpectedInputsTemplate(null)).toBe("")
    expect(buildExpectedInputsTemplate(undefined)).toBe("")
    expect(buildExpectedInputsTemplate({})).toBe("")
  })

  it("uses defaults and type-appropriate placeholders", () => {
    const template = buildExpectedInputsTemplate({
      env: { type: "str", default: "prod" },
      limit: { type: "int" },
      dry_run: { type: "bool" },
      tags: { type: "list" },
      meta: { type: "dict" },
      query: { type: "str" },
    })
    expect(parseScheduleInputs(template)).toEqual({
      env: "prod",
      limit: 0,
      dry_run: false,
      tags: [],
      meta: {},
      query: "",
    })
  })
})

describe("scheduleInputsToSettings", () => {
  const baseValues: ScheduleInputs = {
    mode: "interval",
    duration: {
      years: 0,
      months: 0,
      weeks: 0,
      days: 0,
      hours: 0,
      minutes: 15,
      seconds: 0,
    },
    cronExpression: "",
    inputsYaml: "",
    timeout: undefined,
    offset: "",
    startAt: "",
    endAt: "",
  }

  it("includes parsed inputs and omits unset optional fields on create", () => {
    expect(
      scheduleInputsToSettings({
        ...baseValues,
        inputsYaml: "env: prod\nlimit: 5",
      })
    ).toEqual({
      every: "PT15M",
      inputs: { env: "prod", limit: 5 },
    })
  })

  it("emits nulls and zero timeout for cleared optional fields in edit mode", () => {
    expect(scheduleInputsToSettings(baseValues, { clearUnset: true })).toEqual({
      every: "PT15M",
      cron: null,
      inputs: null,
      timeout: 0,
      offset: null,
      start_at: null,
      end_at: null,
    })
  })

  it("switches to cron and clears interval/offset in edit mode", () => {
    expect(
      scheduleInputsToSettings(
        {
          ...baseValues,
          mode: "cron",
          cronExpression: "0 8 * * 1-5",
          inputsYaml: "region: us-east-1",
          timeout: 120,
        },
        { clearUnset: true }
      )
    ).toEqual({
      cron: "0 8 * * 1-5",
      every: null,
      inputs: { region: "us-east-1" },
      timeout: 120,
      offset: null,
      start_at: null,
      end_at: null,
    })
  })
})
