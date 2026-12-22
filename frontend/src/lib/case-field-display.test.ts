import { orderCustomFieldsForDisplay } from "./case-field-display"

describe("orderCustomFieldsForDisplay", () => {
  it("preserves backend-sorted order while showing non-empty fields before empty fields", () => {
    const fields = [
      { id: "first_empty", position: 0, value: null },
      { id: "second_filled", position: 1, value: "high" },
      { id: "third_empty", position: 2, value: "" },
      { id: "fourth_filled", position: 3, value: "acme" },
      { id: "unpositioned_filled", position: null, value: 42 },
      { id: "unpositioned_empty", position: null, value: undefined },
    ]

    expect(orderCustomFieldsForDisplay(fields, false).map((f) => f.id)).toEqual(
      ["second_filled", "fourth_filled", "unpositioned_filled"]
    )

    expect(orderCustomFieldsForDisplay(fields, true).map((f) => f.id)).toEqual([
      "second_filled",
      "fourth_filled",
      "unpositioned_filled",
      "first_empty",
      "third_empty",
      "unpositioned_empty",
    ])
  })
})
