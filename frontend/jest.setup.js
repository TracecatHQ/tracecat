// Import jest-dom extensions
require("@testing-library/jest-dom")

// Add TextEncoder/TextDecoder polyfills for jsdom
global.TextEncoder = require("util").TextEncoder
global.TextDecoder = require("util").TextDecoder

// Add Web Streams API polyfills for AI SDK
const {
  TransformStream,
  ReadableStream,
  WritableStream,
} = require("node:stream/web")
global.TransformStream = TransformStream
global.ReadableStream = ReadableStream
global.WritableStream = WritableStream

// jsdom does not expose structuredClone (used by @shadcn/helpers)
if (typeof global.structuredClone !== "function") {
  const v8 = require("node:v8")
  global.structuredClone = (value) => v8.deserialize(v8.serialize(value))
}

// jsdom does not implement scrollIntoView (used by cmdk selection)
if (typeof Element !== "undefined") {
  Element.prototype.scrollIntoView = jest.fn()
}

// jsdom does not measure text (used by CodeMirror, on a timer)
if (typeof Range !== "undefined") {
  Range.prototype.getClientRects = () => document.body.getClientRects()
}

// jsdom does not implement ResizeObserver (used by useOverflowBadges and other
// layout-measuring hooks). Provide a no-op stub so components that observe
// element size can mount under jsdom.
global.ResizeObserver = class ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

// Mock next-runtime-env
jest.mock("next-runtime-env", () => ({
  env: jest.fn((key) => process.env[key] || ""),
}))

// Mock use-stick-to-bottom (UI utility)
jest.mock("use-stick-to-bottom", () => {
  const StickToBottom = ({ children }) => children
  StickToBottom.Content = ({ children }) => children
  return {
    StickToBottom,
    useStickToBottomContext: () => ({
      isAtBottom: true,
      scrollRef: { current: null },
      scrollToBottom: jest.fn(),
    }),
  }
})

// Mock nanoid
jest.mock("nanoid", () => ({
  nanoid: () => "test-id",
}))

// Mock react-markdown
jest.mock("react-markdown", () => ({
  __esModule: true,
  default: ({ children }) => children,
}))

// Mock streamdown
jest.mock("streamdown", () => ({
  Streamdown: ({ children }) => children,
}))

// Mock rehype-katex and rehype-sanitize (ESM-only) for Jest
jest.mock("rehype-katex", () => {
  const plugin = () => (tree) => tree
  return plugin
})
jest.mock("rehype-sanitize", () => {
  const plugin = () => (tree) => tree
  plugin.default = plugin
  plugin.defaultSchema = { attributes: {} }
  return plugin
})

// Mock react-syntax-highlighter
jest.mock("react-syntax-highlighter", () => ({
  Prism: ({ children }) => children,
  PrismLight: ({ children }) => children,
}))

jest.mock("react-syntax-highlighter/dist/esm/styles/prism", () => ({
  oneDark: {},
  oneLight: {},
}))

// Mock motion/react
jest.mock("motion/react", () => {
  const React = require("react")
  return {
    motion: {
      div: ({ children, ...props }) =>
        React.createElement("div", props, children),
      button: ({ children, ...props }) =>
        React.createElement("button", props, children),
    },
    AnimatePresence: ({ children }) => children,
  }
})

// Alternatively,
// pnpm add -D dotenv
// require("dotenv").config()
