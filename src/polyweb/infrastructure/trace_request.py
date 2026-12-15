"""The full request a trace shows for debugging, with credentials and PII masked.

The Activity trace detail serves this JSON so an operator can see exactly what
was asked: every field of the search or fetch request, defaults included. Two
kinds of value never leave the process unmasked:

* Credentials. A credential-, header-, cookie- or token-shaped key keeps its
  place in the JSON with the value ``"[REDACTED]"``, so the shape of the
  request stays readable. Inline secrets inside text (URL user info,
  ``Authorization: Basic …``, ``access_token=…``, ``Bearer …`` and known key
  formats such as ``pw_…``, ``fs_live_…``, ``sk-…`` or JWTs) are replaced the
  same way.
* Personal data inside text. Email addresses, payment card numbers (Luhn
  checked), US social security numbers, phone numbers and IP addresses become
  ``[EMAIL]``, ``[CARD]``, ``[SSN]``, ``[PHONE]`` and ``[IP]``.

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

from polyweb.infrastructure.observability import (
    is_sensitive_key,
    mark_scrubbed_json,
    scrubbed_json_dumps,
)
from polyweb.models.contracts import FetchRequest, SearchRequest

REDACTED: Final = "[REDACTED]"
# The stored request stays small: Activity lists decode it on every row.
MAX_REQUEST_JSON_CHARS: Final = 32_768
# (longest string, longest list) tried in turn until the JSON fits the cap.
_LIMIT_TIERS: Final = ((2_048, 100), (256, 20), (64, 5))

# ``name:`` / ``name=`` prefixes, the name bare or quoted (``"api_key": …``).
# The value is matched separately so a prefix inside an already-redacted value
# is skipped, and ``&``/``#`` end a bare value.
_FIELD_PREFIX_RE: Final = re.compile(r"(?<![\w.-])([\"']?)([A-Za-z][\w.-]{0,63})\1\s*([:=])\s*")
_FIELD_VALUE_RE: Final = re.compile(
    r"\"(?:[^\"\\\n]|\\.){0,4096}\"|'(?:[^'\\\n]|\\.){0,4096}'"
    # A quote that never closes: the value runs to the line end.
    r"|[\"'][^\n]{0,4096}"
    r"|(?i:(?:apikey|basic|bearer|digest|negotiate|token)\s+)?[^\s,;&#\"'\\]{1,4096}"
)
# Up to the last ``@`` of the authority, so a password holding ``@`` is covered.
_URL_USERINFO_RE: Final = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,15}://)[^\s/?#]+@")
# Token counts (``max_tokens``), which are numbers, not credentials.
_TOKEN_COUNT_RE: Final = re.compile(
    r"(?:max|min|maximum|minimum|input|output|prompt|completion|total|reasoning|cached"
    r"|numberof)+tokens"
)
_TOKEN_RES: Final = (
    # A Bearer token must look like one, so prose ("the bearer of") survives.
    r"(?i:\bbearer\s+(?:[\w.~+/=-]{16,}|[A-Za-z]{0,15}[\d._~+/=-][\w.~+/=-]{0,4096}))",
    r"\bpw_[\w-]{8,}",
    r"\bsk-[\w-]{12,}",
    r"\bfs_live_[\w-]{12,}",
    r"\btvly-[\w-]{12,}",
    r"(?i:\bfc-[0-9a-f]{20,})",
    r"\bgh[pousr]_\w{20,}",
    r"\bxox[baprs]-[\w-]{16,}",
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    r"\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}",
)
INLINE_TOKEN_RE: Final = re.compile("|".join(_TOKEN_RES))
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


def _sensitive_name(name: str) -> bool:
    canonical = "".join(character for character in name.lower() if character.isalnum())
    if _TOKEN_COUNT_RE.fullmatch(canonical):
        return False
    return "accesskey" in canonical or is_sensitive_key(name)


def _quoted(marker: str, value: str) -> str:
    """``marker`` in the quotes ``value`` had: none, an open quote, or a pair."""

    opening = value[:1] if value[:1] in {'"', "'"} else ""
    closing = opening if opening and len(value) > 1 and value.endswith(opening) else ""
    return f"{opening}{marker}{closing}"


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
    parts: list[str] = []
    end = 0
    for prefix in _FIELD_PREFIX_RE.finditer(text):
        if prefix.start() < end or not _sensitive_name(prefix.group(2)):
            continue
        if not prefix.group(1) and prefix.group(3) == ":" and "cookie" in prefix.group(2).lower():
            # A bare ``Cookie:`` header holds ``;``-separated pairs up to the line end.
            value_end = text.find("\n", prefix.end())
            value_end = len(text) if value_end < 0 else value_end
            if value_end == prefix.end():
                continue  # nothing after the header name
        elif value := _FIELD_VALUE_RE.match(text, prefix.end()):
            value_end = value.end()
        else:
            continue
        parts.extend((text[end : prefix.end()], _quoted(REDACTED, text[prefix.end() : value_end])))
        end = value_end
    parts.append(text[end:])
    return INLINE_TOKEN_RE.sub(REDACTED, "".join(parts))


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


def mask_text(text: str) -> str:
    """Replace inline secrets and personal data inside one string."""

    text = redact_inline_secrets(text)
    if "@" in text:
        text = _EMAIL_RE.sub("[EMAIL]", text)
    text = _IPV4_RE.sub(_ip, text)
    if ":" in text:
        text = _IPV6_RE.sub(_ip, text)
    text = _CARD_RE.sub(_card, text)
    text = _SSN_RE.sub("[SSN]", text)
    return _PHONE_RE.sub(_phone, text)


def mask_value(
    value: object,
    limits: tuple[int, int] | None = None,
    mask: Callable[[str], str] = mask_text,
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
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, Mapping):
        return {
            mask(str(key)): REDACTED
            if _sensitive_name(str(key))
            else mask_value(item, limits, mask)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        items = [mask_value(item, limits, mask) for item in value[: most or None]]
        if most and len(value) > most:
            items.append(f"[{len(value) - most} more items]")
        return items
    return value


def masked_request_json(request: SearchRequest | FetchRequest) -> str:
    """Return the whole request as compact JSON, with credentials and PII masked.

    Long strings and lists are cut until the JSON fits ``MAX_REQUEST_JSON_CHARS``.
    The result is marked as already scrubbed, so span capture keeps the masked
    credential keys instead of dropping them a second time.
    """

    raw = request.model_dump(mode="json", exclude_none=True)
    for limits in _LIMIT_TIERS:
        encoded = _compact_json(mask_value(raw, limits))
        if len(encoded) <= MAX_REQUEST_JSON_CHARS:
            return mark_scrubbed_json(encoded)
    return mark_scrubbed_json(_compact_json({"truncated": "request too large to record"}))


def masked_options_json(options: object) -> str:
    """Return request options as JSON: credential keys dropped, inline secrets redacted.

    Strings are redacted before serializing, so the result is always valid JSON.
    """

    cleaned = json.loads(scrubbed_json_dumps(options))
    return mark_scrubbed_json(_compact_json(mask_value(cleaned, mask=redact_inline_secrets)))


def _compact_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
