import React from "react"
import type { ReactNode } from "react"
import braveLogo from "@/assets/brave.webp"
import exaLogo from "@/assets/exa.webp"
import firecrawlLogo from "@/assets/firecrawl.webp"
import keenableLogo from "@/assets/keenable.webp"
import parallelLogo from "@/assets/parallel.webp"
import scrapecreatorsLogo from "@/assets/scrapecreators.webp"
import serperLogo from "@/assets/serper.webp"
import tavilyLogo from "@/assets/tavily.webp"
import tinyfishLogo from "@/assets/tinyfish.webp"
import youcomLogo from "@/assets/youcom.webp"
import { cn } from "cn"

const LOGO_MAP: Record<string, string> = {
  brave: braveLogo,
  "brave search": braveLogo,
  exa: exaLogo,
  firecrawl: firecrawlLogo,
  keenable: keenableLogo,
  parallel: parallelLogo,
  scrapecreators: scrapecreatorsLogo,
  "scrape creators": scrapecreatorsLogo,
  serper: serperLogo,
  "serper.dev": serperLogo,
  tavily: tavilyLogo,
  tinyfish: tinyfishLogo,
  you: youcomLogo,
  youcom: youcomLogo,
  "you.com": youcomLogo,
}

export interface ProviderLogoProps {
  providerId?: string
  name?: string
  className?: string
  /**
   * The mark of an identity with no catalog logo. The letter avatar is the
   * default, so a picker can show a generic account icon in its place.
   */
  fallback?: ReactNode
}

export const ProviderLogo: React.FC<ProviderLogoProps> = ({
  providerId,
  name,
  className,
  fallback,
}) => {
  if (!providerId && !name) return null
  const key = (providerId || name || "").toLowerCase().trim()
  const logo = LOGO_MAP[key]

  if (!logo) {
    if (fallback !== undefined) return <>{fallback}</>
    const fallbackLetter = (name || providerId || "?").trim().charAt(0).toUpperCase()
    return (
      <span
        aria-hidden="true"
        data-testid="provider-logo-fallback"
        className={cn(
          "inline-flex size-4 items-center justify-center rounded bg-[var(--elevated)] text-[9px] font-bold text-[var(--muted)] border border-[var(--border-subtle)] shrink-0 select-none",
          className
        )}
      >
        {fallbackLetter}
      </span>
    )
  }

  return (
    <img
      src={logo}
      alt=""
      aria-hidden="true"
      data-testid={`provider-logo-${key}`}
      className={cn("size-4 rounded-sm object-contain shrink-0", className)}
    />
  )
}
