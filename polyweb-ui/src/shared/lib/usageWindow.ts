/** Time windows that project usage and cache analytics share (`?window=`). */
export const USAGE_WINDOWS = ["24h", "7d", "30d", "90d", "all"] as const
export type UsageWindow = (typeof USAGE_WINDOWS)[number]

export const USAGE_WINDOW_LABELS: Readonly<Record<UsageWindow, string>> = {
  "24h": "24h", "7d": "7d", "30d": "30d", "90d": "90d", all: "All time",
}

/** The window of one query value; an unknown or missing value is the fallback. */
export const parseUsageWindow = (raw: string | null, fallback: UsageWindow = "30d"): UsageWindow =>
  USAGE_WINDOWS.find((window) => window === raw) ?? fallback
