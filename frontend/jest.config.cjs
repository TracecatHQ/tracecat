// jest.config.js
module.exports = {
  setupFilesAfterEnv: ["<rootDir>/jest.setup.js"],
  testEnvironment: "jsdom", // For React components
  transform: {
    "^.+\\.tsx?$": [
      "ts-jest",
      {
        tsconfig: {
          jsx: "react-jsx",
        },
      },
    ],
    // The AI SDK ships ESM only, so its dist files need a CJS transform.
    "^.+\\.m?js$": [
      "ts-jest",
      { tsconfig: { allowJs: true, jsx: "react-jsx", module: "commonjs" } },
    ],
  },
  testPathIgnorePatterns: ["/node_modules/", "/.next/"],
  transformIgnorePatterns: [
    "/node_modules/(?!(\\.pnpm|yaml|ai|@ai-sdk|@shadcn|@workflow|marked)/)",
  ],
  moduleNameMapper: {
    // Mock CSS and other non-JS files before the @/ path alias so aliased
    // stylesheets (e.g. "@/components/.../*.scss") resolve to identity-obj-proxy.
    "\\.(css|less|scss|sass)$": "identity-obj-proxy",
    "\\.(jpg|jpeg|png|gif|eot|otf|webp|svg|ttf|woff|woff2|mp4|webm|wav|mp3|m4a|aac|oga)$":
      "jest-transform-stub",
    "^@/(.*)$": "<rootDir>/src/$1",
    "^lucide-react/dynamicIconImports$":
      "<rootDir>/tests/mocks/lucide-dynamic-icon-imports.js",
    // jsdom resolves the "default" export condition, which points at yaml's
    // ESM browser build. Force the CJS build so Jest can require it.
    "^yaml$": "<rootDir>/node_modules/yaml/dist/index.js",
  },
}
