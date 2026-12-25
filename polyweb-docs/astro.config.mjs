import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "astro/config";
import starlight from "@astrojs/starlight";

// Default dev-server port. No worktree uses this port today:
// UI uses 5174-5178, landing uses 5274, backend/MCP use 8000+.
const DEFAULT_DOCS_PORT = 5284;

function docsPort() {
  if (process.env.POLYWEB_DOCS_PORT) {
    return Number(process.env.POLYWEB_DOCS_PORT);
  }
  try {
    const rootEnv = fs.readFileSync(
      path.resolve(import.meta.dirname, "..", ".env"),
      "utf8",
    );
    const match = /^POLYWEB_DOCS_PORT\s*=\s*(\d+)/m.exec(rootEnv);
    if (match) {
      return Number(match[1]);
    }
  } catch {
    // No root .env file: use the default port.
  }
  return DEFAULT_DOCS_PORT;
}

function docsBase() {
  const raw = (process.env.POLYWEB_DOCS_BASE || "/").trim();
  if (!raw || raw === "/") return "/";
  return `/${raw.replace(/^\/+|\/+$/g, "")}/`;
}

const SHARED_UNSCOPED_PREFIXES = [
  "/releases/",
  "/versions/",
  "/beta/",
  "/nightly/",
  "/versions.json",
  "/favicon",
];

/** Rewrite root-relative internal HTML links into the active version base (`/beta/`, `/nightly/`). */
function scopeVersionedLinksIntegration(base) {
  return {
    name: "polyweb-scope-versioned-links",
    hooks: {
      "astro:build:done": ({ dir }) => {
        if (base === "/") return;
        const root = fileURLToPath(dir);
        const rewriteDir = (current) => {
          for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
            const full = path.join(current, entry.name);
            if (entry.isDirectory()) {
              rewriteDir(full);
            } else if (entry.name.endsWith(".html")) {
              const raw = fs.readFileSync(full, "utf8");
              const updated = raw.replace(/href="(\/[^"]*)"/g, (match, href) => {
                if (
                  href.startsWith("//") ||
                  href.startsWith(base) ||
                  href === "/" ||
                  SHARED_UNSCOPED_PREFIXES.some((prefix) => href.startsWith(prefix))
                ) {
                  return match;
                }
                return `href="${base}${href.slice(1)}"`;
              });
              if (updated !== raw) fs.writeFileSync(full, updated, "utf8");
            }
          }
        };
        rewriteDir(root);
      },
    },
  };
}

const activeBase = docsBase();

// https://starlight.astro.build/reference/configuration/
export default defineConfig({
  site: "https://docs.polyweb.dev",
  base: activeBase,
  vite: {
    build: {
      license: { fileName: "THIRD_PARTY_LICENSES.md" },
    },
  },
  server: { host: "127.0.0.1", port: docsPort() },
  preview: { host: "127.0.0.1", port: docsPort() },
  integrations: [
    scopeVersionedLinksIntegration(activeBase),
    starlight({
      title: "Polyweb",
      description:
        "Install Polyweb with Docker and run web search and page fetch across 10 providers via REST API, CLI, or MCP.",
      logo: {
        src: "./src/assets/logo.webp",
        alt: "Polyweb",
      },
      favicon: "/favicon.png",
      social: [
        {
          icon: "github",
          label: "GitHub",
          href: "https://github.com/polyweb-dev/polyweb-mcp",
        },
      ],
      components: {
        Hero: "./src/components/Hero.astro",
        Header: "./src/components/VersionHeader.astro",
        MobileMenuFooter: "./src/components/MobileMenuFooter.astro",
        Banner: "./src/components/VersionBanner.astro",
      },
      sidebar: [
        {
          label: "Get started",
          items: [
            { label: "Quick start (Docker)", slug: "quick-start" },
            { label: "Your first search", slug: "guides/first-search" },
            { label: "Manual setup", slug: "setup/manual" },
            { label: "Configuration", slug: "setup/configuration" },
            { label: "Back up and upgrade", slug: "setup/backup-and-upgrade" },
            { label: "Admin accounts", slug: "setup/admin-accounts" },
          ],
        },
        {
          label: "Concepts",
          items: [
            { label: "Projects and roles", slug: "concepts/projects-and-roles" },
            { label: "Authentication and keys", slug: "concepts/authentication" },
            { label: "Routing", slug: "concepts/routing" },
            { label: "Rate limits and budgets", slug: "concepts/limits-and-budgets" },
            { label: "Caching and result replay", slug: "concepts/caching" },
          ],
        },
        {
          label: "Dashboard",
          items: [
            { label: "Dashboard tour", slug: "dashboard/overview" },
            { label: "Sign in and account", slug: "dashboard/account" },
            { label: "Provider keys and pools", slug: "dashboard/provider-keys" },
            { label: "Project providers", slug: "dashboard/project-providers" },
            { label: "Project API keys", slug: "dashboard/api-keys" },
            { label: "Project settings and caching", slug: "dashboard/project" },
            { label: "Playground", slug: "dashboard/playground" },
            { label: "Activity and traces", slug: "dashboard/activity" },
            { label: "Usage", slug: "dashboard/usage" },
            { label: "System administration", slug: "dashboard/system-admin" },
            { label: "System cache", slug: "dashboard/system-cache" },
          ],
        },
        {
          label: "MCP server",
          items: [
            { label: "Connect an agent", slug: "mcp/connect" },
            { label: "search tool", slug: "mcp/search-tool" },
            { label: "fetch tool", slug: "mcp/fetch-tool" },
            { label: "get_result tool", slug: "mcp/get-result-tool" },
            { label: "Admin MCP server", slug: "mcp/admin" },
          ],
        },
        {
          label: "CLI",
          items: [
            { label: "Search & fetch CLI (polyweb)", slug: "cli/search-and-fetch" },
            { label: "Admin CLI (polyweb-admin)", slug: "cli/admin" },
          ],
        },
        {
          label: "REST API",
          items: [
            { label: "Overview and auth", slug: "api/overview" },
            { label: "POST /search", slug: "api/search" },
            { label: "POST /fetch", slug: "api/fetch" },
            { label: "Examples", slug: "api/examples" },
          ],
        },
        {
          label: "Providers",
          items: [
            { label: "Provider overview", slug: "providers/overview" },
            { label: "Provider reference", slug: "providers/reference" },
            { label: "Request options", slug: "providers/request-options" },
            { label: "ScrapeCreators guide", slug: "providers/scrapecreators" },
          ],
        },
        {
          label: "Reference",
          items: [
            { label: "Release notes", slug: "releases" },
            { label: "Troubleshooting", slug: "reference/troubleshooting" },
            { label: "Security", slug: "reference/security" },
            { label: "Contributing", slug: "reference/contributing" },
          ],
        },
      ],
    }),
  ],
});
