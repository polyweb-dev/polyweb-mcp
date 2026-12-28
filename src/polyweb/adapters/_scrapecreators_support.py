"""Shared ScrapeCreators wire helpers, public-field sanitization, and Fetch façade.

All helpers in this module are pure and perform no HTTP I/O, so they can be
tested deterministically and reused across Fetch dispatch, Search dispatch, and
the ScrapeCreators provider adapter.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from polyweb.adapters._text import strip_markup
from polyweb.infrastructure.cache_scrubber import (
    detect_sensitive_text,
    detect_sensitive_url,
    is_private_or_internal_host,
)
from polyweb.infrastructure.secret_redaction import (
    REDACTED,
    is_credential_name,
    redact_credentials,
)
from polyweb.models.contracts import FetchedDocument, SearchResult
from polyweb.models.scrapecreators.descriptor import (
    CursorSpec,
    ScrapeCreatorsHttpMethod,
    ScrapeCreatorsRouteDescriptor,
    estimate_route_max_credits,
    should_use_post_fallback,
)
from polyweb.models.scrapecreators.inventory import ROUTE_BY_METHOD_PATH

__all__ = [
    "MAX_METADATA_BYTES",
    "MAX_METADATA_DEPTH",
    "MAX_METADATA_KEYS",
    "MAX_METADATA_LIST_ITEMS",
    "MAX_METADATA_STRING_CHARS",
    "SCRAPECREATORS_API_HOST",
    "SCRAPECREATORS_API_KEY_HEADER",
    "SCRAPECREATORS_BASE_URL",
    "SCRAPECREATORS_STRING_BOOL_PARAMS",
    "ScrapeCreatorsNormalizedFetch",
    "ScrapeCreatorsNormalizedSearch",
    "ScrapeCreatorsNotFoundError",
    "ScrapeCreatorsPayloadError",
    "ScrapeCreatorsWireRequest",
    "bound_public_metadata",
    "build_wire_request",
    "canonicalize_public_url",
    "check_upstream_errors",
    "clean_public_text",
    "encode_wire_body_value",
    "encode_wire_query_value",
    "extract_next_cursor",
    "format_duration_ms",
    "is_forbidden_metadata_key",
    "safe_public_http_url",
    "sanitize_public_value",
]

SCRAPECREATORS_API_HOST: Final[str] = "api.scrapecreators.com"
SCRAPECREATORS_BASE_URL: Final[str] = f"https://{SCRAPECREATORS_API_HOST}"
SCRAPECREATORS_API_KEY_HEADER: Final[str] = "x-api-key"

# Boolean-typed options whose pinned OpenAPI schema declares ``type: string``;
# they must serialize as literal ``"true"`` / ``"false"`` on the wire.
SCRAPECREATORS_STRING_BOOL_PARAMS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("tiktok.transcript", "use_ai_as_fallback"),
        ("youtube.videos", "include_extras"),
        ("facebook.profile", "get_business_hours"),
        ("facebook.profile", "include_gated_profile"),
        ("google.search.company_ads", "get_ad_details"),
        ("youtube.search.search", "include_extras"),
    }
)

MAX_METADATA_DEPTH: Final[int] = 4
MAX_METADATA_LIST_ITEMS: Final[int] = 20
MAX_METADATA_KEYS: Final[int] = 32
MAX_METADATA_STRING_CHARS: Final[int] = 1_000
MAX_METADATA_BYTES: Final[int] = 16_384

_TRACKING_QUERY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "fbclid",
        "gclid",
        "igshid",
        "igsh",
        "mc_cid",
        "mc_eid",
        "download_media",
        "include_replies",
        "get_ad_details",
        "allow_long_transcription",
    }
)
_SCRAPECREATORS_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"\bsc_(?:live_|mock|test_)?[A-Za-z0-9_-]{16,}\b"
)
_URL_IN_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"https?://(?:(?!https?://|\]\(|\]\[|\)\()[^\s'\"<>`|])+",
    re.IGNORECASE,
)
_INLINE_INTERNAL_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![a-z0-9.-])(?:metadata\.goog|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]+)*"
    r"\.(?:internal|local|localhost|corp|lan|home\.arpa|intranet))(?![a-z0-9-]|\.[a-z0-9])",
    re.IGNORECASE,
)
_TRAILING_URL_PUNCT: Final[str] = ".,;:!?*_~"
_EMAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,16}[A-Za-z]{2,63}\b"
)
_SSN_RE: Final[re.Pattern[str]] = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\w)(?:\+\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\w)"
)
_PLATFORM_ID_KEYS: Final[frozenset[str]] = frozenset(
    {"id", "post_id", "video_id", "channel_id", "entity_id", "rest_id", "ad_id"}
    | {"aweme_id", "cid", "comment_id", "feedback_id", "page_id", "product_id", "uid", "user_id"}
)
_LINKEDIN_URN_ID_RE: Final[re.Pattern[str]] = re.compile(r"urn:li:[A-Za-z0-9_-]+:\d{13,20}")
_ALLOWED_PAGINATION_KEYS: Final = frozenset({"expansiontoken", "repliescontinuationtoken"})
_OPAQUE_KEYS: Final = frozenset({"expansion_token", "repliesContinuationToken", "reply_cursor"})
_BLOCK_TAG_RE: Final = re.compile(
    r"(?:<br\s*/?>|</(?:p|div|li|blockquote|h[1-6]|tr)\s*>)+[ \t]*", re.I
)
_TERMINAL_FALSE_FLAGS: Final[tuple[str, ...]] = (
    "has_more",
    "hasMore",
    "has_next_page",
    "hasNextPage",
    "more_available",
)
_TERMINAL_TRUE_FLAGS: Final[tuple[str, ...]] = ("isLastPage", "is_last_page")
_FALLBACK_CURSOR_KEYS: Final[tuple[str, ...]] = (
    "cursor",
    "continuationToken",
    "paginationToken",
    "after",
    "next_max_id",
    "max_cursor",
    "max_id",
    "pageToken",
    "next_page_id",
    "next_page",
    "min_time",
    "endCursor",
)
_PAG_KEYS: Final[tuple[str, ...]] = ("paging_info", "pageInfo", "data")

# Exact normalized keys (alphanumeric lowercase) stripped from public metadata:
# raw billing envelopes, private contact details, secrets/cookies, and raw
# diagnostic / HTML / media-manifest payloads.
_FORBIDDEN_METADATA_EXACT: Final[frozenset[str]] = frozenset(
    {
        "address",
        "addressstreet",
        "billing",
        "bindphone",
        "businessaddress",
        "businessaddressjson",
        "businessemail",
        "businessphone",
        "captionurl",
        "contactemail",
        "contactphone",
        "cookie",
        "cookies",
        "cost",
        "costusd",
        "creditcount",
        "credits",
        "creditscharged",
        "creditsremaining",
        "debug",
        "diagnostic",
        "diagnostics",
        "email",
        "emailaddress",
        "emailprimary",
        "emails",
        "error",
        "errorstatus",
        "extensions",
        "homeaddress",
        "htmldescription",
        "infolinks",
        "ip",
        "ipaddress",
        "logginginfotoken",
        "mezqltoken",
        "mobile",
        "mobilephone",
        "organictrackingtoken",
        "phone",
        "phonenumber",
        "phones",
        "postalcode",
        "priceusd",
        "publicemail",
        "raw",
        "rawbody",
        "rawhtml",
        "rawpayload",
        "rawresponse",
        "rawvtt",
        "requestid",
        "selftexthtml",
        "sessionid",
        "sessionidentifier",
        "ssn",
        "stack",
        "stacktrace",
        "storyboard",
        "storyboardspec",
        "streetaddress",
        "success",
        "taxid",
        "trace",
        "traceback",
        "trackauthorization",
        "vendorrequestid",
        "videodashmanifest",
        "whatsapp",
        "zipcode",
    }
)
_FORBIDDEN_METADATA_SUBSTRINGS: Final[tuple[str, ...]] = (
    "creditscharged",
    "creditsremaining",
    "creditcount",
    "email",
    "phone",
    "streetaddress",
    "businessaddress",
    "homeaddress",
    "cookie",
    "traceback",
    "stacktrace",
    "diagnostic",
)


class ScrapeCreatorsPayloadError(ValueError):
    """Raised when an upstream ScrapeCreators payload is malformed or reports an error."""


class ScrapeCreatorsNotFoundError(ScrapeCreatorsPayloadError):
    """Raised when ScrapeCreators reports a missing target resource inside a 2xx or 404 body."""


@dataclass(frozen=True)
class ScrapeCreatorsWireRequest:
    """One deterministic, fixed-host HTTP operation to send to ScrapeCreators."""

    descriptor: ScrapeCreatorsRouteDescriptor
    method: ScrapeCreatorsHttpMethod
    url: str
    query_params: Mapping[str, str]
    json_body: Mapping[str, Any] | None
    encoded_get_url_bytes: int
    max_credits: int
    timeout_seconds: int
    outer_budget_seconds: int
    canonical_target_url: str
    continuation_binding: str | None = None

    def full_url(self) -> str:
        """Return the concrete request URL with encoded query string (GET) or base path (POST)."""
        if not self.query_params:
            return self.url
        return f"{self.url}?{urlencode(list(self.query_params.items()))}"


@dataclass(frozen=True)
class ScrapeCreatorsNormalizedFetch:
    """Normalized Fetch document and safe provider metadata (no billing or secret fields)."""

    document: FetchedDocument
    provider_metadata: dict[str, Any]
    next_cursor: str | None
    truncated: bool


@dataclass(frozen=True)
class ScrapeCreatorsNormalizedSearch:
    """Normalized Search results and safe provider metadata (no billing or secret fields)."""

    results: list[SearchResult]
    provider_metadata: dict[str, Any]
    next_cursor: str | None
    total_results: int
    parse_errors: tuple[dict[str, object], ...] = ()
    truncated: bool = False


def encode_wire_query_value(value: object) -> str:
    """Serialize one scalar option value for a ScrapeCreators GET query string."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    raise ValueError(f"unsupported wire parameter value type: {type(value).__name__}")


