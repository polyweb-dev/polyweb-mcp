import { InlineNotice } from "@/shared/ui/InlineNotice"

/** 1-line inline banner shown when Local deployment is picked while private endpoints are blocked. */
export const PrivateEndpointNotice = () => (
  <InlineNotice>Local and private endpoints are blocked by default. Set <code className="font-mono">POLYWEB_ALLOW_PRIVATE_ENDPOINTS=true</code> on the server to connect locally.</InlineNotice>
)
