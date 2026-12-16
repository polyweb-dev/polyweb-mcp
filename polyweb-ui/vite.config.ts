import fs from "node:fs"
import path from "node:path"
import react, { reactCompilerPreset } from "@vitejs/plugin-react"
import babel from "@rolldown/plugin-babel"
import { defineConfig, loadEnv, type Plugin } from "vite"
import tailwindcss from "@tailwindcss/vite"

/** Backend origin used by the dev/preview proxy when none is configured. */
const DEFAULT_BACKEND_URL = "http://127.0.0.1:8001"

interface BuildIdentity {
  version: string
  git_sha: string
  channel: "stable" | "beta" | "nightly" | "dev"
  built_at: string
}

function readPackageVersion(): string {
  try {
    const pkg = JSON.parse(
      fs.readFileSync(path.resolve(import.meta.dirname, "package.json"), "utf8")
    ) as { version?: string }
    return pkg.version || "0.1.0"
  } catch {
    return "0.1.0"
  }
}

function resolveBuildIdentity(env: Record<string, string | undefined>): BuildIdentity {
  const rawChannel = env.VITE_POLYWEB_CHANNEL || env.POLYWEB_RELEASE_CHANNEL || "dev"
  const channel: BuildIdentity["channel"] =
    rawChannel === "stable" || rawChannel === "beta" || rawChannel === "nightly"
      ? rawChannel
      : "dev"
  return {
    version: env.VITE_POLYWEB_VERSION || readPackageVersion(),
    git_sha: env.VITE_POLYWEB_GIT_SHA || "dev",
    channel,
    built_at: env.VITE_POLYWEB_BUILT_AT || "dev",
  }
}

/** Emit `/build-info.json` on build and serve it in dev so the updater can verify UI identity. */
function buildInfoPlugin(identity: BuildIdentity): Plugin {
  const payload = JSON.stringify(identity, null, 2) + "\n"
  return {
    name: "polyweb-build-info",
    generateBundle() {
      this.emitFile({
        type: "asset",
        fileName: "build-info.json",
        source: payload,
      })
    },
    configureServer(server) {
      server.middlewares.use("/build-info.json", (_req, res) => {
        res.setHeader("Content-Type", "application/json")
        res.setHeader("Cache-Control", "no-store")
        res.end(payload)
      })
    },
  }
}

/**
 * Proxy entries for one backend origin. Provider-querying routes plus the
 * monitoring, control-plane, trace read, account, and role APIs all live on the
 * API server. The account prefixes keep the browser on one origin, so the
 * refresh cookie and the `X-Polyweb-Client` marker reach the backend
 * unchanged.
 */
function proxyFor(backendUrl: string) {
  return {
    "/search": backendUrl,
    "/fetch": backendUrl,
    "/stats": backendUrl,
    "/dashboard": backendUrl,
    "/api": backendUrl,
    "/auth": backendUrl,
    "/users": backendUrl,
    "/health": backendUrl,
  }
}

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  const rootDir = path.resolve(import.meta.dirname, "..")
  // Shell environment wins over .env files, so a session can point the UI at
  // a different backend or port without changing committed defaults.
  const env = {
    ...loadEnv(mode, rootDir, ["VITE_", "POLYWEB_"]),
    ...loadEnv(mode, process.cwd(), ["VITE_", "POLYWEB_"]),
    ...process.env,
  }
  const backendPort = env.POLYWEB_API_PORT || "8001"
  const backendUrl =
    env.VITE_BACKEND_URL ||
    (env.POLYWEB_API_PORT ? `http://127.0.0.1:${backendPort}` : DEFAULT_BACKEND_URL)
  const port = Number(env.VITE_PORT || 5174)
  const buildIdentity = resolveBuildIdentity(env)
  // A worktree remaps the MCP port in its .env (POLYWEB_MCP_PORT); the agent
  // setup snippets read it so they point at this stack's MCP server.
  const mcpPort = env.VITE_POLYWEB_MCP_PORT || env.POLYWEB_MCP_PORT || ""

  return {
    define: {
      __POLYWEB_BUILD__: JSON.stringify(buildIdentity),
      "import.meta.env.VITE_POLYWEB_MCP_PORT": JSON.stringify(mcpPort),
    },
    build: {
      license: { fileName: "THIRD_PARTY_LICENSES.md" },
    },
    plugins: [
      react(),
      babel({ presets: [reactCompilerPreset()] }),
      tailwindcss(),
      buildInfoPlugin(buildIdentity),
    ],
    resolve: {
      alias: {
        "@": path.resolve(import.meta.dirname, "./src"),
      },
    },
    server: {
      port,
      proxy: proxyFor(backendUrl),
    },
    preview: {
      port,
      proxy: proxyFor(backendUrl),
    },
  }
})