def encode_wire_body_value(route_id: str, option_name: str, value: object) -> Any:
    """Serialize one scalar option value for a ScrapeCreators JSON POST body."""
    if isinstance(value, bool):
        if (route_id, option_name) in SCRAPECREATORS_STRING_BOOL_PARAMS:
            return "true" if value else "false"
        return value
    if isinstance(value, (int, float, str)):
        return value
    raise ValueError(f"unsupported wire body value type: {type(value).__name__}")


def build_wire_request(
    descriptor: ScrapeCreatorsRouteDescriptor,
    wire_entries: tuple[tuple[str, str, object], ...],
    *,
    canonical_target_url: str,
    option_values: Mapping[str, object],
    continuation_binding: str | None = None,
) -> ScrapeCreatorsWireRequest:
    """Build one fixed-host ScrapeCreators wire request with >8 KiB POST overflow handling.

    Each entry in ``wire_entries`` is ``(option_name, wire_param_name, raw_value)``.
    """
    if descriptor.exposure != "enabled":
        raise ValueError(
            f"route {descriptor.route_id!r} ({descriptor.exposure}) cannot be dispatched publicly"
        )
    max_credits = estimate_route_max_credits(descriptor, option_values)
    base_endpoint = f"{SCRAPECREATORS_BASE_URL}{descriptor.path}"
    query_pairs: list[tuple[str, str]] = [
        (wire_name, encode_wire_query_value(raw_val)) for _, wire_name, raw_val in wire_entries
    ]
    encoded_get_url = f"{base_endpoint}?{urlencode(query_pairs)}" if query_pairs else base_endpoint
    encoded_bytes = len(encoded_get_url.encode("utf-8"))

    if should_use_post_fallback(descriptor, encoded_bytes):
        assert descriptor.post_fallback_path is not None
        post_descriptor = ROUTE_BY_METHOD_PATH[("POST", descriptor.post_fallback_path)]
        body = {
            wire_name: encode_wire_body_value(descriptor.route_id, opt_name, raw_val)
            for opt_name, wire_name, raw_val in wire_entries
        }
        return ScrapeCreatorsWireRequest(
            descriptor=post_descriptor,
            method="POST",
            url=f"{SCRAPECREATORS_BASE_URL}{post_descriptor.path}",
            query_params=MappingProxyType({}),
            json_body=MappingProxyType(body),
            encoded_get_url_bytes=encoded_bytes,
            max_credits=max_credits,
            timeout_seconds=post_descriptor.deadline.provider_timeout_seconds,
            outer_budget_seconds=post_descriptor.deadline.outer_budget_seconds,
            canonical_target_url=canonical_target_url,
            continuation_binding=continuation_binding,
        )

    return ScrapeCreatorsWireRequest(
        descriptor=descriptor,
        method=descriptor.method,
        url=base_endpoint,
        query_params=MappingProxyType(dict(query_pairs)),
        json_body=None,
        encoded_get_url_bytes=encoded_bytes,
        max_credits=max_credits,
        timeout_seconds=descriptor.deadline.provider_timeout_seconds,
        outer_budget_seconds=descriptor.deadline.outer_budget_seconds,
        canonical_target_url=canonical_target_url,
        continuation_binding=continuation_binding,
    )


