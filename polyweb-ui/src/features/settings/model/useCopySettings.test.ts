import { afterEach, describe, expect, it, vi } from "vitest"
import { act, renderHook, waitFor } from "@testing-library/react"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import type { RecordedRequest } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID, PROJECT_BETA_ID } from "@/test/accessFixtures"
import { settingsResolutionFixture } from "@/test/settingsFixtures"
import {
  COPY_APPLY_FAILED,
  COPY_CONFLICT,
  COPY_FORBIDDEN,
  COPY_PREVIEW_FAILED,
  copiedNotice,
  useCopySettings,
} from "./useCopySettings"

const TARGET = PROJECT_ALPHA_ID
const SOURCE = PROJECT_BETA_ID
const OTHER_SOURCE = "33333333-3333-4333-8333-333333333333"
const PREVIEW_URL = `/api/v1/projects/${TARGET}/settings/copy/preview`
const APPLY_URL = `/api/v1/projects/${TARGET}/settings/copy`

/**
 * A preview plan. Its revisions differ from the settings reads (7 / 4 / 2) so
 * a test can tell which ones apply echoes. b1 is preselected, b2 is selected
 * but not eligible, b3 is eligible but not preselected.
 */
function planWire(overrides: Record<string, unknown> = {}) {
  return {
    source_project_id: SOURCE,
    target_project_id: TARGET,
    mode: "overrides_only",
    source_revision: 17,
    target_revision: 14,
    system_revision: 12,
    fields: [],
    rejected: [],
    bindings: [
      { binding_id: "b1", route_label: "primary", version: 3, selected: true, eligible: true },
      { binding_id: "b2", route_label: "private", version: 1, selected: true, eligible: false },
      { binding_id: "b3", route_label: "backup", version: 5, selected: false, eligible: true },
    ],
    ...overrides,
  }
}

interface Routes {
  preview?: (req: RecordedRequest) => Response | Promise<Response>
  apply?: (req: RecordedRequest) => Response | Promise<Response>
}

function installCopyStub(routes: Routes = {}) {
  return installFetchStub((req) => {
    if (req.method === "GET" && req.url === `/api/v1/projects/${SOURCE}/settings`) {
      return ok(settingsResolutionFixture({ projectId: SOURCE, projectRevision: 7, systemRevision: 9 }))
    }
    if (req.method === "GET" && req.url === `/api/v1/projects/${TARGET}/settings`) {
      return ok(settingsResolutionFixture({ projectId: TARGET, projectRevision: 4, systemRevision: 2 }))
    }
    if (req.method === "POST" && req.url === PREVIEW_URL) return routes.preview?.(req) ?? ok(planWire())
    if (req.method === "POST" && req.url === APPLY_URL) {
      return (
        routes.apply?.(req) ??
        ok({ ...planWire(), bindings_copied: ["nb1"], target: settingsResolutionFixture({ projectId: TARGET }) })
      )
    }
    return err(404, null)
  })
}

/** A response the test releases by hand, to hold a request in flight. */
function held() {
  let release: (response: Response) => void = () => undefined
  const response = new Promise<Response>((resolve) => {
    release = resolve
  })
  return { response, release }
}

function renderCopy() {
  return renderHook(() => useCopySettings(TARGET))
}

type Copy = ReturnType<typeof renderCopy>["result"]

async function previewFrom(result: Copy, sourceId = SOURCE) {
  act(() => result.current.setSourceId(sourceId))
  await act(() => result.current.runPreview())
}

const bodiesTo = (stub: ReturnType<typeof installCopyStub>, url: string) =>
  stub.requestsTo(url).map((req) => req.body)

afterEach(() => vi.unstubAllGlobals())

describe("copiedNotice", () => {
  it("counts one setting in the singular and others in the plural", () => {
    expect(copiedNotice(1)).toBe("Copied 1 setting.")
    expect(copiedNotice(0)).toBe("Copied 0 settings.")
    expect(copiedNotice(3)).toBe("Copied 3 settings.")
  })
})

