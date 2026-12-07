/** @type {import('dependency-cruiser').IConfiguration} */
module.exports = {
  forbidden: [
    {
      name: 'no-circular',
      severity: 'error',
      comment: 'Warn or error on circular dependencies to prevent runtime init bugs and broken HMR.',
      from: {},
      to: {
        circular: true,
      },
    },
    {
      name: 'not-to-unresolvable',
      severity: 'error',
      comment: 'Catches broken import paths and uninstalled packages.',
      from: {},
      to: {
        couldNotResolve: true,
      },
    },
    {
      name: 'shared-stays-independent',
      severity: 'error',
      comment:
        'shared/ holds business-agnostic primitives. It must not depend on domains, features, app or legacy services.',
      from: {
        path: '^src/shared/',
      },
      to: {
        path: '^src/(domains|features|app|services)/',
      },
    },
    {
      name: 'domains-stay-below-workflows',
      severity: 'error',
      comment:
        'domains/ own business models and data. They must not depend on features (screens/workflows) or app (composition).',
      from: {
        path: '^src/domains/',
      },
      to: {
        path: '^src/(features|app)/',
      },
    },
    {
      name: 'features-stay-below-app',
      severity: 'error',
      comment: 'features/ must not depend on app/. Move shared constants down to domains/ or shared/.',
      from: {
        path: '^src/features/',
      },
      to: {
        path: '^src/app/',
      },
    },
    {
      name: 'no-sibling-feature-imports',
      severity: 'error',
      comment:
        'A feature must not import another feature. Compose them in app/ (children, render props, slots) or move the shared logic down to a domain.',
      from: {
        path: '^src/features/([^/]+)/',
      },
      to: {
        path: '^src/features/[^/]+/',
        pathNot: '^src/features/$1/',
      },
    },
    {
      name: 'features-public-entry-only',
      severity: 'error',
      comment:
        'Code outside a feature imports it only through src/features/<feature>/index.ts. Unit tests may reach internals directly.',
      from: {
        path: '^src/',
        pathNot: ['^src/features/', '\\.test\\.(ts|tsx)$', '\\.spec\\.(ts|tsx)$'],
      },
      to: {
        path: '^src/features/[^/]+/',
        pathNot: '^src/features/[^/]+/index\\.ts$',
      },
    },
    {
      name: 'no-prod-to-test',
      severity: 'error',
      comment: 'Production code must never import shared unit-test fixtures or harnesses from src/test/.',
      from: {
        path: '^src/',
        pathNot: ['^src/test/', '\\.test\\.(ts|tsx)$', '\\.spec\\.(ts|tsx)$'],
      },
      to: {
        path: '^src/test/',
      },
    },
    {
      name: 'no-orphans',
      severity: 'warn',
      comment: 'Warns on unused files that are never imported anywhere.',
      from: {
        orphan: true,
        pathNot: [
          '(^|/)\\.[^/]+', // dotfiles
          '\\.d\\.ts$',
          '(^|/)index\\.html$',
          '(^|/)src/main\\.tsx$',
          '(^|/)src/App\\.tsx$',
          '(^|/)vite\\.config\\.ts$',
          '(^|/)vitest\\.config\\.ts$',
          '(^|/)playwright\\.config\\.ts$',
          '\\.test\\.(ts|tsx|js|jsx)$',
          '\\.spec\\.(ts|tsx|js|jsx)$',
          '(^|/)src/test/setup\\.ts$',
          '(^|/)src/test/resource-metrics\\.ts$',
          'tests/steps/.*',
        ],
      },
      to: {},
    },
  ],
  options: {
    doNotFollow: {
      path: 'node_modules',
    },
    exclude: {
      path: [
        'node_modules',
        'dist',
        'features-gen',
        'playwright-report',
        'test-results',
        'references',
        'coverage',
        '\\.stryker-tmp',
      ],
    },
    tsPreCompilationDeps: true,
    tsConfig: {
      fileName: 'tsconfig.app.json',
    },
    enhancedResolveOptions: {
      exportsFields: ['exports'],
      conditionNames: ['import', 'require', 'node', 'default', 'types'],
      mainFields: ['module', 'main', 'types', 'typings'],
      extensions: ['.ts', '.tsx', '.js', '.jsx', '.json'],
    },
    reporterOptions: {
      text: {
        highlightFocused: true,
      },
    },
  },
};
