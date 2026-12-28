"""Deterministic PII/secret scrubber and low-quality response gate for caching.

Runs in sub-millisecond pure Python before any cache read or write so sensitive
queries, private RFC1918/`.internal` hosts, leaked credentials, or soft-blocked
CAPTCHA/challenge pages can never enter the cache.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from ipaddress import IPv4Address, IPv6Address
from typing import Final
from urllib.parse import SplitResult, unquote_plus, urlsplit

import idna

from polyweb.models.cache import _BLOCKED_NETS, _extract_endpoint_ips

# High-confidence secret / credential patterns.
_SECRET_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "bearer_token",
        re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{16,}(?![A-Za-z0-9._~+/=-])", re.IGNORECASE),
    ),
    ("openai_key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b")),
    ("polyweb_api_key", re.compile(r"\bfs_live_[A-Za-z0-9_-]{12,}\b")),
    ("scrapecreators_key", re.compile(r"\bsc_(?:live_|mock|test_)?[A-Za-z0-9_-]{12,}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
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
    (
        "email",
        re.compile(
            r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,16}[A-Za-z]{2,63}\b"
        ),
    ),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("credit_card", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
)


_ENTITY_HOSTS, _ENTITY_PARAMS, _CARD_SEGS, _CARD_TOKENS = (
    frozenset(s.split())
    for s in (
        "bsky.app fb.com facebook.com instagram.com linkedin.com pin.it pinterest.com reddit.com "
        "threads.com threads.net tiktok.com truthsocial.com twitter.com x.com youtu.be youtube.com",
        "ad_id channel_id comment_id fbid group_id id item_id list page_id pfbid post_id "
        "product_id story_fbid user_id v video_id view_all_page_id",
        "bank billing buy card cards cart cc checkout credit creditcard donate invoice order "
        "orders pan pay payment payments purchase subscribe wallet",
        "billing card cards cc checkout creditcard invoice pan payment payments wallet",
    )
)
_FB_HOSTS: Final = frozenset({"fb.com", "facebook.com"})
_DEFAULT_PORTS: Final[dict[str, int]] = {"http": 80, "https": 443}
_DNS_LABEL_RE: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.A)
_NON_ALNUM_RE: Final = re.compile(r"[^a-z0-9]+", re.A)
_LONG_DIGITS_RE: Final = re.compile(r"\d{13,}", re.A)
_ENTITY_SEG_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^(?P<id>\d{13,19})$", re.A),
    re.compile(r"^urn:li:(?:activity|share|ugcPost):(?P<id>\d{13,19})$", re.A),
    re.compile(
        r"^(?:[A-Za-z0-9._-]+-)?(?:activity|share|ugcPost)-(?P<id>\d{13,19})(?:-[A-Za-z0-9_]{1,8})?$",
        re.A,
    ),
    re.compile(r"^[A-Za-z][A-Za-z0-9._-]*-(?P<id>\d{13,19})$", re.A),
)
_FB_SET_RE: Final = re.compile(r"(?:a|g|gm|oa|p|pb|pcb|t|vb)\.\d{13,19}", re.A)
_CARD_RE: Final = _PII_PATTERNS[2][1]

# Private / internal / metadata hosts that should never be cached.
_INTERNAL_EXACT_HOSTS: Final = frozenset({"localhost", "metadata.goog", "instance-data"})
_INTERNAL_HOST_SUFFIXES: Final = (
    ".internal",
    ".local",
    ".localhost",
    ".corp",
    ".lan",
    ".home.arpa",
    ".intranet",
)

# Stop before Markdown link/reference/table boundaries (`](`, `][`, `)(`, `|`),
# backticks, and nested `http(s)://` URLs so bare-origin autolinks like
# `[http://10.0.0.1](http://10.0.0.1)` never corrupt host/userinfo parsing.
_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"https?://(?:(?!https?://|\]\(|\]\[|\)\()[^\s'\"<>`|])+",
    re.IGNORECASE,
)
_INTERNAL_SUFFIX_RE_PART: Final[str] = "|".join(
    re.escape(suffix.lstrip(".")) for suffix in _INTERNAL_HOST_SUFFIXES
)
_INLINE_INTERNAL_HOST_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<![a-z0-9.-])[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?(?:\.[a-z0-9-]+)*"
    rf"\.(?:{_INTERNAL_SUFFIX_RE_PART})(?![a-z0-9-]|\.[a-z0-9])",
    re.IGNORECASE,
)
_TRAILING_PUNCT: Final[frozenset[str]] = frozenset(".,;:!?*_~")
_CLOSER_TO_OPENER: Final[dict[str, str]] = {")": "(", "]": "[", "}": "{"}

# Soft-block / CAPTCHA / anti-bot HTML markers (linear single-pass patterns and
# ordered two-term pairs without backtracking `.*` quantifiers).
_SOFT_BLOCK_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bverify you are human\b", re.IGNORECASE),
    re.compile(r"\bplease enable javascript and cookies\b", re.IGNORECASE),
    re.compile(r"\battention required!\s*\|\s*cloudflare\b", re.IGNORECASE),
    re.compile(r"\bg-recaptcha\b|\bh-captcha\b|\bcf-turnstile\b|\bperimeterx\b", re.IGNORECASE),
)
_SOFT_BLOCK_PAIRS: Final[tuple[tuple[re.Pattern[str], re.Pattern[str]], ...]] = tuple(
    (re.compile(first, re.IGNORECASE), re.compile(second, re.IGNORECASE))
    for first, second in (
        (r"\bjust a moment\b", r"\bcloudflare\b"),
        (r"\baccess denied\b", r"\berror\s*(?:1020|1015|403)\b"),
        (r"\bautomated requests?\b", r"\bcaptcha\b"),
        (r"\bdatadome\b", r"\bcaptcha\b"),
    )
)


def _passes_luhn(digits: str) -> bool:
    """Return whether a 13-19 digit string passes the Luhn checksum."""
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


def _normalize_host(host: str) -> str | None:
    cleaned = host.strip().strip("[]").split("%", 1)[0]
    if not cleaned:
        return None
    if not cleaned.isascii():
        cleaned = idna.encode(cleaned.lower()).decode("ascii")
    return cleaned.rstrip(".").lower() or None


def _is_blocked_ip(addr: IPv4Address | IPv6Address) -> bool:
    return not addr.is_global or addr.is_multicast or any(addr in net for net in _BLOCKED_NETS)


def is_private_or_internal_host(host: str | None) -> bool:
    """Return whether ``host`` is loopback, RFC1918, link-local, IMDS, or an internal suffix."""
    if not host:
        return False
    try:
        cleaned = _normalize_host(host)
    except UnicodeError:
        return True
    if cleaned is None:
        return False
    if cleaned in _INTERNAL_EXACT_HOSTS or cleaned.endswith(_INTERNAL_HOST_SUFFIXES):
        return True
    return any(_is_blocked_ip(addr) for addr in _extract_endpoint_ips(cleaned))


def _match_secret(text: str) -> str | None:
    for reason, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return f"sensitive:{reason}"
    return None


def _has_luhn(s: str) -> bool:
    return any(_passes_luhn(re.sub(r"\D", "", m.group(0))) for m in _CARD_RE.finditer(s))


def _match_pii(text: str, *, check_card: bool = True) -> str | None:
    for reason, pattern in _PII_PATTERNS:
        if reason == "credit_card" and not check_card:
            continue
        for match in pattern.finditer(text):
            if reason == "credit_card" and not _passes_luhn(re.sub(r"\D", "", match.group(0))):
                continue
            return f"pii:{reason}"
    return None


def _clean_matched_url(raw: str) -> str:
    excess = {
        closer: raw.count(closer) - raw.count(opener)
        for closer, opener in _CLOSER_TO_OPENER.items()
    }
    end = len(raw)
    while end and ((ch := raw[end - 1]) in _TRAILING_PUNCT or excess.get(ch, 0) > 0):
        if ch in excess:
            excess[ch] -= 1
        end -= 1
    return raw[:end]


def _extract_malformed_host(authority: str) -> str:
    if authority.startswith("[") and "]" in authority:
        return authority[1 : authority.index("]")]
    return authority.rsplit(":", 1)[0]


def _malformed_url_authority(url: str) -> str | None:
    authority = re.split(r"[/?#]", url.split("//", 1)[-1], maxsplit=1)[0]
    if "@" in authority:
        return "sensitive:url_userinfo"
    return (
        "sensitive:private_host"
        if is_private_or_internal_host(_extract_malformed_host(authority))
        else None
    )


def _check_parsed_authority(parsed: SplitResult) -> str | None:
    if parsed.username is not None:
        return "sensitive:url_userinfo"
    if is_private_or_internal_host(parsed.hostname):
        return "sensitive:private_host"
    return None


def _inspect_url_authority(url: str) -> str | None:
    try:
        return _check_parsed_authority(urlsplit(url))
    except ValueError:
        return _malformed_url_authority(url)


def _match_embedded_url(text: str) -> str | None:
    for url_match in _URL_RE.finditer(text):
        cleaned = _clean_matched_url(url_match.group(0))
        if reason := _inspect_url_authority(cleaned):
            return reason
    if _INLINE_INTERNAL_HOST_RE.search(text):
        return "sensitive:internal_host"
    return None


def _detect_text_or_unquoted(text: str, *, check_card: bool = True) -> str | None:
    for c in (text, unquote_plus(text)) if text else ():
        if r := _match_secret(c) or _match_embedded_url(c) or _match_pii(c, check_card=check_card):
            return r
    return None


def _matches_host(host: str, domains: frozenset[str]) -> bool:
    return host in domains or any(host.endswith(f".{d}") for d in domains)


def _entity_host(parsed: SplitResult) -> str | None:
    try:
        port = parsed.port
    except ValueError:
        return None
    default_port = _DEFAULT_PORTS.get(parsed.scheme.lower())
    host = (parsed.hostname or "").lower().removesuffix(".")
    if default_port is None or port not in (None, default_port):
        return None
    if not all(_DNS_LABEL_RE.fullmatch(lbl) for lbl in host.split(".")):
        return None
    if not _matches_host(host, _ENTITY_HOSTS) or _CARD_SEGS.intersection(_NON_ALNUM_RE.split(host)):
        return None
    return host


def _is_card_seg(seg: str) -> bool:
    normalized = unicodedata.normalize("NFKC", unquote_plus(seg))
    for part in re.split(r"[/\\]", normalized):
        toks = [tok for tok in _NON_ALNUM_RE.split(part.lower()) if tok]
        if part.split(";", 1)[0] == ".." or (
            toks and (toks[0] in _CARD_SEGS or _CARD_TOKENS.intersection(toks))
        ):
            return True
    return False


def _is_entity_seg(seg: str) -> bool:
    if not (match := next((m for pat in _ENTITY_SEG_PATTERNS if (m := pat.fullmatch(seg))), None)):
        return False
    span = match.span("id")
    remaining = f"{seg[: span[0]]}/{seg[span[1] :]}"
    if _LONG_DIGITS_RE.search(remaining) or _has_luhn(remaining):
        return False
    return all(
        m.span() == span
        for m in _CARD_RE.finditer(seg)
        if _passes_luhn(re.sub(r"\D", "", m.group(0)))
    )


def _is_valid_entity_seg(raw: str, dec: str) -> bool:
    if not _is_entity_seg(dec):
        return False
    return raw == dec or _is_entity_seg(re.sub(r"%3a", ":", raw, flags=re.I))


def _is_entity_param(key: str, val: str, *, is_fb: bool) -> bool:
    low = key.lower()
    if is_fb and low == "set":
        return bool(_FB_SET_RE.fullmatch(val))
    return low in _ENTITY_PARAMS and val.isascii() and val.isdigit()


def _has_bad_query_card(query: str, *, bad_path: bool, is_fb: bool) -> bool:
    for item in re.split(r"[&;]", query):
        raw_k, _, raw_v = item.partition("=")
        dec_k, dec_v = unquote_plus(raw_k), unquote_plus(raw_v)
        if _has_luhn(raw_k) or _has_luhn(dec_k):
            return True
        ok = (
            not bad_path
            and raw_k == dec_k
            and raw_v == dec_v
            and _is_entity_param(dec_k, dec_v, is_fb=is_fb)
        )
        if not ok and any(_has_luhn(val) for val in (raw_v, dec_v, unquote_plus(dec_v))):
            return True
    return False


def _detect_entity_url_cards(parsed: SplitResult, host: str) -> str | None:
    segs = [(r, unquote_plus(r)) for r in parsed.path.split("/") if r]
    bad = any(_is_card_seg(s) for _, s in segs)
    if any(
        (_has_luhn(r) or _has_luhn(s)) and (bad or not _is_valid_entity_seg(r, s)) for r, s in segs
    ):
        return "pii:credit_card"
    bad_q = _has_bad_query_card(parsed.query, bad_path=bad, is_fb=_matches_host(host, _FB_HOSTS))
    return "pii:credit_card" if bad_q else None


def detect_sensitive_text(text: str) -> str | None:
    """Return a reason code if ``text`` contains secrets, PII, or private hosts."""
    if not text:
        return None
    return _match_secret(text) or _match_embedded_url(text) or _match_pii(text)


def detect_sensitive_url(url: str) -> str | None:
    """Return a reason code if ``url`` targets a private/internal host or embeds credentials."""
    try:
        parsed = urlsplit(url)
        authority_reason = _check_parsed_authority(parsed)
    except ValueError:
        return _malformed_url_authority(url) or _detect_text_or_unquoted(url)
    if authority_reason is not None:
        return authority_reason
    ent = _entity_host(parsed)
    for part, chk in ((parsed.path, not ent), (parsed.query, not ent), (parsed.fragment, True)):
        if reason := _detect_text_or_unquoted(part, check_card=chk):
            return reason
    return _detect_entity_url_cards(parsed, ent) if ent else None


def _matches_soft_block(text: str) -> bool:
    if any(pattern.search(text) for pattern in _SOFT_BLOCK_PATTERNS):
        return True
    return any(
        (first_match := first.search(text)) is not None
        and second.search(text, first_match.end()) is not None
        for first, second in _SOFT_BLOCK_PAIRS
    )


def detect_soft_block_content(
    content: str, *, title: str | None = None, structured_search: bool = False
) -> str | None:
    """Return a reason code if fetched/extracted text looks like a CAPTCHA or bot block.

    When ``structured_search=True`` (SEC-06), HTML soft-block regexes are bypassed
    so structured SERP JSON snippets mentioning CAPTCHA/Cloudflare terms are not
    false-positive scrubbed while blank content is still rejected.
    """
    if not content.strip():
        return "quality:empty_content"
    if structured_search:
        return None
    combined = f"{(title or '')[:512]}\n{content[:4000]}"
    return "quality:soft_block" if _matches_soft_block(combined) else None


def detect_sensitive_items(texts: Sequence[str]) -> str | None:
    """Scan a sequence of response snippets/URLs for secrets or private hosts before caching."""
    for text in texts:
        # Only inspect credentials/private hosts in response snippets; public web
        # pages often legitimately contain public contact emails.
        if reason := _match_secret(text) or _match_embedded_url(text):
            return reason
    return None


__all__ = [
    "detect_sensitive_items",
    "detect_sensitive_text",
    "detect_sensitive_url",
    "detect_soft_block_content",
    "is_private_or_internal_host",
]
