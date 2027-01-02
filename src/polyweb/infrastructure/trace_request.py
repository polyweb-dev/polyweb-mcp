"""Record full trace requests with credentials masked.

Structured credential keys retain their shape with a redacted value. The
shared credential redactor handles inline secrets. URL parameters are also
checked after percent-decoding, and presigned URL signatures are masked by name.

Project capture policy determines whether request content may be recorded.
Metadata-only capture and zero data retention omit that content.
"""

import json
import math
import re
from collections.abc import Callable, Mapping
from typing import Final
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from polyweb.infrastructure.observability import (
    is_sensitive_key,
    mark_scrubbed_json,
    scrubbed_json_dumps,
)
from polyweb.infrastructure.secret_redaction import (
    REDACTED,
    URL_BOUNDARY,
    VENDOR_TOKEN_RE,
    is_credential_name,
    redact_credentials,
)
from polyweb.models.contracts import FetchRequest, SearchRequest

# The stored request stays small: Activity lists decode it on every row.
MAX_REQUEST_JSON_CHARS: Final = 32_768
# (longest string, longest list) tried in turn until the JSON fits the cap.
_LIMIT_TIERS: Final = ((2_048, 100), (256, 20), (64, 5))
# A request nests only a few levels; deeper input is a schema, not a request,
# and recursing it would raise inside the span annotation after the provider
# has already been billed.
_MAX_DEPTH: Final = 32

# Token counts (``max_tokens``), which are numbers, not credentials.
_TOKEN_COUNT_RE: Final = re.compile(
    r"(?:max|min|maximum|minimum|input|output|prompt|completion|total|reasoning|cached"
    r"|numberof)+tokens"
)

_URL_RE: Final = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{0,15}://[^\s\"'<>`]+")
# Inline userinfo excludes quote delimiters to protect neighbouring quoted
# fields. FetchRequest.url is parsed structurally before this text pass.
_URL_USERINFO_RE: Final = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,15}://)[^\s/?#\"'}\]]+@")
_QUERY_PARAM_RE: Final = re.compile(r"([?&#])([^=&#\s]{1,256})=([^&#\s]*)")
# Signature and key-id parameters of presigned cloud URLs (AWS S3 v4, Azure
# SAS, GCS v2). ``x-amz-credential`` and ``awsaccesskeyid`` already read as
# credentials by name; these do not.
_PRESIGNED_PARAMS: Final = frozenset(
    {
        "sig",
        "signature",
        "xamzsignature",
        "xamzsecuritytoken",
        "xgoogsignature",
        "googleaccessid",
    }
)

INLINE_TOKEN_RE: Final = VENDOR_TOKEN_RE


def _sensitive_name(name: str) -> bool:
    canonical = "".join(character for character in name.lower() if character.isalnum())
    if canonical == "maximumnumberoftokensperurl" or _TOKEN_COUNT_RE.fullmatch(canonical):
        return False
    return is_credential_name(name) or is_sensitive_key(name)


def _cut(value: str, longest: int) -> str:
    """Cut ``value`` to ``longest`` characters without splitting a ``[MARKER]``."""

    cut = value[:longest]
    start = cut.rfind("[")
    if start >= 0 and "]" not in cut[start:] and 0 < value.find("]", start) - start <= 12:
        cut = cut[:start]
    return f"{cut}…[{len(value) - len(cut)} more characters]"


def redact_inline_secrets(text: str) -> str:
    """Redact credentials inside text: URL userinfo, credential fields and known tokens."""

    text = _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}{REDACTED}@", text)
    return redact_credentials(text, URL_BOUNDARY, names_credential=_sensitive_name)


