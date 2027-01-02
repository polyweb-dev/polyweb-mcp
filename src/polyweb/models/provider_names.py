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