def check_upstream_errors(
    payload: Mapping[str, Any], descriptor: ScrapeCreatorsRouteDescriptor
) -> None:
    """Fail closed when ScrapeCreators reports an error inside a 2xx or 404 body."""
    err = payload.get("error")
    err_status = payload.get("errorStatus")
    if isinstance(err, str) and err.strip():
        if err.strip().lower() == "not_found" or err_status == 404:
            raise ScrapeCreatorsNotFoundError("target resource not found")
        raise ScrapeCreatorsPayloadError("ScrapeCreators returned an error response")
    if payload.get("success") is False:
        raise ScrapeCreatorsPayloadError("ScrapeCreators returned an unsuccessful response")
    if (
        descriptor.route_id == "twitter.profile"
        and "userId" in payload
        and payload.get("userId") is None
        and not payload.get("legacy")
        and not payload.get("core")
    ):
        raise ScrapeCreatorsNotFoundError("target profile not found")


def _int_cursor_in_bounds(value: int, spec: CursorSpec) -> bool:
    if value <= 0:
        return False
    if spec.min_value is not None and value < spec.min_value:
        return False
    return spec.max_value is None or value <= spec.max_value


def _coerce_cursor(value: object, spec: CursorSpec) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value) if _int_cursor_in_bounds(value, spec) else None
    if isinstance(value, str):
        text = value.strip()
        if not text or text == "null":
            return None
        if spec.wire_type == "integer":
            if not (text.isascii() and text.isdigit()):
                return None
            num = int(text)
            return str(num) if _int_cursor_in_bounds(num, spec) else None
        return text
    return None


