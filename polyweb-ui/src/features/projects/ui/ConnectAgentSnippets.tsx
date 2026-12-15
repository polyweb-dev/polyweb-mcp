import { useState } from "react"
import { Check, Copy } from "lucide-react"
import { useClipboard } from "@/shared/clipboard/useClipboard"
import { Button } from "@/shared/ui/button"
import { PillTabs } from "@/shared/ui/PillTabs"
import { PillTabsList } from "@/shared/ui/PillTabsList"
import { PillTabsPanel } from "@/shared/ui/PillTabsPanel"
import { agentEndpoints, agentSnippets } from "../model/agentSnippets"

/**
 * Tabs with ready-to-paste setup for Claude Code, Cursor, VS Code, Codex and
 * curl. Each tab has one Copy button, so connecting an agent is copy, paste,
 * done. The key is whatever the caller passes: the raw key right after it is
 * issued, or a placeholder later.
 */
export function ConnectAgentSnippets({ apiKey, idPrefix = "connect-agent" }: { apiKey: string; idPrefix?: string }) {
  const snippets = agentSnippets(apiKey, agentEndpoints())
  const { copied, copy, reset } = useClipboard({ resetAfterMs: 2000 })
  // Which snippet the last copy was for, so the feedback never names another tab.
  const [result, setResult] = useState<{ label: string; ok: boolean } | null>(null)
  const switchTab = () => {
    reset()
    setResult(null)
  }
  const copySnippet = async (label: string, code: string) => {
    setResult({ label, ok: await copy(code) })
  }
  // The announcement names the client only, never the snippet (it holds the key).
  const announcement = result === null ? "" : result.ok
    ? (copied ? `Copied the ${result.label} setup` : "")
    : `Copy failed. Select the ${result.label} setup and copy it by hand`
  return (
    <PillTabs
      options={snippets.map(({ id, label }) => ({ value: id, label }))}
      ariaLabel="Agent or tool"
      idPrefix={idPrefix}
      defaultValue={snippets[0]?.id}
      onValueChange={switchTab}
    >
      <PillTabsList />
      {snippets.map((snippet) => (
        <PillTabsPanel key={snippet.id} value={snippet.id} className="pt-3">
          <p className="mb-2 text-[13px] text-[var(--muted)]">{snippet.hint}</p>
          <div className="relative rounded-md border border-[var(--border-subtle)] bg-[var(--raised)]">
            <pre
              aria-label={`${snippet.label} setup`}
              className="max-h-64 overflow-auto p-3 pr-24 font-mono text-[12px] leading-5 break-all whitespace-pre-wrap text-[var(--text)]"
            >
              {snippet.code}
            </pre>
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="absolute top-2 right-2"
              aria-label={`Copy ${snippet.label} setup`}
              onClick={() => void copySnippet(snippet.label, snippet.code)}
            >
              {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
              {copied ? "Copied" : "Copy"}
            </Button>
          </div>
          {result?.ok === false && <p className="mt-2 text-[12px] text-[var(--status-warning)]">{announcement}</p>}
        </PillTabsPanel>
      ))}
      <span role="status" className="sr-only">{announcement}</span>
    </PillTabs>
  )
}
