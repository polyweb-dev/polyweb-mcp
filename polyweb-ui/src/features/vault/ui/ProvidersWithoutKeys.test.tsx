import { render, screen } from "@testing-library/react"
import { describe, expect, it, vi } from "vitest"
import { ProvidersWithoutKeys } from "./ProvidersWithoutKeys"

describe("ProvidersWithoutKeys", () => {
  it("keeps Parallel in Add a provider key when the user only owns an unpaired balance-only OAuth key", () => {
    render(
      <ProvidersWithoutKeys
        rows={[
          {
            key: {
              id: "par-oauth-only",
              provider_type: "parallel",
              label: "Parallel balance",
              auth_mode: "oauth",
              status: "active",
              generation: 1,
              created_at: "2026-01-01T00:00:00Z",
              capacity: null,
              overcommit: true,
              contention_mode: "equal",
              pool_count: 0,
            },
            pools: [],
            oauth: "connected",
          },
        ]}
        onAdd={vi.fn()}
      />
    )
    // A Parallel OAuth key only tracks balance (!keyServesCalls); Parallel still needs an API key to serve calls.
    expect(screen.getByRole("button", { name: "Add Parallel key" })).toBeInTheDocument()
  })
})
