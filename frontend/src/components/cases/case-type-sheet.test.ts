import { ApiError } from "@/client"
import { problemsFromError } from "@/components/cases/case-type-sheet"

function makeApiError(
  body: unknown,
  message = "Unprocessable Entity"
): ApiError {
  return new ApiError(
    { method: "POST", url: "/case-types/preview" },
    {
      url: "/case-types/preview",
      ok: false,
      status: 422,
      statusText: message,
      body,
    },
    message
  )
}

describe("problemsFromError", () => {
  it("extracts definition-relative paths from ApiError validation details", () => {
    const error = makeApiError({
      detail: [
        {
          loc: ["body", "definition", "tasks", 0, "title"],
          msg: "String should have at least 1 character",
          type: "string_too_short",
        },
        {
          loc: ["body", "ref"],
          msg: "Invalid ref",
          type: "value_error",
        },
      ],
    })

    expect(problemsFromError(error)).toEqual([
      {
        message: "String should have at least 1 character",
        path: ["tasks", 0, "title"],
      },
      {
        message: "Invalid ref",
        path: [],
      },
    ])
  })

  it("ignores validation entries whose loc contains non-string/number segments", () => {
    const error = makeApiError({
      detail: [
        {
          loc: ["body", "definition", { invalid: true }],
          msg: "Bad loc entry",
        },
        {
          loc: ["body", "definition", "fields", 1],
          msg: "Valid entry",
        },
      ],
    })

    expect(problemsFromError(error)).toEqual([
      {
        message: "Valid entry",
        path: ["fields", 1],
      },
    ])
  })

  it("falls back to line-split error detail for string bodies", () => {
    const error = makeApiError({ detail: "First line\nSecond line" })

    expect(problemsFromError(error)).toEqual([
      { message: "First line", path: [] },
      { message: "Second line", path: [] },
    ])
  })

  it("returns null for non-Error values", () => {
    expect(
      problemsFromError({
        body: { detail: [{ loc: ["definition"], msg: "nope" }] },
      })
    ).toBeNull()
  })
})
