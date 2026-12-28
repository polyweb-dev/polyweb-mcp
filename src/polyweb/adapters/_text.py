"""Plain-text helpers shared by adapters that normalize provider snippets."""

import html
import re
from collections.abc import Iterable

__all__ = ["join_unique_text", "strip_markup"]

# Only tag-shaped runs count as markup, so prose such as "a < b" survives.
_TAG = re.compile(r"</?[A-Za-z][^<>]*>")


def _strip_comments(value: str) -> str:
    if "<!--" not in value or "-->" not in value:
        return value
    parts: list[str] = []
    pos = 0
    while (start := value.find("<!--", pos)) != -1 and (end := value.find("-->", start + 4)) != -1:
        parts.append(value[pos:start])
        pos = end + 3
    return "".join((*parts, value[pos:])) if parts else value


def strip_markup(value: str) -> str:
    """Drop HTML tags without inserting spaces, then decode HTML entities.

    Tags are removed before entities are decoded, so an escaped ``&lt;b&gt;``
    stays visible as literal ``<b>`` text instead of being stripped.
    """
    return html.unescape(_TAG.sub("", _strip_comments(value)))


def join_unique_text(values: Iterable[object], separator: str = "\n\n") -> str:
    """Join non-blank strings in order, dropping exact (stripped) duplicates."""
    seen: set[str] = set()
    parts: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        parts.append(text)
    return separator.join(parts)