def _is_falsy_flag(val: object) -> bool:
    if isinstance(val, int):
        return val == 0
    return isinstance(val, str) and val.strip().lower() in {"0", "false"}


def _is_terminal_page(payload: Mapping[str, Any]) -> bool:
    srcs = (payload, *(m for k in _PAG_KEYS if isinstance(m := payload.get(k), Mapping)))
    return any(_is_falsy_flag(s.get(f)) for s in srcs for f in _TERMINAL_FALSE_FLAGS) or any(
        s.get(f) is True for s in srcs for f in _TERMINAL_TRUE_FLAGS
    )


def _extract_reddit_comments_cursor(
    payload: Mapping[str, Any], spec: CursorSpec
) -> tuple[bool, str | None]:
    more = payload.get("more")
    if not isinstance(more, Mapping):
        return False, None
    if _is_falsy_flag(more.get("has_more")):
        return True, None
    cur = _coerce_cursor(more.get("cursor"), spec)
    return (True, cur) if cur is not None else (False, None)


def extract_next_cursor(
    payload: Mapping[str, Any],
    descriptor: ScrapeCreatorsRouteDescriptor,
) -> str | None:
    """Extract the opaque continuation cursor when the route supports pagination."""
    spec = descriptor.cursor
    if spec is None or _is_terminal_page(payload):
        return None
    if descriptor.route_id in {"reddit.comments", "reddit.comments.post"}:
        handled, reddit_cur = _extract_reddit_comments_cursor(payload, spec)
        if handled:
            return reddit_cur
    primary_key = "next_page" if spec.wire_param == "page" else spec.wire_param
    for src in (payload, *(payload.get(k) for k in _PAG_KEYS)):
        if not isinstance(src, Mapping):
            continue
        seen: set[str] = set()
        for key in (primary_key, *spec.alias_wire_params, *_FALLBACK_CURSOR_KEYS):
            if key in seen or key == "page":
                continue
            seen.add(key)
            if (cur := _coerce_cursor(src.get(key), spec)) is not None:
                return cur
    return None


