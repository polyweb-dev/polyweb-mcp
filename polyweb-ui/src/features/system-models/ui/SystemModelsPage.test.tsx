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
  embedding: BINDING, rerank: { ...BINDING, enabled: false, backend: "none", base_url: null, dimensions: null },
  decisions: { ...BINDING, enabled: true, deployment_mode: "local", provider_preset: "custom", backend: "heuristic", base_url: null, model: null, dimensions: null },
  llm: null,
  presets: [{
    id: "openrouter", label: "OpenRouter", deployment_mode: "cloud", protocol: "openai_compat",
    capability_protocols: { decisions: "systemone_http" }, default_base_url: "https://openrouter.ai/api/v1",
    capability_base_urls: { decisions: "https://openrouter.ai" }, discovery_strategy: "openrouter_models",
    requires_api_key: true, supports_keyless: false, docs_url: null, api_key_url: null,
    supported_capabilities: ["embedding", "rerank", "decisions"],
  }],
}

describe("SystemModelsPage controller & tabs", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("aligns default heuristic Decisions switch with off tab, discards edits, and sends exact PUT body", async () => {
    const stub = installFetchStub((req) => (
      req.method === "PUT" ? ok({ ...SYSTEM_PAYLOAD, revision: 2, allow_private_endpoints: false }) : ok(SYSTEM_PAYLOAD)
    ))
    render(<SystemModelsPage />)
    expect(await screen.findByText("OpenRouter · baai/bge-m3")).toBeInTheDocument()

    await userEvent.click(screen.getByRole("tab", { name: /Decisions/ }))
    const decSwitch = screen.getByRole("switch", { name: /Off/i })
    expect(decSwitch).toHaveAttribute("aria-checked", "false")
    expect(screen.queryByLabelText("Model ID")).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole("tab", { name: /Reranking/ }))
    await userEvent.click(screen.getByRole("switch", { name: /Off|Enabled/i }))
    await userEvent.type(screen.getByLabelText("Model ID"), "bge-reranker")
    await userEvent.click(screen.getByRole("button", { name: /Discard/i }))
    expect(screen.queryByLabelText("Model ID")).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    await waitFor(() => expect(stub.requests.filter((r) => r.method === "PUT")).toHaveLength(1))
    const put = stub.requests.find((r) => r.method === "PUT")
    expect(put?.url).toBe("/api/v1/system/models/config")
    expect(put?.body).toEqual({ expected_revision: 1, allow_private_endpoints: false })
  })

  it("handles initial load failure, 409 conflict recovery, and 403 permission denial", async () => {
    let gets = 0
    let putStatus: 409 | 403 = 409
    installFetchStub((req) => {
      if (req.method === "GET") return ++gets === 1 ? err(500, { detail: "down" }) : ok(SYSTEM_PAYLOAD)
      return putStatus === 409
        ? err(409, { detail: { code: "SETTINGS_CONFLICT", message: "changed" } })
        : err(403, { detail: "forbidden" })
    })
    render(<SystemModelsPage />)
    expect(await screen.findByText("Could not load model settings")).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("OpenRouter · baai/bge-m3")).toBeInTheDocument()

    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    expect(await screen.findByText(/Model settings changed since you opened this page/i)).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Reload settings" }))
    await waitFor(() => expect(screen.queryByText(/Model settings changed/i)).not.toBeInTheDocument())

    putStatus = 403
    await userEvent.click(screen.getByRole("switch", { name: /Allow private network endpoints/i }))
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    expect(await screen.findByText(/do not have permission/i)).toBeInTheDocument()
  })

  it("keeps Endpoint URL and Dimensions mounted across invalid/valid edits and surfaces post-save refresh failure", async () => {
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
    expect(screen.getByRole("alert")).toHaveTextContent(/64|4096|dimension/i)
    await userEvent.clear(dimsInput)
    await userEvent.type(dimsInput, "1024")
    expect(dimsInput).toHaveValue("1024")
    expect(dimsInput).toHaveFocus()

    await userEvent.click(screen.getByRole("button", { name: /Discard/i }))
    const toggle = screen.getByRole("switch", { name: /Allow private network endpoints/i })
    await userEvent.click(toggle)
    await userEvent.click(screen.getByRole("button", { name: /Save changes/i }))
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "false"))

    await userEvent.click(screen.getByRole("button", { name: /Refresh/i }))
    expect(screen.getByRole("button", { name: /Refreshing/i })).toBeDisabled()
    deferred.resolve?.(err(503, { detail: "unavailable" }))
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not be refreshed/i)
  })
})
