import js from '@eslint/js';
import globals from 'globals';
import react from 'eslint-plugin-react';
import reactHooks from 'eslint-plugin-react-hooks';
import reactRefresh from 'eslint-plugin-react-refresh';
import tseslint from 'typescript-eslint';

// Quality findings fail `pnpm lint`: every recommended react-hooks rule that
// ships as a warning becomes an error, like the budgets below.
const asErrors = (rules) =>
  Object.fromEntries(
    Object.entries(rules).map(([name, setting]) => {
      if (setting === 'warn' || setting === 1) return [name, 'error'];
      if (Array.isArray(setting) && (setting[0] === 'warn' || setting[0] === 1)) {
        return [name, ['error', ...setting.slice(1)]];
      }
      return [name, setting];
    }),
  );

export default tseslint.config(
  {
    ignores: [
      '**/node_modules/**',
      '**/dist/**',
      '**/coverage/**',
      '**/features-gen/**',
      '**/references/**',
      '**/playwright-report/**',
      '**/test-results/**',
      '**/blob-report/**',
      '**/.system_generated/**',
      '**/.stryker-tmp/**',
      '**/reports/**',
      '**/.reports/**',
      // Bombadil specs have their own typecheck and CI workflow (ui-bombadil).
      '**/bombadil/**',
      '.dependency-cruiser.cjs',
      '**/*.cjs',
    ],
  },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ['**/*.{ts,tsx}'],
    plugins: {
      react,
      'react-hooks': reactHooks,
      'react-refresh': reactRefresh,
    },
    settings: {
      react: {
        version: '19.0',
      },
    },
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      globals: {
        ...globals.browser,
        ...globals.node,
      },
      parserOptions: {
        ecmaFeatures: {
          jsx: true,
        },
      },
    },
    rules: {
      ...asErrors(reactHooks.configs.recommended.rules),
      'react-refresh/only-export-components': [
        'error',
        { allowConstantExport: true },
      ],

      // React Architectural & Component Rules
      // 1. Prevents putting multiple components in a single file
      'react/no-multi-comp': ['error', { ignoreStateless: false }],

      // 2. Caps the total file size to stop monolith files. Every physical
      //    line counts, so the limit matches `wc -l`.
      'max-lines': [
        'error',
        {
          max: 500,
          skipBlankLines: false,
          skipComments: false,
        },
      ],

      // Cyclomatic Complexity: Max number of independent execution paths in a function
      'complexity': ['error', { max: 10 }],

      // Max Nesting Depth: Prevents deeply nested control structures (if, for, etc.)
      'max-depth': ['error', 4],

      // Max Nested Callbacks: Limits callback hell
      'max-nested-callbacks': ['error', 3],

      // Max Parameters: Encourages options/props objects instead of many positional arguments
      'max-params': ['error', 4],

      // Max Lines Per Function: Encourages decomposition of oversized monolithic functions
      'max-lines-per-function': [
        'error',
        {
          max: 100,
          skipBlankLines: true,
          skipComments: true,
          IIFEs: true,
        },
      ],

      // TypeScript Quality Defaults
      '@typescript-eslint/no-unused-vars': [
        'error',
        {
          argsIgnorePattern: '^_',
          varsIgnorePattern: '^_',
        },
      ],
      '@typescript-eslint/no-explicit-any': 'error',

      // Ban raw dialog primitives & unpaired overlays outside src/shared/ui/dialog.tsx
      // so dialog-overlay and data-slot="dialog-content" always stay paired (#256 -> #297).
      'no-restricted-imports': [
        'error',
        {
          paths: [
            {
              name: '@base-ui/react/dialog',
              message:
                'Do not import @base-ui/react/dialog directly. Use <DialogContent> (or <DialogPopup>) from "@/shared/ui/dialog" so dialog-overlay and dialog-content stay paired.',
            },
            {
              name: '@/shared/ui/dialog',
              importNames: ['DialogOverlay'],
              message:
                'Do not import DialogOverlay directly. Use <DialogContent> (or <DialogPopup>) from "@/shared/ui/dialog" so dialog-overlay and dialog-content stay paired.',
            },
          ],
        },
      ],
      'no-restricted-syntax': [
        'error',
        {
          selector: "JSXOpeningElement[name.name='DialogOverlay']",
          message:
            'Do not render <DialogOverlay> directly outside src/shared/ui/dialog.tsx. Use <DialogContent> (or <DialogPopup>) from "@/shared/ui/dialog" so dialog-overlay and dialog-content stay paired.',
        },
      ],
    },
  },
  {
    files: ['src/components/ui/**/*.{ts,tsx}'],
    rules: {
      'react-refresh/only-export-components': 'off',
      'react/no-multi-comp': 'off',
    },
  },
  {
    // Slice 4: relocated compound primitives keep the components/ui
    // multi-export exception (plan: do not split those further).
    files: [
      'src/shared/ui/button.tsx',
      'src/shared/ui/dialog.tsx',
      'src/shared/ui/popover.tsx',
      'src/shared/ui/table.tsx',
      'src/shared/ui/tabs.tsx',
      'src/shared/ui/tooltip.tsx',
    ],
    rules: {
      'react-refresh/only-export-components': 'off',
      'react/no-multi-comp': 'off',
    },
  },
  {
    files: ['src/shared/ui/dialog.tsx'],
    rules: {
      'no-restricted-imports': 'off',
      'no-restricted-syntax': 'off',
    },
  },
  {
    files: [
      '**/*.test.{ts,tsx,js,jsx}',
      '**/*.spec.{ts,tsx,js,jsx}',
      '**/tests/**/*.{ts,tsx,js,jsx}',
      '**/*.steps.ts',
      // Shared test fixtures, stubs and render harnesses for the unit tests.
      'src/test/**/*.{ts,tsx,js,jsx}',
    ],
    rules: {
      // Tests naturally group many assertions in describe blocks and use empty fixture patterns
      'max-lines': 'off',
      'max-lines-per-function': 'off',
      'max-nested-callbacks': 'off',
      'max-params': 'off',
      'no-empty-pattern': 'off',
      'require-yield': 'off',
      'complexity': 'off',
      'react/no-multi-comp': 'off',
      '@typescript-eslint/no-explicit-any': 'off',
      '@typescript-eslint/no-unused-vars': [
        'error',
        {
          argsIgnorePattern: '^_',
          varsIgnorePattern: '^(_|Given|When|Then|Step|Before|After|BeforeAll|AfterAll)$',
        },
      ],
    },
  },
);

