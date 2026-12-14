/** What a provider card hands the OAuth connect slot the shell renders. */
export interface OAuthSlotArgs {
  providerId: string
  providerName: string
  hasUsableEstimate: boolean
  pairedSnapshot: boolean
  onPairedChange?: (paired: boolean) => void
}

/** What a provider row or card hands the Tavily rate-tier slot. */
export interface RateTierSlotArgs {
  providerId: string
  /** The active rail uses a key, so the tier control applies. */
  keyed: boolean
  onConfirmed: (environment: "dev" | "prod") => void
}