def canonicalize_public_url(url: str) -> str:
    """Normalize a validated public HTTP(S) URL (lowercase host, drop fragment/tracking params)."""
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    default_port = 80 if scheme == "http" else 443
    netloc = host if parsed.port in (None, default_port) else f"{host}:{parsed.port}"
    path = parsed.path or "/"
    kept_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_QUERY_KEYS
    ]
    query = urlencode(kept_query)
    return urlunsplit((scheme, netloc, path, query, ""))


def safe_public_http_url(value: object) -> str | None:
    """Return a clean public http(s) URL string, or ``None`` if unsafe/private/malformed."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or "\\" in text:
        return None
    try:
        parsed = urlsplit(text)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return None
    if is_private_or_internal_host(parsed.hostname):
        return None
    if detect_sensitive_url(text) is not None:
        return None
    return text


def is_forbidden_metadata_key(key: str) -> bool:
    """Return True if ``key`` names billing, private contact, credential, or diagnostic data."""
    normalized = "".join(ch for ch in key.lower() if ch.isalnum())
    if not normalized:
        return True
    if normalized in _ALLOWED_PAGINATION_KEYS:
        return False
    if is_credential_name(key) or normalized in _FORBIDDEN_METADATA_EXACT:
        return True
    return any(tok in normalized for tok in _FORBIDDEN_METADATA_SUBSTRINGS)


def _trim_url_token(raw: str) -> tuple[str, str]:
    trimmed = raw.rstrip(_TRAILING_URL_PUNCT)
    while trimmed:
        last = trimmed[-1]
        should_trim = (
            last in _TRAILING_URL_PUNCT
            or (last == ")" and trimmed.count(")") > trimmed.count("("))
            or (last == "]" and trimmed.count("]") > trimmed.count("["))
        )
        if not should_trim:
            break
        trimmed = trimmed[:-1]
    return trimmed, raw[len(trimmed) :]


def _redact_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    trimmed, suffix = _trim_url_token(raw)
    if safe_public_http_url(trimmed) is None:
        return f"{REDACTED}{suffix}"
    return raw


def _redact_sensitive_urls_in_text(text: str) -> str:
    text = _URL_IN_TEXT_RE.sub(_redact_url_match, text)
    return _INLINE_INTERNAL_HOST_RE.sub(REDACTED, text)


def _strip_html_plain(value: str) -> str:
    return strip_markup(_BLOCK_TAG_RE.sub(" ", value)) if "<" in value else strip_markup(value)


def clean_public_text(value: object, *, max_chars: int | None = None) -> str | None:
    """Strip HTML tags, normalize whitespace, and redact credentials/PII/private URLs."""
    if not isinstance(value, str):
        return None
    plain = _strip_html_plain(value)
    lines = [line.rstrip() for line in plain.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    cleaned = "\n".join(lines).strip()
    if not cleaned:
        return None
    cleaned = redact_credentials(cleaned)
    cleaned = _SCRAPECREATORS_KEY_RE.sub(REDACTED, cleaned)
    cleaned = _redact_sensitive_urls_in_text(cleaned)
    cleaned = _SSN_RE.sub(REDACTED, cleaned)
    cleaned = _EMAIL_RE.sub(REDACTED, cleaned)
    cleaned = _PHONE_RE.sub(REDACTED, cleaned)
    if max_chars is not None and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
    return cleaned or None


def _contains_sensitive_metadata_string(text: str, *, key: str | None = None) -> bool:
    if _SCRAPECREATORS_KEY_RE.search(text):
        return True
    if redact_credentials(text) != text:
        return True
    if _EMAIL_RE.search(text) or _SSN_RE.search(text) or _PHONE_RE.search(text):
        return True
    if key in _PLATFORM_ID_KEYS and (text.isdigit() or _LINKEDIN_URN_ID_RE.fullmatch(text)):
        return False
    if _URL_IN_TEXT_RE.fullmatch(text):
        return detect_sensitive_url(text) is not None
    return detect_sensitive_text(text) is not None


def _sanitize_public_str(value: str, *, key: str | None) -> str | None:
    text = _strip_html_plain(value).strip()
    if not text or _contains_sensitive_metadata_string(text, key=key):
        return None
    if key in _OPAQUE_KEYS:
        return text if len(text) <= 1_024 else None
    if len(text) > MAX_METADATA_STRING_CHARS:
        text = text[:MAX_METADATA_STRING_CHARS].rstrip()
    return text or None


def _sanitize_public_list(values: list[Any] | tuple[Any, ...], depth: int) -> list[Any] | None:
    items: list[Any] = []
    for entry in values:
        if len(items) >= MAX_METADATA_LIST_ITEMS:
            break
        cleaned = sanitize_public_value(entry, depth=depth + 1)
        if cleaned is not None:
            items.append(cleaned)
    return items or None


def _sanitize_public_mapping(mapping: Mapping[str, Any], depth: int) -> dict[str, Any] | None:
    cleaned_dict: dict[str, Any] = {}
    for k, v in mapping.items():
        if len(cleaned_dict) >= MAX_METADATA_KEYS:
            break
        if not isinstance(k, str) or is_forbidden_metadata_key(k):
            continue
        cleaned_v = sanitize_public_value(v, depth=depth + 1, key=k)
        if cleaned_v is not None:
            cleaned_dict[k] = cleaned_v
    return cleaned_dict or None


def sanitize_public_value(value: Any, *, depth: int = 0, key: str | None = None) -> Any:
    """Sanitize and bound one structured public metadata value, dropping secrets/PII."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if isinstance(value, str):
        return _sanitize_public_str(value, key=key)
    if depth >= MAX_METADATA_DEPTH:
        return None
    if isinstance(value, (list, tuple)):
        return _sanitize_public_list(value, depth)
    if isinstance(value, Mapping):
        return _sanitize_public_mapping(value, depth)
    return None


def format_duration_ms(ms: object) -> str | None:
    if isinstance(ms, bool) or not isinstance(ms, int) or ms < 0:
        return None
    return "{}:{:02d}".format(*divmod((ms + 500) // 1_000, 60))


def bound_public_metadata(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitize and byte-cap a top-level ``FetchedDocument.metadata`` dictionary."""
    result: dict[str, Any] = {}
    for key, val in raw.items():
        if len(result) >= MAX_METADATA_KEYS:
            break
        if not isinstance(key, str) or is_forbidden_metadata_key(key):
            continue
        cleaned = sanitize_public_value(val, depth=0, key=key)
        if cleaned is None:
            continue
        candidate = {**result, key: cleaned}
        if len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > (
            MAX_METADATA_BYTES
        ):
            continue
        result[key] = cleaned
    return result
