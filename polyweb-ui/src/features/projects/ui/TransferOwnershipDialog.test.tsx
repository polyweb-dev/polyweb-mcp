import { afterEach, expect, it, vi } from "vitest"
import { act, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ProjectMember, ProjectPool } from "@/domains/projects"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { TransferOwnershipDialog } from "./TransferOwnershipDialog"

const admins: ProjectMember[] = [
  { project_id: "p1", user_id: "old", email: "old@example.com", status: "active", roles: ["project_admin"], role: "admin", permissions: 33023, provider_owner: true, account_active: true, version: 1 },
  { project_id: "p1", user_id: "new", email: "new@example.com", status: "active", roles: ["project_admin"], role: "admin", permissions: 15, provider_owner: false, account_active: true, version: 1 },
]

function makePool(overrides: Partial<ProjectPool> & { pool_id: string; provider_type: string }): ProjectPool {
  return {
    label: "Pool",
    key_label: "Key",
    owner: { user_id: "old" },
    rate: { limit: 10, window_seconds: 60 },
    budget: null,
    budget_used: 0,
    operations: ["search"],
    ...overrides,
  }
}

afterEach(() => vi.unstubAllGlobals())

it("deduplicates and sorts affected providers, then transfers and closes on success", async () => {
  const stub = installFetchStub((request) => request.method === "GET"
    ? ok([
      makePool({ pool_id: "pool2", label: "Exa pool", provider_type: "exa" }),
      makePool({ pool_id: "pool1", label: "Search pool", provider_type: "brave" }),
      makePool({ pool_id: "pool3", label: "Second Brave pool", provider_type: "brave" }),
    ])
    : ok({ user_id: "new", email: "new@example.com", unassigned_pools: [{ pool_id: "pool1", label: "Search pool" }] }))
  const saved = vi.fn()
  const closed = vi.fn()
  render(<TransferOwnershipDialog projectId="p1" projectName="Project" members={admins} ownerId="old" onClose={closed} onSaved={saved} />)
  expect(await screen.findByText("Brave Search")).toBeInTheDocument()
  expect(screen.getByTestId("provider-logo-brave")).toBeInTheDocument()
  expect(screen.getAllByRole("listitem").map((item) => item.textContent)).toEqual(["Brave Search", "Exa"])
  expect(screen.getByText("These providers stop until new@example.com adds capacity:")).toBeInTheDocument()
  expect(screen.queryByText(/Your pools no longer serve this project/)).not.toBeInTheDocument()
  await userEvent.click(screen.getByRole("button", { name: "Transfer ownership" }))
  await waitFor(() => expect(saved).toHaveBeenCalledOnce())
  expect(closed).toHaveBeenCalledOnce()
  expect(stub.requests[1]?.body).toEqual({ user_id: "new" })
})

it("sorts eligible admins, excludes suspended and non-admin members, and respects initialUserId", async () => {
  const stub = installFetchStub((request) => request.method === "GET"
    ? ok([])
    : ok({ user_id: "zoe", email: "zoe@example.com", unassigned_pools: [] }))
  const members: ProjectMember[] = [
    admins[0]!,
    { ...admins[1]!, user_id: "zoe", email: "zoe@example.com", first_name: "Zoe", last_name: "Zephyr" },
    { ...admins[1]!, user_id: "ada", email: "ada@example.com", first_name: "Ada", last_name: "Lovelace" },
    { ...admins[1]!, user_id: "suspended", email: "suspended@example.com", status: "suspended" },
    { ...admins[1]!, user_id: "dev", email: "dev@example.com", role: "developer", roles: ["project_member"] },
  ]
  const saved = vi.fn()
  render(
    <TransferOwnershipDialog
      projectId="p1"
      projectName="Alpha"
      members={members}
      ownerId="old"
      initialUserId="zoe"
      onClose={vi.fn()}
      onSaved={saved}
    />
  )

  const select = await screen.findByRole("combobox", { name: "New provider owner" })
  expect(select).toHaveTextContent("Zoe Zephyr (zoe@example.com)")
  expect(screen.getByText(/Zoe Zephyr \(zoe@example\.com\) becomes the provider owner of/)).toBeInTheDocument()

  await userEvent.click(select)
  const options = screen.getAllByRole("option").map((option) => option.textContent)
  expect(options).toEqual(["Ada Lovelace (ada@example.com)", "Zoe Zephyr (zoe@example.com)"])

  await userEvent.click(screen.getByRole("option", { name: "Zoe Zephyr (zoe@example.com)" }))
  await userEvent.click(screen.getByRole("button", { name: "Transfer ownership" }))
  await waitFor(() => expect(saved).toHaveBeenCalledOnce())
  expect(stub.requests[1]?.body).toEqual({ user_id: "zoe" })
})

