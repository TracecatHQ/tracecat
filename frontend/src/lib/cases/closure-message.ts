import { z } from "zod"
import { parseJson } from "@/lib/json"

const closureDetailSchema = z.object({
  code: z.literal("closure_requirements_not_met").optional(),
  case_short_id: z.string().optional(),
  missing_properties: z.array(z.string()).optional(),
  missing_fields: z.array(z.string()).optional(),
  missing_dropdowns: z.array(z.string()).optional(),
})

/** Format missing closure requirements from a single-case or batch error. */
export function caseClosureMessage(detail: unknown): string | null {
  if (typeof detail !== "string") return null
  try {
    const parsed = closureDetailSchema.safeParse(parseJson(detail))
    if (!parsed.success) return null
    const {
      code,
      case_short_id: shortId,
      missing_properties: properties,
      missing_fields: fields,
      missing_dropdowns: dropdowns,
    } = parsed.data
    if (!code && !shortId) return null

    const missing = []
    if (properties?.length) {
      const names = properties.map((name) =>
        name === "verdict" ? "Verdict" : name
      )
      missing.push(`properties: ${names.join(", ")}`)
    }
    if (fields?.length) missing.push(`fields: ${fields.join(", ")}`)
    if (dropdowns?.length) missing.push(`dropdowns: ${dropdowns.join(", ")}`)
    if (missing.length === 0) return null

    const subject = shortId ? `Sub-case ${shortId}` : "This case"
    return `${subject} is missing required ${missing.join("; ")}`
  } catch {
    return null
  }
}
