import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import type { SystemModelsConfigResponse } from "@/domains/models"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { discoveryFixture, systemModelsFixture } from "@/test/modelsFixtures"
import { SystemModelsPage } from "./SystemModelsPage"

const BINDING: SystemModelsConfigResponse["embedding"] = {
  ...systemModelsFixture().embedding,
  enabled: true, deployment_mode: "cloud", provider_preset: "openrouter", backend: "openai_compat",
  base_url: "https://openrouter.ai/api/v1", model: "baai/bge-m3", dimensions: 1024, timeout_ms: 5000,
  api_key_configured: true, api_key_hint: "****1234", vault_slot: "cache.embedding.r1", vault_origin: "https://openrouter.ai:443",
}

const SYSTEM_PAYLOAD = systemModelsFixture({
  revision: 1, vault_revision: 1, allow_private_endpoints: true, embedding_fingerprint: "fp-abc",
  embedding: BINDING, rerank: { ...BINDING, enabled: false, backend: "none", base_url: null, dimensions: null, api_key_configured: false, api_key_hint: null, vault_origin: null },
  decisions: { ...BINDING, enabled: true, deployment_mode: "local", provider_preset: "custom", backend: "heuristic", base_url: null, model: null, dimensions: null, api_key_configured: false, api_key_hint: null, vault_origin: null },
  llm: null,
  presets: [
    {
      id: "openrouter", label: "OpenRouter", deployment_mode: "cloud", protocol: "openai_compat",
      capability_protocols: { decisions: "systemone_http" }, default_base_url: "https://openrouter.ai/api/v1",
      capability_base_urls: { decisions: "https://openrouter.ai" }, discovery_strategy: "openrouter_models",
      requires_api_key: true, supports_keyless: false, docs_url: null, api_key_url: "https://openrouter.ai/keys",
      supported_capabilities: ["embedding", "rerank", "decisions"],
    },
    {
      id: "openai", label: "OpenAI", deployment_mode: "cloud", protocol: "openai_compat",
      capability_protocols: {}, default_base_url: "https://api.openai.com/v1", capability_base_urls: {},
      discovery_strategy: "openai_models", requires_api_key: true, supports_keyless: false,
      docs_url: null, api_key_url: "https://platform.openai.com/api-keys", supported_capabilities: ["embedding"],
    },
    {
      id: "ollama", label: "Ollama", deployment_mode: "local", protocol: "openai_compat",
      capability_protocols: {}, default_base_url: "http://localhost:11434/v1", capability_base_urls: {},
      discovery_strategy: "ollama_tags", requires_api_key: false, supports_keyless: true,
      docs_url: null, api_key_url: null, supported_capabilities: ["embedding"],
    },
  ],
})

const DISCOVERED = discoveryFixture([{ id: "baai/bge-m3", dimensions: 1024 }])

