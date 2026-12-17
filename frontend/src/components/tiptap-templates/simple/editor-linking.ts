import { Markdown } from "@tiptap/markdown"
import { Marked, marked } from "marked"

function createMarkedWithoutBareUrls(): typeof marked {
  const parser = new Marked({
    tokenizer: {
      url() {
        return undefined
      },
      inlineText(src) {
        const token = this.lexer.state.inLink
          ? undefined
          : marked.Tokenizer.prototype.url.call(this, src)
        if (!token) {
          return false
        }
        let raw = token.raw
        const linkStart = raw.search(/(?<!\\)\[[^\]]+\]\([^)]+\)/)
        if (linkStart !== -1) {
          raw = raw.slice(0, linkStart)
        }
        if (raw.endsWith("\\") && /[\\`*_[\]~]/.test(src.charAt(raw.length))) {
          raw = raw.slice(0, -1)
        }
        return {
          type: "text",
          raw,
          text: raw.replace(/\\([\\`*_[\]~])/g, "$1"),
        }
      },
    },
  })

  return new Proxy(marked, {
    apply: (_target, _context, args) =>
      Reflect.apply(parser.parse, parser, args),
    get(target, key, receiver) {
      switch (key) {
        case "defaults":
          return parser.defaults
        case "lexer":
          return parser.lexer.bind(parser)
        case "setOptions":
          return parser.setOptions.bind(parser)
        case "use":
          return parser.use.bind(parser)
        default:
          return Reflect.get(target, key, receiver)
      }
    },
  })
}

/** Use explicit links only when automatic link marks are disabled. */
export function getAutomaticLinkOptions(disableAutoLink: boolean) {
  if (!disableAutoLink) {
    return {}
  }
  return { autolink: false, linkOnPaste: false, shouldAutoLink: () => false }
}

/** Keep the GFM features independently of whether bare URLs become links. */
export function createEditorMarkdown(disableAutoLink: boolean) {
  return Markdown.configure({
    marked: disableAutoLink ? createMarkedWithoutBareUrls() : undefined,
    markedOptions: { gfm: true },
  })
}