it("defaults to the alphabetically first eligible admin when initialUserId is omitted", async () => {
  installFetchStub(() => ok([]))
  const members: ProjectMember[] = [
    admins[0]!,
    { ...admins[1]!, user_id: "zoe", email: "zoe@example.com", first_name: "Zoe", last_name: "Zephyr" },
    { ...admins[1]!, user_id: "ada", email: "ada@example.com", first_name: "Ada", last_name: "Lovelace" },
  ]
  render(<TransferOwnershipDialog projectId="p1" projectName="Alpha" members={members} ownerId="old" onClose={vi.fn()} onSaved={vi.fn()} />)
  expect(await screen.findByRole("combobox", { name: "New provider owner" })).toHaveTextContent("Ada Lovelace (ada@example.com)")
  await act(async () => {})
})

it("does not offer transfer when no other active admin exists", async () => {
  installFetchStub(() => ok([]))
  render(<TransferOwnershipDialog projectId="p1" projectName="Project" members={[admins[0]!]} ownerId="old" onClose={vi.fn()} onSaved={vi.fn()} />)
  expect(screen.getByText("Make another member a project admin first")).toBeInTheDocument()
  expect(screen.queryByRole("button", { name: "Transfer ownership" })).toBeNull()
  await act(async () => {})
})

it("excludes an inactive account, suspended member, or developer from transfer recipients", async () => {
  installFetchStub(() => ok([]))
  render(
    <TransferOwnershipDialog
      projectId="p1"
      projectName="Project"
      members={[
        admins[0]!,
        { ...admins[1]!, user_id: "inactive-acct", account_active: false },
        { ...admins[1]!, user_id: "suspended-mem", status: "suspended" },
        { ...admins[1]!, user_id: "dev-mem", role: "developer" },
      ]}
      ownerId="old"
      onClose={vi.fn()}
      onSaved={vi.fn()}
    />
  )
  expect(screen.getByText(/make another member a project admin first/i)).toBeInTheDocument()
  expect(screen.queryByRole("button", { name: "Transfer ownership" })).toBeNull()
  await act(async () => {})
})

it("disables transfer when initialUserId does not match any eligible admin", async () => {
  installFetchStub(() => ok([]))
  render(
    <TransferOwnershipDialog
      projectId="p1"
      projectName="Project"
      members={admins}
      ownerId="old"
      initialUserId="missing-user"
      onClose={vi.fn()}
      onSaved={vi.fn()}
    />
  )
  await waitFor(() => {
    expect(screen.getByRole("button", { name: "Transfer ownership" })).toBeDisabled()
  })
})

it("disables transfer when the pool endpoint returns 404", async () => {
  installFetchStub(() => err(404, null))
  render(<TransferOwnershipDialog projectId="p1" projectName="Project" members={admins} ownerId="old" onClose={vi.fn()} onSaved={vi.fn()} />)
  expect(await screen.findByRole("alert")).toHaveTextContent("This action is not available yet")
  expect(screen.getByRole("button", { name: "Transfer ownership" })).toBeDisabled()
})

it("shows a retry message when loading pools fails with a non-404 error", async () => {
  installFetchStub(() => err(500, { detail: "boom" }))
  render(<TransferOwnershipDialog projectId="p1" projectName="Project" members={admins} ownerId="old" onClose={vi.fn()} onSaved={vi.fn()} />)
  expect(await screen.findByRole("alert")).toHaveTextContent("The pools did not load. Try again")
  expect(screen.getByRole("button", { name: "Transfer ownership" })).toBeDisabled()
})

