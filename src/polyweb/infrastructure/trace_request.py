"""The full request a trace shows for debugging, with credentials and PII masked.

The Activity trace detail serves this JSON so an operator can see exactly what
was asked: every field of the search or fetch request, defaults included. Two
kinds of value never leave the process unmasked:

* Credentials. A credential-, header-, cookie- or token-shaped key keeps its
  place in the JSON with the value ``"[REDACTED]"``, so the shape of the
  request stays readable. Inline secrets inside text (``Bearer …``,
  ``api_key=…``, ``pw_…``, ``sk-…``) are replaced the same way.
* Personal data inside text. Email addresses, payment card numbers (Luhn
  checked), phone numbers and IP addresses become ``[EMAIL]``, ``[CARD]``,
  ``[PHONE]`` and ``[IP]``.

Callers decide whether payload content may be kept at all (the project's
metadata-only policy and zero data retention); this module only masks.
"""

import ipaddress
import json
import re
from typing import Final

from polyweb.infrastructure import observability as _obs
from polyweb.infrastructure.observability import is_sensitive_key
from polyweb.models.contracts import FetchRequest, SearchRequest

REDACTED: Final = "[REDACTED]"

INLINE_SECRET_RE: Final = re.compile(
    r"(?i)(\b(?:api[_-]?key|authorization|password|secret|token)[=:])[^\s,;\"'\\]+"
    r"|Bearer\s+[^\s\"\\]+|pw_[\w-]{8,}|sk-[\w-]{12,}"
)
_EMAIL_RE: Final = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CARD_RE: Final = re.compile(r"(?<![\w.])\d(?:[ -]?\d){12,18}(?![\w.])")
_PHONE_RE: Final = re.compile(
    r"(?<![\w.])(?:\+\d[\d ().-]{6,}\d|\(?\d{2,4}\)?[ .-]\d[\d ().-]{4,}\d)(?![\w.])"
)
_IPV4_RE: Final = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_IPV6_RE: Final = re.compile(r"(?<![\w:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])")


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

    text = INLINE_SECRET_RE.sub(lambda m: f"{m.group(1) or ''}{REDACTED}", text)
    text = _EMAIL_RE.sub("[EMAIL]", text)
    text = _IPV4_RE.sub(_ip, text)
    text = _IPV6_RE.sub(_ip, text)
    text = _CARD_RE.sub(_card, text)
    return _PHONE_RE.sub(_phone, text)


def mask_value(value: object) -> object:
    """Mask a JSON value: credential keys keep their place, text is masked."""

    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        return {
            str(key): REDACTED if is_sensitive_key(str(key)) else mask_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [mask_value(item) for item in value]
    return value


def masked_request_json(request: SearchRequest | FetchRequest) -> str:
    """Return the whole request as compact JSON, with credentials and PII masked.

    The result is marked as already scrubbed, so span capture keeps the masked
    credential keys instead of dropping them a second time.
    """

    raw = request.model_dump(mode="json", exclude_none=True)
    return _obs._ScrubbedJson(
        json.dumps(mask_value(raw), separators=(",", ":"), ensure_ascii=False)
    )
