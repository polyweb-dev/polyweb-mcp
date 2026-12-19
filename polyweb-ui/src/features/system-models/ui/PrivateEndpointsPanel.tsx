import { Switch } from "@/shared/ui/Switch"

/** Installation-wide SSRF policy: whether model endpoints may resolve to localhost or private networks. */
export function PrivateEndpointsPanel({ checked, disabled, onChange }: { checked: boolean; disabled: boolean; onChange: (allow: boolean) => void }) {
  return (
    <section aria-label="Network policy" className="fs-panel p-5">
      <Switch
        id="models-allow-private" checked={checked} disabled={disabled} onChange={onChange} label="Allow private network endpoints"
        description="Lets Local and Self-hosted providers reach localhost and private address ranges. Turn off to block model calls to internal hosts"
      />
    </section>
  )
}
