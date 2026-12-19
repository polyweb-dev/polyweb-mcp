"""The full request a trace shows for debugging, with credentials and PII masked.

The Activity trace detail serves this JSON so an operator can see exactly what
was asked: every field of the search or fetch request, defaults included. Two
kinds of value never leave the process unmasked:

* Credentials. A credential-, header-, cookie- or token-shaped key keeps its
  place in the JSON with the value ``"[REDACTED]"``, so the shape of the
  request stays readable. Inline secrets inside text are redacted by the shared
  engine in :mod:`polyweb.infrastructure.secret_redaction`, which trace masking
  and provider-error logging both use.
* Personal data inside text. Email addresses, payment card numbers (Luhn
  checked), US social security numbers, phone numbers and IP addresses become
  ``[EMAIL]``, ``[CARD]``, ``[SSN]``, ``[PHONE]`` and ``[IP]``.

A URL hides both kinds behind percent-encoding, so each query parameter is also
examined decoded, and a parameter whose decoded value holds a secret or
personal data is redacted whole. Signature parameters of presigned cloud URLs
are redacted by name.

Every pattern is bounded, so masking stays linear on long input.

Callers decide whether payload content may be kept at all (the project's
metadata-only policy and zero data retention); this module only masks.
"""

import ipaddress
import json
import math
import re
from collections.abc import Callable, Mapping
from typing import Final
from urllib.parse import unquote_plus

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
# Userinfo up to the last ``@`` of the authority. ``"`` and ``,`` are excluded
# so an ``@`` in a neighbouring JSON field cannot pull the host in with it.
_URL_USERINFO_RE: Final = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,15}://)[^\s/?#\"',}\]]+@")
_QUERY_PARAM_RE: Final = re.compile(r"([?&])([^=&#\s]{1,256})=([^&#\s]{0,4096})")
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

_EMAIL_RE: Final = re.compile(
    r"(?<![\w.%+-])[\w.%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,16}[A-Za-z]{2,63}\b"
)
# ``-`` is a boundary character, so digits inside UUIDs and slugs stay as they are.
_CARD_RE: Final = re.compile(r"(?<![\w.-])\d(?:[ -]?\d){12,18}(?![\w.-])")
_SSN_RE: Final = re.compile(r"(?<![\w.-])\d{3}-\d{2}-\d{4}(?![\w.-])")
_PHONE_RE: Final = re.compile(
    r"(?<![\w.+-])(?:\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5}"
    r"|\(?\d{3}\)?[ .-]?\d{3}[ .-]\d{4})(?![\w.-])"
)
_IPV4_RE: Final = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_IPV6_RE: Final = re.compile(r"(?<![\w:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])")

INLINE_TOKEN_RE: Final = VENDOR_TOKEN_RE


def _sensitive_name(name: str) -> bool:
    canonical = "".join(character for character in name.lower() if character.isalnum())
    if _TOKEN_COUNT_RE.fullmatch(canonical):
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


def _digits(text: str) -> str:
    return "".join(character for character in text if character.isdigit())


def _luhn(number: str) -> bool:
    total = 0
    for index, character in enumerate(reversed(number)):
        digit = int(character)
        if index % 2:
            digit = digit * 2 - 9 if digit > 4 else digit * 2
        total += digit
    return total % 10 == 0


def _card(match: re.Match[str]) -> str:
    return "[CARD]" if _luhn(_digits(match.group())) else match.group()


def _phone(match: re.Match[str]) -> str:
    return "[PHONE]" if 9 <= len(_digits(match.group())) <= 15 else match.group()


def _ip(match: re.Match[str]) -> str:
    try:
        ipaddress.ip_address(match.group())
    except ValueError:
        return match.group()
    return "[IP]"


def _mask_personal_data(text: str) -> str:
    if "@" in text:
        text = _EMAIL_RE.sub("[EMAIL]", text)
    text = _IPV4_RE.sub(_ip, text)
    if ":" in text:
        text = _IPV6_RE.sub(_ip, text)
    text = _CARD_RE.sub(_card, text)
    text = _SSN_RE.sub("[SSN]", text)
    return _PHONE_RE.sub(_phone, text)


def _hides_secret(decoded: str) -> bool:
    """True when a percent-decoded value holds a credential or personal data."""

    return redact_inline_secrets(decoded) != decoded or _mask_personal_data(decoded) != decoded


def _mask_query_param(match: re.Match[str]) -> str:
    separator, name, value = match.group(1), match.group(2), match.group(3)
    canonical = "".join(character for character in name.lower() if character.isalnum())
    if canonical in _PRESIGNED_PARAMS or _sensitive_name(name):
        return f"{separator}{name}={REDACTED}"
    decoded = unquote_plus(value)
    # Only act when decoding reveals something: a parameter that is already
    # plain text is left to the normal text passes, which keep its wording.
    if decoded != value and _hides_secret(decoded):
        return f"{separator}{name}={REDACTED}"
    return match.group(0)


def _mask_urls(text: str) -> str:
    """Redact credential-bearing query parameters inside every URL in ``text``.

    Only the parameter's value is rewritten, so the rest of the URL keeps its
    exact spelling and encoding.
    """

    if "://" not in text:
        return text
    return _URL_RE.sub(lambda m: _QUERY_PARAM_RE.sub(_mask_query_param, m.group(0)), text)


def mask_text(text: str) -> str:
    """Replace inline secrets and personal data inside one string."""

    return _mask_personal_data(redact_inline_secrets(_mask_urls(text)))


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

    for limits in _LIMIT_TIERS:
        encoded = _compact_json(mask_value(raw, limits, mask))
        if len(encoded) <= MAX_REQUEST_JSON_CHARS:
            return mark_scrubbed_json(encoded)
    return mark_scrubbed_json(_compact_json({"truncated": "request too large to record"}))


def masked_request_json(request: SearchRequest | FetchRequest) -> str:
    """Return the whole request as compact JSON, with credentials and PII masked.

    Long strings and lists are cut until the JSON fits ``MAX_REQUEST_JSON_CHARS``.
    The result is marked as already scrubbed, so span capture keeps the masked
    credential keys instead of dropping them a second time.
    """

    return _capped_json(request.model_dump(mode="json", exclude_none=True), mask_text)


def masked_options_json(options: object) -> str:
    """Return request options as JSON: credential keys dropped, text masked.

    Masked and capped exactly like the request itself, so options cannot carry
    personal data the request has masked, nor grow past the size cap.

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