describe("useCopySettings preview", () => {
  it("starts empty and previews nothing without a source", async () => {
    const stub = installCopyStub()
    const { result } = renderCopy()
    expect(result.current).toMatchObject({ sourceId: "", mode: "overrides_only", preview: null, pending: false, error: null })
    expect(result.current.choices).toEqual([])
    expect([...result.current.selected]).toEqual([])

    await act(() => result.current.runPreview())
    expect(stub.requests).toHaveLength(0)
    expect(result.current.preview).toBeNull()
  })

  it("reads both revisions, previews with them, and preselects eligible selected bindings", async () => {
    const stub = installCopyStub()
    const { result } = renderCopy()
    await previewFrom(result)

    expect(bodiesTo(stub, PREVIEW_URL)).toEqual([
      {
        source_project_id: SOURCE,
        expected_source_revision: 7,
        expected_target_revision: 4,
        expected_system_revision: 2,
        mode: "overrides_only",
        binding_versions: {},
      },
    ])
    expect(stub.requestsTo(APPLY_URL)).toHaveLength(0)
    expect(result.current.preview?.sourceRevision).toBe(17)
    expect(result.current.choices.map((binding) => binding.bindingId)).toEqual(["b1", "b2", "b3"])
    expect([...result.current.selected]).toEqual(["b1"])
    expect(result.current.pending).toBe(false)
    expect(result.current.error).toBeNull()
  })

  it("is pending while the preview runs", async () => {
    const reply = held()
    installCopyStub({ preview: () => reply.response })
    const { result } = renderCopy()
    act(() => result.current.setSourceId(SOURCE))
    let running: Promise<void> = Promise.resolve()
    act(() => {
      running = result.current.runPreview()
    })
    expect(result.current.pending).toBe(true)

    reply.release(ok(planWire()))
    await act(() => running)
    expect(result.current.pending).toBe(false)
  })

  it("sends the selected choices' versions on the next preview and keeps the preview on a toggle", async () => {
    const stub = installCopyStub()
    const { result } = renderCopy()
    await previewFrom(result)
    const shown = result.current.preview

    act(() => result.current.toggleBinding("b3", true))
    act(() => result.current.toggleBinding("b1", false))
    expect([...result.current.selected]).toEqual(["b3"])
    expect(result.current.preview).toBe(shown)

    await act(() => result.current.runPreview())
    expect(stub.requestsTo(PREVIEW_URL)[1]?.body).toEqual(expect.objectContaining({ binding_versions: { b3: 5 } }))
  })

  it.each([
    ["source", (copy: Copy) => copy.current.setSourceId(OTHER_SOURCE)],
    ["mode", (copy: Copy) => copy.current.setMode("effective_snapshot")],
  ])("clears the preview, choices and error on a %s change", async (_, change) => {
    installCopyStub({ apply: () => err(500, { detail: "boom" }) })
    const { result } = renderCopy()
    await previewFrom(result)
    await act(() => result.current.apply())
    expect(result.current.error).toBe(COPY_APPLY_FAILED)

    act(() => change(result))
    expect(result.current.preview).toBeNull()
    expect(result.current.choices).toEqual([])
    expect([...result.current.selected]).toEqual([])
    expect(result.current.error).toBeNull()
  })

  it("keeps the new source and mode", () => {
    installCopyStub()
    const { result } = renderCopy()
    act(() => result.current.setSourceId(SOURCE))
    act(() => result.current.setMode("effective_snapshot"))
    expect(result.current.sourceId).toBe(SOURCE)
    expect(result.current.mode).toBe("effective_snapshot")
  })

  it("aborts a running preview on a source change and ignores its late answer", async () => {
    const reply = held()
    const stub = installCopyStub({ preview: () => reply.response })
    const { result } = renderCopy()
    act(() => result.current.setSourceId(SOURCE))
    let running: Promise<void> = Promise.resolve()
    act(() => {
      running = result.current.runPreview()
    })
    await waitFor(() => expect(stub.requestsTo(PREVIEW_URL)).toHaveLength(1))

    act(() => result.current.setSourceId(OTHER_SOURCE))
    expect(stub.requestsTo(PREVIEW_URL)[0]?.signal?.aborted).toBe(true)
    expect(result.current.pending).toBe(false)

    reply.release(ok(planWire()))
    await act(() => running)
    expect(result.current.preview).toBeNull()
    expect(result.current.choices).toEqual([])
    expect(result.current.pending).toBe(false)
  })

  it("lets only the latest of two previews land", async () => {
    const first = held()
    const second = held()
    const replies = [first, second]
    const stub = installCopyStub({ preview: () => replies.shift()?.response ?? err(500, null) })
    const { result } = renderCopy()
    act(() => result.current.setSourceId(SOURCE))
    let older: Promise<void> = Promise.resolve()
    act(() => {
      older = result.current.runPreview()
    })
    await waitFor(() => expect(stub.requestsTo(PREVIEW_URL)).toHaveLength(1))
    let newer: Promise<void> = Promise.resolve()
    act(() => {
      newer = result.current.runPreview()
    })
    await waitFor(() => expect(stub.requestsTo(PREVIEW_URL)).toHaveLength(2))
    expect(stub.requestsTo(PREVIEW_URL)[0]?.signal?.aborted).toBe(true)

    first.release(err(500, { detail: "late" }))
    await act(() => older)
    expect(result.current.error).toBeNull()
    expect(result.current.pending).toBe(true)

    second.release(ok(planWire({ source_revision: 21 })))
    await act(() => newer)
    expect(result.current.preview?.sourceRevision).toBe(21)
    expect(result.current.pending).toBe(false)
  })

  it.each([
    [409, COPY_CONFLICT],
    [403, COPY_FORBIDDEN],
    [500, COPY_PREVIEW_FAILED],
  ])("reports a %i preview failure", async (status, message) => {
    installCopyStub({ preview: () => err(status, { detail: "nope" }) })
    const { result } = renderCopy()
    await previewFrom(result)
    expect(result.current.error).toBe(message)
    expect(result.current.preview).toBeNull()
    expect(result.current.pending).toBe(false)
  })

  it("aborts a running preview on unmount", async () => {
    const reply = held()
    const stub = installCopyStub({ preview: () => reply.response })
    const { result, unmount } = renderCopy()
    act(() => result.current.setSourceId(SOURCE))
    let running: Promise<void> = Promise.resolve()
    act(() => {
      running = result.current.runPreview()
    })
    await waitFor(() => expect(stub.requestsTo(PREVIEW_URL)).toHaveLength(1))

    unmount()
    expect(stub.requestsTo(PREVIEW_URL)[0]?.signal?.aborted).toBe(true)

    reply.release(ok(planWire()))
    await expect(running).resolves.toBeUndefined()
  })
})

