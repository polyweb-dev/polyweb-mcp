"""Deterministic PII/secret scrubber and low-quality response gate for caching.

Runs in sub-millisecond pure Python before any cache read or write so sensitive
queries, private RFC1918/`.internal` hosts, leaked credentials, or soft-blocked
CAPTCHA/challenge pages can never enter the cache.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from typing import Final
from urllib.parse import unquote_plus, urlsplit

# High-confidence secret / credential patterns.
_SECRET_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("bearer_token", re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{16,}\b", re.IGNORECASE)),
    ("openai_key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b")),
    ("polyweb_api_key", re.compile(r"\bfs_live_[A-Za-z0-9_-]{12,}\b")),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "generic_api_key",
        re.compile(
            r"\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|password)\s*[:=]\s*['\"]?[A-Za-z0-9._~+/=-]{12,}",
            re.IGNORECASE,
        ),
    ),
)

# High-confidence PII patterns.
_PII_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("credit_card", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
)

# Private / internal domain suffixes that should never be cached.
_INTERNAL_HOST_SUFFIXES: Final[tuple[str, ...]] = (
    ".internal",
    ".local",
    ".localhost",
    ".corp",
    ".lan",
    ".home.arpa",
    ".intranet",
)

_URL_RE: Final[re.Pattern[str]] = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_INLINE_INTERNAL_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]+)*\.(?:internal|local|corp|lan|intranet)\b",
    re.IGNORECASE,
)

# Soft-block / CAPTCHA / anti-bot HTML markers.
_SOFT_BLOCK_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bjust a moment\b.*\bcloudflare\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"\bverify you are human\b", re.IGNORECASE),
    re.compile(r"\bplease enable javascript and cookies\b", re.IGNORECASE),
    re.compile(r"\battention required!\s*\|\s*cloudflare\b", re.IGNORECASE),
    re.compile(r"\bg-recaptcha\b|\bh-captcha\b|\bcf-turnstile\b", re.IGNORECASE),
    re.compile(r"\baccess denied\b.*\berror\s*(?:1020|1015|403)\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"\bautomated requests?\b.*\bcaptcha\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"\bperimeterx\b|\bdatadome\b.*\bcaptcha\b", re.IGNORECASE | re.DOTALL),
)


def _passes_luhn(digits: str) -> bool:
    """Return whether ``digits`` passes the Luhn checksum (avoids false positives on IDs)."""

    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        val = int(ch)
        if idx % 2 == parity:
            val *= 2
            if val > 9:
                val -= 9
        total += val
    return total % 10 == 0


def is_private_or_internal_host(host: str | None) -> bool:
    """Return whether ``host`` is loopback, RFC1918, link-local, or an internal suffix."""

    if not host:
        return False
    cleaned = host.strip().strip("[]").rstrip(".").lower()
    if not cleaned:
        return False
    if cleaned == "localhost" or any(cleaned.endswith(sfx) for sfx in _INTERNAL_HOST_SUFFIXES):
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    )


def _match_pii(text: str) -> str | None:
    for reason, pattern in _PII_PATTERNS:
        for match in pattern.finditer(text):
            if reason == "credit_card" and not _passes_luhn(re.sub(r"\D", "", match.group(0))):
                continue
            return f"pii:{reason}"
    return None


def _clean_matched_url(raw: str) -> str:
    cleaned = raw.rstrip(".,;:!?)")
    while cleaned.endswith("]") and cleaned.count("]") > cleaned.count("["):
        cleaned = cleaned[:-1].rstrip(".,;:!?)")
    return cleaned


def _safe_url_hostname(url: str) -> str | None:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _match_private_url(text: str) -> str | None:
    if _INLINE_INTERNAL_HOST_RE.search(text):
        return "sensitive:internal_host"
    for url_match in _URL_RE.finditer(text):
        cleaned = _clean_matched_url(url_match.group(0))
        if is_private_or_internal_host(_safe_url_hostname(cleaned)):
            return "sensitive:private_host"
    return None


def detect_sensitive_text(text: str) -> str | None:
    """Return a reason code if ``text`` contains secrets, PII, or private hosts."""

    if not text:
        return None
    for reason, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return f"sensitive:{reason}"
    return _match_pii(text) or _match_private_url(text)


def detect_sensitive_url(url: str) -> str | None:
    """Return a reason code if ``url`` targets a private/internal host or embeds credentials."""

    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        username = parsed.username
        password = parsed.password
    except ValueError:
        return None
    if username is not None or password is not None:
        return "sensitive:url_userinfo"
    if is_private_or_internal_host(hostname):
        return "sensitive:private_host"
    for part in (parsed.path, parsed.query, parsed.fragment):
        if not part:
            continue
        reason = detect_sensitive_text(part) or detect_sensitive_text(unquote_plus(part))
        if reason is not None:
            return reason
    return None


def detect_soft_block_content(content: str, *, title: str | None = None) -> str | None:
    """Return a reason code if fetched/extracted text looks like a CAPTCHA or bot block."""

    combined = f"{title or ''}\n{content[:4000]}"
    if not content.strip():
        return "quality:empty_content"
    for pattern in _SOFT_BLOCK_PATTERNS:
        if pattern.search(combined):
            return "quality:soft_block"
    return None


def detect_sensitive_items(texts: Sequence[str]) -> str | None:
    """Scan a sequence of response snippets/URLs for secrets or private hosts before caching."""

    for text in texts:
        # Only inspect credentials/private hosts in response snippets; public web
        # pages often legitimately contain public contact emails.
        for reason, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                return f"sensitive:{reason}"
        private_reason = _match_private_url(text)
        if private_reason is not None:
            return private_reason
    return None


__all__ = [
    "detect_sensitive_items",
    "detect_sensitive_text",
    "detect_sensitive_url",
    "detect_soft_block_content",
    "is_private_or_internal_host",
]
