import { EditorState, StateField } from "@codemirror/state"
import { Decoration, type DecorationSet, EditorView } from "@codemirror/view"
import { ExternalChange } from "@uiw/react-codemirror"
import {
  isMap,
  isNode,
  isScalar,
  type Pair,
  parseDocument,
  type YAMLMap,
} from "yaml"

import { readSkillFrontmatterResources } from "@/lib/skill-resources"
import { readSkillFrontmatterTools } from "@/lib/skill-tools"

/** Picker-owned metadata keys the pickers can read; invalid ones stay visible to fix. */
function pickerKeys(source: string): Set<string> {
  const keys = new Set<string>()
  if (readSkillFrontmatterTools(source).valid) keys.add("tools")
  if (readSkillFrontmatterResources(source).valid) keys.add("resources")
  return keys
}

function isPickerKey(pair: Pair, keys: Set<string>): boolean {
  return isScalar(pair.key) && keys.has(String(pair.key.value))
}

function hiddenRange(
  source: string,
  mapping: YAMLMap,
  index: number
): [number, number] | null {
  const pair = mapping.items[index]
  if (!pair || !isNode(pair.key) || !pair.key.range) return null
  if (!isNode(pair.value) || !pair.value.range) return null
  let from = pair.key.range[0]
  let to = pair.value.range[2]
  if (mapping.flow) {
    const next = mapping.items[index + 1]?.key
    const previous = mapping.items[index - 1]?.value
    if (isNode(next) && next.range) {
      to = next.range[0]
    } else if (isNode(previous) && previous.range) {
      from = previous.range[1]
    }
  } else {
    from = source.lastIndexOf("\n", from - 1) + 1
    // A trailing hidden entry owns its separator too, so it leaves no blank
    // editable line after the last visible field.
    if (to === source.length && from > 0) {
      from -= source[from - 2] === "\r" ? 2 : 1
    }
  }
  return [from, to]
}

function hiddenPickerKeys(source: string): DecorationSet {
  const document = parseDocument(source)
  const root = document.contents
  if (!isMap(root)) return Decoration.none
  const metadata = document.get("metadata", true)
  if (!isMap(metadata)) return Decoration.none
  const readable = pickerKeys(source)
  const owned = metadata.items.filter((pair) => isPickerKey(pair, readable))
  if (owned.length === 0) return Decoration.none

  // Metadata holding only picker keys hides as one block.
  const [mapping, keys] =
    owned.length === metadata.items.length
      ? [root, new Set(["metadata"])]
      : [metadata, readable]
  const ranges = mapping.items.flatMap((pair, index) => {
    if (!isPickerKey(pair, keys)) return []
    const range = hiddenRange(source, mapping, index)
    return range
      ? [Decoration.replace({ inclusive: false }).range(...range)]
      : []
  })
  return Decoration.set(ranges, true)
}

const toolsField = StateField.define<DecorationSet>({
  create: (state) => hiddenPickerKeys(state.doc.toString()),
  update: (decorations, transaction) => {
    if (!transaction.docChanged) return decorations
    if (transaction.annotation(ExternalChange)) {
      return hiddenPickerKeys(transaction.newDoc.toString())
    }
    // Keep the picker-owned region hidden while visible YAML is mid-edit.
    return decorations.map(transaction.changes)
  },
  provide: (field) => [
    EditorView.decorations.from(field),
    EditorView.atomicRanges.of((view) => view.state.field(field)),
  ],
})

/** Hide picker-owned tools and resources without removing them from the saved YAML source. */
export const skillToolsExtension = [
  toolsField,
  EditorState.changeFilter.of((transaction) => {
    // Controlled updates from the tool picker must still replace the source.
    if (transaction.annotation(ExternalChange)) return true
    const ranges: number[] = []
    transaction.startState
      .field(toolsField)
      .between(0, transaction.startState.doc.length, (from, to) => {
        ranges.push(from, to)
      })
    return ranges
  }),
]
