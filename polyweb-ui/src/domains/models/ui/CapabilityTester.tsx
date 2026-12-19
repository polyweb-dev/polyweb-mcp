import { useEffect, useRef, useState, type FormEvent } from "react"
import { errorMessage } from "@/shared/api/http"
import { redactSecrets } from "@/shared/lib/redactSecrets"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { TextField } from "@/shared/ui/TextField"
import { testModelConnection } from "../api/modelsApi"
import { toProbeRequest, type BindingDraft } from "../model/bindingDraft"
import { CAPABILITY_COPY } from "../model/modelFormat"
import type { ActiveCapability, ModelConnectionTestRequest, ModelConnectionTestResponse } from "../model/modelsTypes"
import { sampleLines, scrubTestResult } from "../model/testerFormat"
import { CapabilityTestResult } from "./CapabilityTestResult"

type TestState =
  | { kind: "idle"; sig: string }
  | { kind: "running"; sig: string }
  | { kind: "done"; sig: string; result: ModelConnectionTestResponse }
  | { kind: "error"; sig: string; message: string }

interface SampleCopy { query: string; placeholder: string; lines: string | null; linesPlaceholder: string; run: string }
const COPY: Record<ActiveCapability, SampleCopy> = {
  embedding: { query: "Sample text", placeholder: "python asyncio documentation", lines: null, linesPlaceholder: "", run: "Embed sample" },
  rerank: { query: "Query", placeholder: "how do I cancel an asyncio task", lines: "Documents, one per line", linesPlaceholder: "asyncio.Task.cancel() requests cancellation\nThe weather in Paris is mild", run: "Rerank documents" },
  decisions: { query: "Query", placeholder: "bitcoin price right now", lines: "Choices, one per line (optional)", linesPlaceholder: "cacheable\nrealtime", run: "Run decision" },
}

export interface CapabilityTesterProps {
  idPrefix: string
  capability: ActiveCapability
  draft: BindingDraft
  projectId?: string | null
  disabled?: boolean
}

function buildSample(capability: ActiveCapability, query: string, lines: string): Partial<ModelConnectionTestRequest> {
  const sample: Partial<ModelConnectionTestRequest> = query.trim() ? { query: query.trim() } : {}
  const items = sampleLines(lines)
  if (items.length === 0) return sample
  return capability === "rerank" ? { ...sample, documents: items } : { ...sample, choices: items }
}

function draftSignature(capability: ActiveCapability, draft: BindingDraft, projectId: string | null): string {
  return JSON.stringify([
    capability, draft.provider_preset, draft.deployment_mode, draft.backend,
    draft.base_url.trim(), draft.model.trim(), draft.dimensions.trim(), draft.timeout_ms,
    draft.api_key, draft.clear_api_key, projectId,
  ])
}

/** Interactive studio for one capability: run the draft binding against sample input and read the result. */
export function CapabilityTester({ idPrefix, capability, draft, projectId = null, disabled = false }: CapabilityTesterProps) {
  const sig = draftSignature(capability, draft, projectId)
  const [prevSig, setPrevSig] = useState(sig)
  const [query, setQuery] = useState(""), [lines, setLines] = useState("")
  const [state, setState] = useState<TestState>({ kind: "idle", sig })
  if (prevSig !== sig) {
    setPrevSig(sig)
    setState({ kind: "idle", sig })
  }
  const seqRef = useRef(0), abortRef = useRef<AbortController | null>(null)
  const active = state.sig === sig ? state : { kind: "idle" as const, sig }
  const copy = COPY[capability], running = active.kind === "running", locked = disabled || running

  useEffect(() => () => {
    seqRef.current += 1
    abortRef.current?.abort()
    abortRef.current = null
  }, [sig])

  const onSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (locked) return
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    const seq = ++seqRef.current
    setState({ kind: "running", sig })
    const extra = { ...buildSample(capability, query, lines), ...(projectId ? { project_id: projectId } : {}) }
    const keys = [draft.api_key]
    void testModelConnection(toProbeRequest(draft, capability, extra), controller.signal).then(
      (result) => { if (seqRef.current === seq) setState({ kind: "done", sig, result: scrubTestResult(result, keys) }) },
      (err: unknown) => {
        if (seqRef.current === seq && !controller.signal.aborted) {
          setState({ kind: "error", sig, message: redactSecrets(errorMessage(err, "Connection test failed"), keys) })
        }
      },
    )
  }

  return (
    <form aria-label={`Test ${CAPABILITY_COPY[capability].label.toLowerCase()}`} onSubmit={onSubmit} className="space-y-3">
      <TextField id={`${idPrefix}-test-query`} label={copy.query} type="text" placeholder={copy.placeholder} value={query} disabled={locked} onChange={setQuery} />
      {copy.lines !== null && (
        <Field id={`${idPrefix}-test-lines`} label={copy.lines}>
          <textarea id={`${idPrefix}-test-lines`} rows={3} placeholder={copy.linesPlaceholder} value={lines} disabled={locked} onChange={(event) => setLines(event.target.value)} className="fs-input min-h-[72px] py-2 text-[13px]" />
        </Field>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <Button type="submit" size="form" variant="outline" pending={running} pendingLabel="Testing…" disabled={disabled}>{copy.run}</Button>
        {active.kind === "done" && <CapabilityTestResult result={active.result} />}
        {active.kind === "error" && <p role="alert" className="text-[12px] text-[var(--status-danger)]">{active.message}</p>}
      </div>
    </form>
  )
}