describe("SystemModelsPage with dynamic model picker", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("discovers models, preserves :443 vault_origin/key-reset/mode/protocol/tabs/discard invariants", async () => {
    installFetchStub((req) => {
      if (req.url.endsWith("/api/v1/system/models/discover")) return ok(DISCOVERED)
      return req.method === "PUT" ? ok({ ...SYSTEM_PAYLOAD, revision: 2 }) : ok(SYSTEM_PAYLOAD)
    })
    render(<SystemModelsPage />)
    expect(await screen.findByText("baai/bge-m3")).toBeInTheDocument()
    expect(screen.getByText("Stored in vault")).toBeInTheDocument()
    expect(screen.getByText("****1234")).toBeInTheDocument()
    expect(screen.queryByText(/belongs to the previous endpoint/i)).not.toBeInTheDocument()

    await userEvent.click(screen.getByLabelText("Clear stored key on save"))
    expect(screen.getByLabelText("API key")).toBeDisabled()
    await userEvent.click(screen.getByRole("button", { name: /OpenAI/ }))
    expect(screen.getByLabelText("API key")).not.toBeDisabled()
    expect(screen.getByText(/belongs to the previous endpoint/i)).toBeInTheDocument()
    expect(screen.getByText(/starts a fresh vector namespace/i)).toBeInTheDocument()

    expect(screen.getByRole("combobox", { name: "Protocol" })).toBeInTheDocument()
    await userEvent.click(screen.getByRole("radio", { name: /Local/i }))
    expect(screen.getByLabelText("Endpoint URL")).toHaveValue("http://localhost:11434/v1")
    await userEvent.click(screen.getByRole("button", { name: /Discard/i }))
    expect(screen.getByLabelText("Endpoint URL")).toHaveValue("https://openrouter.ai/api/v1")

    await userEvent.click(screen.getByRole("tab", { name: /Decisions/ }))
    expect(screen.getByRole("switch", { name: /Enable decisions/i })).toHaveAttribute("aria-checked", "false")
    expect(screen.queryByLabelText("Custom model ID")).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole("tab", { name: /Reranking/ }))
    await userEvent.click(screen.getByRole("switch", { name: /Enable reranking/i }))
    expect(await screen.findByLabelText("Custom model ID")).toBeInTheDocument()
    await userEvent.type(screen.getByLabelText("Custom model ID"), "bge-reranker")
    await userEvent.click(screen.getByRole("button", { name: /Discard/i }))
    expect(screen.queryByLabelText("Custom model ID")).not.toBeInTheDocument()
  })

  it("handles initial load failure, 409 conflict recovery, exact PUT payload, and 403 permission denial", async () => {
    let gets = 0
    let putMode: "conflict" | "ok" | "forbidden" = "conflict"
    const stub = installFetchStub((req) => {
      if (req.url.endsWith("/api/v1/system/models/discover")) return ok(DISCOVERED)
      if (req.method === "GET") return ++gets === 1 ? err(500, { detail: "down" }) : ok(SYSTEM_PAYLOAD)
      if (putMode === "conflict") return err(409, { detail: { code: "SETTINGS_CONFLICT", message: "changed" } })
      if (putMode === "forbidden") return err(403, { detail: "forbidden" })
      return ok({ ...SYSTEM_PAYLOAD, revision: 2, allow_private_endpoints: false })
    })
    render(<SystemModelsPage />)
    expect(await screen.findByText("Could not load model settings")).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("baai/bge-m3")).toBeInTheDocument()

    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    expect(await screen.findByText(/Model settings changed since you opened this page/i)).toBeInTheDocument()
    putMode = "ok"
    await userEvent.click(screen.getByRole("button", { name: "Reload settings" }))
    await waitFor(() => expect(screen.queryByText(/Model settings changed/i)).not.toBeInTheDocument())

    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    await waitFor(() => expect(stub.requests.filter((r) => r.method === "PUT")).toHaveLength(2))
    const okPut = stub.requests.filter((r) => r.method === "PUT")[1]
    expect(okPut.url).toBe("/api/v1/system/models/config")
    expect(okPut.body).toEqual({ expected_revision: 1, allow_private_endpoints: false })

    putMode = "forbidden"
    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    expect(await screen.findByText(/You do not have permission to change model settings/i)).toBeInTheDocument()
  })

  it("keeps Endpoint URL and Dimensions mounted across invalid/valid edits and surfaces post-save refresh failure", async () => {
    let getCount = 0
    const deferred: { resolve?: (res: Response) => void } = {}
    installFetchStub((req) => {
      if (req.url.endsWith("/api/v1/system/models/discover")) return ok(DISCOVERED)
      if (req.method === "PUT") return ok({ ...SYSTEM_PAYLOAD, revision: 2, allow_private_endpoints: false })
      getCount += 1
      if (getCount === 1) return ok(SYSTEM_PAYLOAD)
      return new Promise<Response>((resolve) => { deferred.resolve = resolve })
    })
    render(<SystemModelsPage />)
    expect(await screen.findByText("baai/bge-m3")).toBeInTheDocument()

    const urlInput = screen.getByLabelText("Endpoint URL")
    await userEvent.clear(urlInput)
    await userEvent.type(urlInput, "ftp://bad")
    expect(screen.getByRole("alert")).toHaveTextContent(/http/i)
    await userEvent.clear(urlInput)
    await userEvent.type(urlInput, "https://new.example/v1")
    expect(urlInput).toHaveValue("https://new.example/v1")
    expect(urlInput).toHaveFocus()

    const dimsInput = screen.getByLabelText("Dimensions")
    await userEvent.clear(dimsInput)
    await userEvent.type(dimsInput, "12")
    expect(screen.getByRole("alert")).toHaveTextContent(/64|4,096|dimension/i)
    await userEvent.clear(dimsInput)
    await userEvent.type(dimsInput, "1024")
    expect(dimsInput).toHaveValue(1024)
    expect(dimsInput).toHaveFocus()

    await userEvent.click(screen.getByRole("button", { name: /Discard/i }))
    const toggle = screen.getByRole("switch", { name: /Allow private network endpoints/i })
    await userEvent.click(toggle)
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "false"))

    await userEvent.click(screen.getAllByRole("button", { name: /^Refresh$/i })[0])
    expect(screen.getByRole("button", { name: /Refreshing/i })).toBeDisabled()
    deferred.resolve?.(err(503, { detail: "unavailable" }))
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not be refreshed/i)
  })
})
