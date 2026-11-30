/**
 * @jest-environment jsdom
 */

import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react"
import { TaskItem, TaskList } from "@tiptap/extension-list"
import { Editor } from "@tiptap/react"
import { StarterKit } from "@tiptap/starter-kit"
import {
  CaseDescriptionOutline,
  useCaseDescriptionOutline,
} from "@/components/cases/case-description-outline"
import { buildDescriptionOutline } from "@/lib/cases/description-outline"

const DESCRIPTION = `
<p>Intro with a stray task before any heading</p>
<ul data-type="taskList">
  <li data-type="taskItem" data-checked="true"><p>Orphan task</p></li>
</ul>
<h1>Alert summary</h1>
<p>Details</p>
<h2>Triage tasks</h2>
<ul data-type="taskList">
  <li data-type="taskItem" data-checked="true"><p>Verify alert</p></li>
  <li data-type="taskItem" data-checked="false">
    <p>Contain host</p>
    <ul data-type="taskList">
      <li data-type="taskItem" data-checked="false"><p>Isolate</p></li>
    </ul>
  </li>
</ul>
<h3>Deep note</h3>
<h2></h2>
<h1>Closure note</h1>
<pre><code># not a heading</code></pre>
`

function createEditor(content = DESCRIPTION) {
  return new Editor({
    extensions: [StarterKit, TaskList, TaskItem.configure({ nested: true })],
    content,
  })
}

describe("buildDescriptionOutline", () => {
  it("nests headings by level and rolls checklist items up to parents", () => {
    const editor = createEditor()
    const outline = buildDescriptionOutline(editor.state.doc)

    expect(outline.map((entry) => entry.text)).toEqual([
      "Alert summary",
      "Closure note",
    ])
    const [summary, closure] = outline
    expect(summary.children.map((entry) => entry.text)).toEqual([
      "Triage tasks",
    ])
    const triage = summary.children[0]
    expect(triage.children.map((entry) => entry.text)).toEqual(["Deep note"])
    expect(
      triage.tasks.map(({ text, checked }) => ({ text, checked }))
    ).toEqual([
      { text: "Verify alert", checked: true },
      { text: "Contain host", checked: false },
      { text: "Isolate", checked: false },
    ])
    // Parent sections include their subsections' checklists.
    expect(summary.tasks).toHaveLength(3)
    expect(triage.children[0].tasks).toHaveLength(0)
    expect(closure.tasks).toHaveLength(0)
    editor.destroy()
  })

  it("ends a section at an untitled heading", () => {
    const editor = createEditor(`
<h2>Triage</h2>
<ul data-type="taskList">
  <li data-type="taskItem" data-checked="true"><p>Verify alert</p></li>
</ul>
<h2></h2>
<ul data-type="taskList">
  <li data-type="taskItem" data-checked="false"><p>Untitled task</p></li>
</ul>
`)
    const [triage] = buildDescriptionOutline(editor.state.doc)
    expect(triage.tasks.map((task) => task.text)).toEqual(["Verify alert"])
    editor.destroy()
  })

  it("reads task text that starts after an empty first paragraph", () => {
    const editor = createEditor(`
<h2>Triage</h2>
<ul data-type="taskList">
  <li data-type="taskItem" data-checked="false"><p></p><p>Contain host</p></li>
</ul>
`)
    const [triage] = buildDescriptionOutline(editor.state.doc)
    expect(triage.tasks.map((task) => task.text)).toEqual(["Contain host"])
    editor.destroy()
  })

  it("returns nothing for a description without headings", () => {
    const editor = createEditor("<p>Just text</p>")
    expect(buildDescriptionOutline(editor.state.doc)).toEqual([])
    editor.destroy()
  })
})

describe("useCaseDescriptionOutline", () => {
  it("tracks heading edits and checklist toggles", () => {
    const editor = createEditor()
    const { result } = renderHook(() => useCaseDescriptionOutline(editor))

    expect(result.current.map(({ text, depth }) => [text, depth])).toEqual([
      ["Alert summary", 0],
      ["Triage tasks", 1],
      ["Deep note", 2],
      ["Closure note", 0],
    ])

    act(() => {
      editor.commands.setContent(
        '<h1>Renamed</h1><ul data-type="taskList"><li data-type="taskItem" data-checked="true"><p>Done</p></li></ul>'
      )
    })
    expect(result.current).toEqual([
      { text: "Renamed", depth: 0, tasks: [{ text: "Done", checked: true }] },
    ])
    editor.destroy()
  })
})

describe("CaseDescriptionOutline", () => {
  it("labels checklist progress and scrolls to the clicked heading", () => {
    const editor = createEditor()
    const scrollIntoView = jest.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    const { result } = renderHook(() => useCaseDescriptionOutline(editor))

    render(<CaseDescriptionOutline editor={editor} items={result.current} />)

    expect(
      screen.getByRole("button", { name: "Triage tasks, 1 of 3 done" })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "Closure note" })
    ).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: "Closure note" }))
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
    const target = scrollIntoView.mock.contexts[0] as HTMLElement
    expect(target.tagName).toBe("H1")
    expect(target.textContent).toBe("Closure note")
    editor.destroy()
  })

  it("scrolls only the description viewport and keeps the picked row active", () => {
    const viewport = document.createElement("div")
    viewport.setAttribute("data-radix-scroll-area-viewport", "")
    const mount = document.createElement("div")
    viewport.appendChild(mount)
    document.body.appendChild(viewport)
    const editor = new Editor({
      element: mount,
      extensions: [StarterKit, TaskList, TaskItem.configure({ nested: true })],
      content: DESCRIPTION,
    })
    const scrollIntoView = jest.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    const scrollTo = jest.fn()
    viewport.scrollTo = scrollTo as typeof viewport.scrollTo
    const { result } = renderHook(() => useCaseDescriptionOutline(editor))

    render(<CaseDescriptionOutline editor={editor} items={result.current} />)
    const closure = screen.getByRole("button", { name: "Closure note" })
    fireEvent.click(closure)

    expect(scrollIntoView).not.toHaveBeenCalled()
    expect(scrollTo).toHaveBeenCalledTimes(1)
    expect(closure).toHaveAttribute("aria-current", "location")
    editor.destroy()
    viewport.remove()
  })
})
