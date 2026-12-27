"""Canonical provider identifiers.

Pure data: configuration, adapters, services, and transports share this enum.
``polyweb.infrastructure.secrets`` re-exports it for existing callers.
"""

from enum import StrEnum


class ProviderName(StrEnum):
    """The provider identifiers supported by the planned provider worktrees."""

    EXA = "exa"
    FIRECRAWL = "firecrawl"
    TAVILY = "tavily"
    PARALLEL = "parallel"
    YOU = "you"
    BRAVE = "brave"
    KEENABLE = "keenable"
    TINYFISH = "tinyfish"
    SERPER = "serper"
    SCRAPECREATORS = "scrapecreators"


PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    ProviderName.BRAVE.value: "Brave Search",
    ProviderName.EXA.value: "Exa",
    ProviderName.FIRECRAWL.value: "Firecrawl",
    ProviderName.KEENABLE.value: "Keenable",
    ProviderName.PARALLEL.value: "Parallel",
    ProviderName.SCRAPECREATORS.value: "ScrapeCreators",
    ProviderName.SERPER.value: "Serper",
    ProviderName.TAVILY.value: "Tavily",
    ProviderName.TINYFISH.value: "Tinyfish",
    ProviderName.YOU.value: "You.com",
}


def provider_display_name(provider: str) -> str:
    """Return the canonical human display name for a provider identifier."""

    return PROVIDER_DISPLAY_NAMES.get(provider, provider.capitalize())