def _mask_query_param(match: re.Match[str], decode_values: bool) -> str:
    separator, name, value = match.group(1), match.group(2), match.group(3)
    decoded_name = unquote_plus(name)
    canonical = "".join(character for character in decoded_name.lower() if character.isalnum())
    if canonical in _PRESIGNED_PARAMS or _sensitive_name(name) or _sensitive_name(decoded_name):
        return f"{separator}{name}={REDACTED}"
    if not decode_values:
        return match.group(0)
    decoded = value
    for _ in range(_MAX_DEPTH):
        next_value = unquote_plus(decoded)
        if next_value == decoded:
            return match.group(0)
        decoded = next_value
        if redact_inline_secrets(_mask_urls(decoded, decode_values=False)) != decoded:
            return f"{separator}{name}={REDACTED}"
    # A still-changing opaque value cannot be inspected within the depth bound.
    if unquote_plus(decoded) != decoded:
        return f"{separator}{name}={REDACTED}"
    return match.group(0)


def _mask_urls(text: str, decode_values: bool = True) -> str:
    """Redact credential-bearing query parameters inside every URL in ``text``.

    Only the parameter's value is rewritten, so the rest of the URL keeps its
    exact spelling and encoding.
    """

    if "://" not in text:
        return text
    return _URL_RE.sub(
        lambda m: _QUERY_PARAM_RE.sub(
            lambda param: _mask_query_param(param, decode_values), m.group(0)
        ),
        text,
    )


def mask_text(text: str) -> str:
    """Replace inline credentials inside one string."""

    return redact_inline_secrets(_mask_urls(text))


def mask_value(
    value: object,
    limits: tuple[int, int] | None = None,
    mask: Callable[[str], str] = mask_text,
    depth: int = 0,
) -> object:
    """Mask a JSON value: credential keys keep their place, text is masked.

    With ``limits`` (longest string, longest list), longer values are cut and
    marked, so the result stays valid JSON of a bounded size.
    """

    longest, most = limits or (0, 0)
    if isinstance(value, str):
        value = mask(value)  # before any cut, so no secret straddles it
        if longest and len(value) > longest:
            value = _cut(value, longest)
        return value
    if isinstance(value, bytes | bytearray):
        return mask_value(value.decode("utf-8", "replace"), limits, mask, depth)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if depth >= _MAX_DEPTH:
        return "[nested too deeply]"
    if isinstance(value, Mapping):
        return {
            mask(str(key)): REDACTED
            if _sensitive_name(str(key))
            else mask_value(item, limits, mask, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        items = [mask_value(item, limits, mask, depth + 1) for item in value[: most or None]]
        if most and len(value) > most:
            items.append(f"[{len(value) - most} more items]")
        return items
    return value


def _capped_json(raw: object, mask: Callable[[str], str]) -> str:
    """Mask ``raw`` and encode it, cutting strings and lists until it fits the cap."""

    masked = mask_value(raw, mask=mask)
    for limits in _LIMIT_TIERS:
        encoded = _compact_json(mask_value(masked, limits, lambda text: text))
        if len(encoded) <= MAX_REQUEST_JSON_CHARS:
            return mark_scrubbed_json(encoded)
    return mark_scrubbed_json(_compact_json({"truncated": "request too large to record"}))


def masked_request_json(request: SearchRequest | FetchRequest) -> str:
    """Return the whole request as compact JSON, with credentials masked.

    Long strings and lists are cut until the JSON fits ``MAX_REQUEST_JSON_CHARS``.
    The result is marked as already scrubbed, so span capture keeps the masked
    credential keys instead of dropping them a second time.
    """

    raw = request.model_dump(mode="json", exclude_none=True)
    if isinstance(request, FetchRequest):
        url = urlsplit(raw["url"])
        if "@" in url.netloc:
            raw["url"] = urlunsplit(
                url._replace(netloc=REDACTED + "@" + url.netloc.rsplit("@", 1)[1])
            )
    return _capped_json(raw, mask_text)


def masked_options_json(options: object) -> str:
    """Return request options as JSON: credential keys removed or redacted, text masked.

    Inline credential masking and size limits match the request itself.

    Options come from a provider-specific schema that can nest far deeper than
    a request, so a ``RecursionError`` is reported as a marker rather than
    raised: this runs after the provider has answered and been billed, and a
    trace detail is never worth failing the call for.
    """

    try:
        return _capped_json(json.loads(scrubbed_json_dumps(options)), mask_text)
    except RecursionError:
        return mark_scrubbed_json(_compact_json({"truncated": "options nested too deeply"}))


def _compact_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
