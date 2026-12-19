import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { SystemModelsPage } from "./SystemModelsPage"

const BINDING = {
  enabled: true, deployment_mode: "cloud", provider_preset: "openrouter", backend: "openai_compat",
  base_url: "https://openrouter.ai/api/v1", model: "baai/bge-m3", dimensions: 1024, timeout_ms: 5000,
  api_key_configured: false, api_key_hint: null, vault_slot: null, vault_origin: null,
}

const SYSTEM_PAYLOAD = {
  revision: 1, vault_revision: 0, allow_private_endpoints: true, embedding_fingerprint: null,
  embedding: BINDING, rerank: { ...BINDING, enabled: false, backend: "none", dimensions: null },
  decisions: { ...BINDING, enabled: false, backend: "heuristic", base_url: null, model: null, dimensions: null },
  llm: null,
  presets: [{
    id: "openrouter", label: "OpenRouter", deployment_mode: "cloud", protocol: "openai_compat",
    capability_protocols: {}, default_base_url: "https://openrouter.ai/api/v1", capability_base_urls: {},
    discovery_strategy: "openrouter_models", requires_api_key: true, supports_keyless: false,
    docs_url: null, api_key_url: null, supported_capabilities: ["embedding"],
  }],
}

describe("SystemModelsPage shell", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("loads summaries, sends exact PUT body, and supports discard", async () => {
    const stub = installFetchStub((req) => {
      if (req.method === "GET") return ok(SYSTEM_PAYLOAD)
      return ok({ ...SYSTEM_PAYLOAD, revision: 2, allow_private_endpoints: false })
    })
    render(<SystemModelsPage />)
    expect(await screen.findByText("OpenRouter · baai/bge-m3")).toBeInTheDocument()
    const toggle = screen.getByRole("switch", { name: /Allow private network endpoints/i })
    await userEvent.click(toggle)
    await userEvent.click(screen.getByRole("button", { name: /Discard/i }))
    expect(toggle).toHaveAttribute("aria-checked", "true")
    await userEvent.click(toggle)
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    await waitFor(() => expect(stub.requests).toHaveLength(2))
    expect(stub.requests[1].method).toBe("PUT")
    expect(stub.requests[1].url).toBe("/api/v1/system/models/config")
    expect(stub.requests[1].body).toEqual({ expected_revision: 1, allow_private_endpoints: false })
  })

  it("shows plain-language 409 conflict banner with Reload settings recovery and 403 copy", async () => {
    let rev = 1
    let putMode: "conflict" | "forbidden" = "conflict"
    installFetchStub((req) => {
      if (req.method === "GET") return ok({ ...SYSTEM_PAYLOAD, revision: rev })
      if (putMode === "conflict") {
        return err(409, { detail: { code: "SETTINGS_CONFLICT", message: "stale revision" } })
      }
      return err(403, { detail: "forbidden" })
    })
    render(<SystemModelsPage />)
    expect(await screen.findByText("OpenRouter · baai/bge-m3")).toBeInTheDocument()
    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    const alert = await screen.findByRole("alert")
    expect(alert.textContent).toMatch(/changed in another session/i)
    expect(alert.textContent).not.toContain("SETTINGS_CONFLICT")

    rev = 2
    await userEvent.click(screen.getByRole("button", { name: /Reload settings/i }))
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument())

    putMode = "forbidden"
    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    expect(await screen.findByRole("alert")).toHaveTextContent(/do not have permission/i)
  })

  it("disables save during refresh and surfaces post-save refresh failure", async () => {
    let getCount = 0
    const deferred: { resolve?: (res: Response) => void } = {}
    installFetchStub((req) => {
      if (req.method === "PUT") return ok({ ...SYSTEM_PAYLOAD, revision: 2, allow_private_endpoints: false })
      getCount += 1
      if (getCount === 1) return ok(SYSTEM_PAYLOAD)
      return new Promise<Response>((resolve) => { deferred.resolve = resolve })
    })
    render(<SystemModelsPage />)
    expect(await screen.findByText("OpenRouter · baai/bge-m3")).toBeInTheDocument()
    const toggle = screen.getByRole("switch", { name: /Allow private network endpoints/i })
    await userEvent.click(toggle)
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "false"))

    await userEvent.click(toggle)
    await userEvent.click(screen.getByRole("button", { name: /Refresh/i }))
    expect(screen.getByRole("button", { name: /Saving|Save changes/i })).toBeDisabled()
    deferred.resolve?.(err(503, { detail: "unavailable" }))
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not be refreshed/i)
  })
})
