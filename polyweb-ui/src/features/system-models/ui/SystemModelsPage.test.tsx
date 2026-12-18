import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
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
  afterEach(() => vi.restoreAllMocks())

  it("loads model summaries and saves the private-endpoints toggle", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(JSON.stringify(SYSTEM_PAYLOAD), { status: 200, headers: { "Content-Type": "application/json" } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ ...SYSTEM_PAYLOAD, revision: 2, allow_private_endpoints: false }), { status: 200, headers: { "Content-Type": "application/json" } }))
    render(<SystemModelsPage />)
    expect(await screen.findByText("OpenRouter · baai/bge-m3")).toBeInTheDocument()
    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2))
  })
})
