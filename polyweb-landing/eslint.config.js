import js from "@eslint/js"
import reactHooks from "eslint-plugin-react-hooks"
import globals from "globals"
import tseslint from "typescript-eslint"

const monorepoIsolation = {
  group: ["../../polyweb-ui/*", "../../polyweb-docs/*", "../../src/*"],
  message: "polyweb-landing must stay independent from other monorepo packages.",
}

export default tseslint.config(
  { ignores: ["dist"] },
  {
    extends: [js.configs.recommended, ...tseslint.configs.recommended],
    files: ["**/*.{ts,tsx}"],
    languageOptions: {
      ecmaVersion: 2022,
      globals: globals.browser,
    },
    plugins: {
      "react-hooks": reactHooks,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      // Same budgets as polyweb-ui: cyclomatic complexity per function and
      // physical lines per file (blank lines and comments count).
      complexity: ["error", { max: 10 }],
      "max-lines": ["error", { max: 500, skipBlankLines: false, skipComments: false }],
      "no-restricted-imports": ["error", { patterns: [monorepoIsolation] }],
    },
  },
  {
    files: ["src/data.ts"],
    rules: {
      "no-restricted-imports": [
        "error",
        {
          patterns: [
            monorepoIsolation,
            {
              group: ["./components/*", "./App*", "./main*"],
              message: "src/data.ts is pure data and must not import components or the app shell.",
            },
          ],
        },
      ],
    },
  },
  {
    files: ["src/components/ui.tsx"],
    rules: {
      "no-restricted-imports": [
        "error",
        {
          patterns: [
            monorepoIsolation,
            {
              group: ["./*", "!./ui*", "../App*", "../main*"],
              message:
                "src/components/ui.tsx holds shared primitives and must not import section components or the app shell.",
            },
          ],
        },
      ],
    },
  },
  {
    files: ["src/components/**/*.{ts,tsx}"],
    ignores: ["src/components/ui.tsx"],
    rules: {
      "no-restricted-imports": [
        "error",
        {
          patterns: [
            monorepoIsolation,
            {
              group: ["../App*", "../main*"],
              message: "Components must stay below App.tsx and main.tsx.",
            },
          ],
        },
      ],
    },
  },
  {
    files: ["**/*.test.{ts,tsx}", "**/*.spec.{ts,tsx}", "**/tests/**/*.{ts,tsx}"],
    rules: {
      complexity: "off",
      "max-lines": "off",
    },
  },
)