describe("useCopySettings apply", () => {
  it("does nothing before a preview", async () => {
    const stub = installCopyStub()
    const { result } = renderCopy()
    let applied: unknown
    await act(async () => {
      applied = await result.current.apply()
    })
    expect(applied).toBeNull()
    expect(stub.requests).toHaveLength(0)
    expect(result.current.error).toBeNull()
  })

  it("echoes the preview's revisions and mode with only the selected eligible binding versions", async () => {
    const stub = installCopyStub({ preview: () => ok(planWire({ mode: "effective_snapshot" })) })
    const { result } = renderCopy()
    await previewFrom(result)
    act(() => result.current.toggleBinding("b2", true))

    let applied: Awaited<ReturnType<typeof result.current.apply>> = null
    await act(async () => {
      applied = await result.current.apply()
    })
    expect(bodiesTo(stub, APPLY_URL)).toEqual([
      {
        source_project_id: SOURCE,
        expected_source_revision: 17,
        expected_target_revision: 14,
        expected_system_revision: 12,
        mode: "effective_snapshot",
        binding_versions: { b1: 3 },
      },
    ])
    expect(applied).toMatchObject({ bindingsCopied: ["nb1"], plan: { sourceRevision: 17 } })
    expect(result.current.pending).toBe(false)
    expect(result.current.error).toBeNull()
  })

  it("falls back to the chosen source when the preview names none", async () => {
    const stub = installCopyStub({ preview: () => ok(planWire({ source_project_id: "" })) })
    const { result } = renderCopy()
    await previewFrom(result)
    await act(() => result.current.apply())
    expect(stub.requestsTo(APPLY_URL)[0]?.body).toMatchObject({ source_project_id: SOURCE })
  })

  it("is pending and clears the last error while the copy is applied", async () => {
    const reply = held()
    const replies = [Promise.resolve(err(500, null)), reply.response]
    installCopyStub({ apply: () => replies.shift() ?? err(500, null) })
    const { result } = renderCopy()
    await previewFrom(result)
    await act(() => result.current.apply())
    expect(result.current.error).toBe(COPY_APPLY_FAILED)

    let applying: Promise<unknown> = Promise.resolve()
    act(() => {
      applying = result.current.apply()
    })
    expect(result.current.pending).toBe(true)
    expect(result.current.error).toBeNull()

    reply.release(ok({ ...planWire(), target: settingsResolutionFixture({ projectId: TARGET }) }))
    await act(() => applying)
    expect(result.current.pending).toBe(false)
  })

  it("drops the preview and asks for a new one on a 409", async () => {
    installCopyStub({ apply: () => err(409, { detail: { code: "SETTINGS_REVISION_CONFLICT", message: "stale" } }) })
    const { result } = renderCopy()
    await previewFrom(result)
    let applied: unknown = "unset"
    await act(async () => {
      applied = await result.current.apply()
    })
    expect(applied).toBeNull()
    expect(result.current.error).toBe(COPY_CONFLICT)
    expect(result.current.preview).toBeNull()
  })

  it.each([
    [403, COPY_FORBIDDEN],
    [500, COPY_APPLY_FAILED],
  ])("keeps the preview and reports a %i apply failure", async (status, message) => {
    installCopyStub({ apply: () => err(status, { detail: "nope" }) })
    const { result } = renderCopy()
    await previewFrom(result)
    const shown = result.current.preview
    let applied: unknown = "unset"
    await act(async () => {
      applied = await result.current.apply()
    })
    expect(applied).toBeNull()
    expect(result.current.error).toBe(message)
    expect(result.current.preview).toBe(shown)
    expect(result.current.pending).toBe(false)
  })

  it("clears an earlier error when a new preview succeeds", async () => {
    let previewStatus = 500
    installCopyStub({ preview: () => (previewStatus === 200 ? ok(planWire()) : err(previewStatus, null)) })
    const { result } = renderCopy()
    await previewFrom(result)
    expect(result.current.error).toBe(COPY_PREVIEW_FAILED)

    previewStatus = 200
    await act(() => result.current.runPreview())
    expect(result.current.error).toBeNull()
    expect(result.current.preview).not.toBeNull()
  })
})