it("aborts the pool request on unmount and reloads when projectId changes", async () => {
  const signals: AbortSignal[] = []
  const stub = installFetchStub((request) => {
    if (request.signal) signals.push(request.signal)
    return ok([])
  })
  const { rerender, unmount } = render(
    <TransferOwnershipDialog projectId="p1" projectName="Project 1" members={admins} ownerId="old" onClose={vi.fn()} onSaved={vi.fn()} />
  )
  await waitFor(() => expect(stub.requests).toHaveLength(1))
  expect(stub.requests[0]?.url).toContain("/projects/p1/pools")

  rerender(
    <TransferOwnershipDialog projectId="p2" projectName="Project 2" members={admins} ownerId="old" onClose={vi.fn()} onSaved={vi.fn()} />
  )
  await waitFor(() => expect(stub.requests).toHaveLength(2))
  expect(stub.requests[1]?.url).toContain("/projects/p2/pools")
  expect(signals[0]?.aborted).toBe(true)

  unmount()
  expect(signals[1]?.aborted).toBe(true)
})

it("shows 404, 409, and generic transfer errors, disables submit while pending, and clears errors on retry", async () => {
  let rejectTransfer: ((reason?: unknown) => void) | undefined
  let resolveTransfer: ((response: Response) => void) | undefined
  let postAttempt = 0
  installFetchStub((request) => {
    if (request.method === "GET") return ok([])
    postAttempt += 1
    if (postAttempt === 1) {
      return new Promise<Response>((resolve, reject) => {
        resolveTransfer = resolve
        rejectTransfer = reject
      })
    }
    if (postAttempt === 2) return err(409, { detail: "conflict" })
    if (postAttempt === 3) return err(400, { detail: "invalid" })
    return ok({ user_id: "new", email: "new@example.com", unassigned_pools: [] })
  })

  const saved = vi.fn()
  const closed = vi.fn()
  render(<TransferOwnershipDialog projectId="p1" projectName="Project" members={admins} ownerId="old" onClose={closed} onSaved={saved} />)

  const submitButton = await screen.findByRole("button", { name: "Transfer ownership" })
  await waitFor(() => expect(submitButton).toBeEnabled())

  // Attempt 1: pending disables button, then 404 shows unavailable message and re-enables button.
  await userEvent.click(submitButton)
  expect(submitButton).toBeDisabled()
  resolveTransfer?.(err(404, null))
  expect(await screen.findByRole("alert")).toHaveTextContent("This action is not available yet")
  expect(submitButton).toBeEnabled()
  expect(saved).not.toHaveBeenCalled()
  expect(closed).not.toHaveBeenCalled()
  void rejectTransfer

  // Attempt 2: 409 conflict message.
  await userEvent.click(submitButton)
  expect(await screen.findByRole("alert")).toHaveTextContent("The provider owner changed. Reload and try again")
  expect(submitButton).toBeEnabled()

  // Attempt 3: non-404/409 fallback message.
  await userEvent.click(submitButton)
  expect(await screen.findByRole("alert")).toHaveTextContent("The new provider owner must be an active project admin")
  expect(submitButton).toBeEnabled()

  // Attempt 4: retry clears previous alert and succeeds.
  await userEvent.click(submitButton)
  await waitFor(() => expect(saved).toHaveBeenCalledOnce())
  expect(closed).toHaveBeenCalledOnce()
  expect(screen.queryByRole("alert")).toBeNull()
})

it("closes without transferring when Cancel is clicked", async () => {
  const stub = installFetchStub(() => ok([]))
  const closed = vi.fn()
  const saved = vi.fn()
  render(<TransferOwnershipDialog projectId="p1" projectName="Project" members={admins} ownerId="old" onClose={closed} onSaved={saved} />)
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }))
  expect(closed).toHaveBeenCalledOnce()
  expect(saved).not.toHaveBeenCalled()
  expect(stub.requests.filter((r) => r.method !== "GET")).toHaveLength(0)
})

it("lists recipients and confirms with the display name and email fallback", async () => {
  installFetchStub(() => ok([]))
  const named = { ...admins[1]!, username: "newbie", first_name: "New", last_name: "Member" }
  render(<TransferOwnershipDialog projectId="p1" projectName="Project" members={[admins[0]!, named]} ownerId="old" onClose={vi.fn()} onSaved={vi.fn()} />)
  expect(await screen.findByRole("combobox", { name: "New provider owner" })).toHaveTextContent(
    "New Member"
  )
  expect(screen.getAllByText("New Member (new@example.com)", { exact: false })).toHaveLength(2)
  expect(screen.getByText(/becomes the provider owner of/)).toBeInTheDocument()
  await act(async () => {})
})
