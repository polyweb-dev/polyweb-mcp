"""One credential-redaction core, shared by trace masking and error logging.

Redacting secrets out of free text was solved once for provider errors
(:mod:`polyweb.infrastructure.resilience`) and then again, case by case, for
trace requests. Every leak the second engine had -- quoted auth schemes,
backslash-escaped payloads, multi-word and digit-prefixed field names, PEM
blocks -- was a case the first already handled, so the engine lives here and
both callers share it.

The engine redacts a *credential field and its value*: a name that reads like a
credential (``api_key``, ``x-api-key``, ``access key``, ``2fa_token``), bare or
quoted, followed by ``:`` or ``=``, then the value -- quoted, unquoted, or an
auth scheme carrying the credential after it (``Authorization: Basic <blob>``).
It also redacts credentials that stand alone, with no field name: ``Bearer
<token>`` and the vendor key formats in :data:`VENDOR_TOKEN_RE`.

Callers differ only in where an unquoted value ends, which
:class:`ValueBoundary` carries: a provider error message ends a value at
whitespace, while a URL's query string must also end it at ``&`` and ``#`` so
the parameters after a redacted one survive.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

REDACTED: Final = "[REDACTED]"

# Credential-like key tokens, compared against keys with all non-alphanumeric
# characters removed and lowercased, so ``api_key``, ``x-api-key``, ``access
# key``, and ``bearer_token`` all match.
SENSITIVE_KEY_TOKENS: Final = frozenset(
    {
        "accesskey",
        "apikey",
        "authorization",
        "bearer",
        "credential",
        "password",
        "privatekey",
        "secret",
        "token",
    }
)

# Auth scheme words: after a credential-like field name, the value can name
# the scheme and carry the credential after it (``Authorization: Basic
# <blob>``), so the scheme and credential are redacted as one unit.
_AUTH_SCHEME_WORDS: Final = frozenset(
    {"apikey", "basic", "bearer", "digest", "mac", "negotiate", "token"}
)

# ``Bearer <token>`` including an optional separator, redacted as a unit so a
# preceding ``Authorization:`` field cannot swallow the keyword first. Quoted
# tokens (``Bearer "token with spaces"``) redact as a whole value, quotes kept.
_QUOTED_VALUE_PATTERN: Final = r"(?P<quote>[\"'])(?:\\.|(?!(?P=quote)).)*(?P=quote)?"
# The same value as it appears inside an embedded JSON string, where every
# quote is backslash-escaped (``{\\"api_key\\": \\"secret\\"}``).
_ESCAPED_QUOTED_VALUE_PATTERN: Final = r"\\\"(?:(?!\\\").)*(?:\\\"|\Z)"
_ESCAPED_QUOTED_VALUE_RE: Final = re.compile(_ESCAPED_QUOTED_VALUE_PATTERN)
_QUOTED_STRING_RE: Final = re.compile(_QUOTED_VALUE_PATTERN)
# Quoted string with optional leading whitespace, for values following a
# keyword with a gap (e.g. the token after ``Bearer``).
_QUOTED_AFTER_RE: Final = re.compile(r"[ \t]*" + _QUOTED_VALUE_PATTERN)

# Field prefixes only (``name:`` / ``name=``). Values are extracted separately:
# a prefix+value single match lets a non-sensitive word (``refused:``) swallow
# an adjacent credential field as its value. Quotes are left to the value
# matchers so ``password="multi word secret"`` redacts as a whole. Keys may
# start with a digit or contain dots (``2fa_token``, ``api.key``). The gap
# after the separator cannot cross a line, so a bare ``Set-Cookie:`` at the end
# of a line never swallows the header line below it.
_FIELD_PREFIX_RE: Final = re.compile(r"(?i)(?<![\w.-])[.-]*\w[\w.-]*[ \t]*[:=][ \t]*")
# The word immediately before a field prefix, for multi-word credential names
# ("access key:") that the prefix regex can only capture the last word of.
# Searched inside a bounded window ending at the prefix, never over a slice of
# the whole text: a long text holds thousands of prefixes, and slicing or
# rescanning from the start for each one is quadratic.
_WORD_BEFORE_RE: Final = re.compile(r"([A-Za-z0-9_-]+)[ \t]*\Z")
#: How far back a credential name can reach. Names are short; the window only
#: has to cover the longest first word of a multi-word one.
_WORD_BEFORE_WINDOW: Final = 80

# Quoted key followed by a quoted or bare value (``{"api_key": sk-1}``): the
# bare alternative catches malformed or partially serialized payloads.
_ESCAPED_QUOTED_FIELD_RE: Final = re.compile(
    r"(?P<prefix>\\\"(?P<key>[^\"\\\\]{1,64})\\\"[ \t]*[:=][ \t]*)"
    r"(?P<value>" + _ESCAPED_QUOTED_VALUE_PATTERN + r"|[^\s,;\"']+)"
)
_QUOTED_FIELD_RE: Final = re.compile(
    # A key never holds a backslash: excluding it stops this pattern from
    # re-matching a value the escaped-quote pass has already redacted.
    r"(?P<prefix>(?P<key_quote>[\"'])(?P<key>[^\"'\\]+)(?P=key_quote)[ \t]*[:=][ \t]*)"
    r"(?:(?P<quoted_value>(?P<value_quote>[\"'])(?:\\[\s\S]|(?!(?P=value_quote))[\s\S])*(?P=value_quote)?)"
    r"|(?P<bare_value>[^\s,;\"'\]}]+))"
)

# Credentials recognisable on their own, with no field name in front: vendor
# and Polyweb key formats, JWTs, and PEM private-key blocks. Kept in step with
# the detection patterns in :mod:`polyweb.infrastructure.cache_scrubber`.
_VENDOR_TOKEN_PATTERNS: Final = (
    r"\bpw_[\w-]{8,}",
    r"\bsk-(?:proj-|live-|test-)?[\w-]{12,}",
    r"\bfs_live_[\w-]{12,}",
    r"\btvly-[\w-]{12,}",
    r"(?i:\bfc-[0-9a-f]{20,})",
    r"\bgh[pousr]_\w{20,}",
    r"\bxox[baprs]-[\w-]{16,}",
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    r"\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}",
)
VENDOR_TOKEN_RE: Final = re.compile("|".join(_VENDOR_TOKEN_PATTERNS))
# A PEM block holds the key across many lines; the whole block is replaced.
PEM_BLOCK_RE: Final = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?s:.*?)(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"
)


@dataclass(frozen=True)
class ValueBoundary:
    """Where an unquoted credential value ends.

    ``bare`` matches the value itself. ``cookie_to_line_end`` extends a bare
    ``Cookie:`` *header* to the end of its line, because a cookie header holds
    ``;``-separated pairs that a value regex would stop at.
    """

    bare: re.Pattern[str]
    cookie_to_line_end: bool = False
    #: What may follow a bare ``Bearer``. Trace text requires a token shape, so
    #: prose such as "the bearer of bad news" is not mistaken for a credential.
    bearer_value: str = r"[^\s,;\"']+"


#: A provider error message or log line: the value ends at whitespace.
TEXT_BOUNDARY: Final = ValueBoundary(bare=re.compile(r"[^\s,;\"']+"))
#: Text that may hold URLs: a query value also ends at ``&`` and ``#``, so
#: ``?api_key=SECRET&q=hello`` keeps ``&q=hello``.
URL_BOUNDARY: Final = ValueBoundary(
    bare=re.compile(r"[^\s,;&#\"']+"),
    cookie_to_line_end=True,
    bearer_value=r"(?:[\w.~+/=-]{16,}|[A-Za-z]{0,15}[\d._~+/=-][\w.~+/=-]{0,4096})",
)


def is_credential_name(key: str) -> bool:
    """True when ``key`` names a credential-like field (``api_key``, ``token``...)."""

    normalized = "".join(character for character in key.lower() if character.isalnum())
    return any(token in normalized for token in SENSITIVE_KEY_TOKENS)


def _quoted_marker(matched: str, quote: str) -> str:
    """``[REDACTED]`` in the quotes ``matched`` had: a pair, or an open quote."""

    closed = len(matched) > 1 and matched.endswith(quote)
    return f"{quote}{REDACTED}{quote}" if closed else f"{quote}{REDACTED}"


def _redact_quoted_field(
    match: re.Match[str], names_credential: Callable[[str], bool] = is_credential_name
) -> str:
    if not names_credential(match.group("key")):
        return match.group(0)
    quote = match.group("value_quote")
    if quote is None:
        return f"{match.group('prefix')}{REDACTED}"
    return f"{match.group('prefix')}{_quoted_marker(match.group('quoted_value'), quote)}"


def _bearer_re(boundary: ValueBoundary) -> re.Pattern[str]:
    return re.compile(
        r"(?i)\bbearer(?P<sep>(?:[ \t]*:[ \t]*|\s+))"
        r"(?:(?P<quoted>" + _QUOTED_VALUE_PATTERN + r")|" + boundary.bearer_value + r")"
    )


def _redact_bearer(match: re.Match[str]) -> str:
    quote = match.group("quote")
    if quote is not None:
        return f"Bearer{match.group('sep')}{_quoted_marker(match.group('quoted'), quote)}"
    return f"Bearer{match.group('sep')}{REDACTED}"


def _redact_escaped_quoted_field(
    match: re.Match[str], names_credential: Callable[[str], bool]
) -> str:
    """Redact ``\\"api_key\\": \\"secret\\"`` inside embedded JSON text."""

    if not names_credential(match.group("key")):
        return match.group(0)
    quoted = _ESCAPED_QUOTED_VALUE_RE.fullmatch(match.group("value")) is not None
    marker = f'\\"{REDACTED}\\"' if quoted else REDACTED
    return f"{match.group('prefix')}{marker}"


def _names_sensitive_field(
    value: str, match: re.Match[str], names_credential: Callable[[str], bool]
) -> bool:
    """True when the field prefix at ``match`` names a credential.

    Multi-word names (``access key:``): the prefix regex captures only the
    final word, so it is also tested joined with the word immediately before.
    """
    field = match.group(0).rstrip(":= \t\"'")
    if names_credential(field):
        return True
    window = max(0, match.start() - _WORD_BEFORE_WINDOW)
    before = _WORD_BEFORE_RE.search(value, window, match.start())
    return before is not None and names_credential(before.group(1) + field)


def _redact_scheme_value(
    value: str, prefix: str, value_match: re.Match[str], boundary: ValueBoundary
) -> tuple[str, int]:
    """Redact ``Authorization: Basic <credential>`` as one unit.

    The value names an auth scheme, so the scheme and the credential after it
    are redacted together; otherwise the gap redaction would treat the scheme
    word itself as the field's value and leave the credential behind it.
    """
    scheme = value_match.group(0)
    if scheme.lower() == "digest":
        end = _cookie_header_end(value, value_match.end())
        return f"{prefix}{scheme} {REDACTED}", end or value_match.end()
    quoted_tail = _QUOTED_AFTER_RE.match(value, value_match.end())
    if quoted_tail is not None and quoted_tail.group("quote"):
        quote = quoted_tail.group("quote")
        marker = _quoted_marker(quoted_tail.group(0).lstrip(" \t"), quote)
        return f"{prefix}{scheme} {marker}", quoted_tail.end()
    tail = boundary.bare.search(value, value_match.end())
    return f"{prefix}{scheme} {REDACTED}", tail.end() if tail else value_match.end()


def _cookie_header_end(text: str, value_start: int) -> int | None:
    """End of a bare ``Cookie:`` header value, or ``None`` when it is empty."""

    line_end = text.find("\n", value_start)
    line_end = len(text) if line_end < 0 else line_end
    return None if line_end == value_start else line_end


def _redact_field_value(
    value: str, match: re.Match[str], boundary: ValueBoundary
) -> tuple[str, int] | None:
    """The redacted ``prefix + value`` for a sensitive field and where it ends.

    ``None`` when no value follows the prefix.
    """
    prefix = match.group(0)
    field = prefix.rstrip(":= \t").lower()
    unquoted = match.start() == 0 or value[match.start() - 1] not in "'\""
    if field in {"authorization", "proxy-authorization"} and ":" in prefix and unquoted:
        end = _cookie_header_end(value, match.end())
        if end is None:
            return None
        credential = value[match.end() : end]
        scheme, separator, _ = credential.partition(" ")
        tail = credential[len(scheme) :].strip()
        quoted = _QUOTED_STRING_RE.fullmatch(tail)
        marker = REDACTED if quoted is None else _quoted_marker(tail, quoted.group("quote"))
        if separator and re.fullmatch(r"[\w-]+", scheme):
            marker = f"{scheme} {marker}"
        return f"{prefix}{marker}", end
    if boundary.cookie_to_line_end and _is_bare_cookie_header(value, match):
        end = _cookie_header_end(value, match.end())
        return None if end is None else (f"{prefix}{REDACTED}", end)
    escaped = _ESCAPED_QUOTED_VALUE_RE.match(value, match.end())
    if escaped is not None:
        # ``password=\\"my secret\\"`` in embedded JSON: the whole escaped
        # value goes, so neither the secret nor its closing delimiter leaks.
        return f'{prefix}\\"{REDACTED}\\"', escaped.end()
    quoted = _QUOTED_STRING_RE.match(value, match.end())
    if quoted is not None:
        # ``password="multi word secret"`` -- redact the whole quoted value,
        # keeping the quotes, so suffix words cannot leak.
        quote = quoted.group("quote")
        return f"{prefix}{_quoted_marker(quoted.group(0), quote)}", quoted.end()
    value_match = boundary.bare.match(value, match.end())
    if value_match is None:
        return None
    if value_match.group(0).lower() in _AUTH_SCHEME_WORDS:
        return _redact_scheme_value(value, prefix, value_match, boundary)
    return f"{prefix}{REDACTED}", value_match.end()


def _is_bare_cookie_header(value: str, match: re.Match[str]) -> bool:
    """True for an unquoted ``Cookie:`` header name, not a quoted JSON key.

    A quoted ``"Cookie":`` key belongs to a JSON object, where the value is the
    quoted string and the rest of the line must survive.
    """
    text = match.group(0)
    return (
        ":" in text and "cookie" in text.lower() and not value[: match.start()].endswith(('"', "'"))
    )


def redact_credentials(
    value: str,
    boundary: ValueBoundary = TEXT_BOUNDARY,
    gap: Callable[[str], str] = lambda text: VENDOR_TOKEN_RE.sub(REDACTED, text),
    names_credential: Callable[[str], bool] = is_credential_name,
) -> str:
    """Redact credential fields, auth-scheme credentials and known key formats.

    Covers secret-like fields (``access_token=``, ``client_secret=``,
    ``access_key=``, ``credential=``), quoted keys and values, multi-word and
    digit-prefixed names, ``Bearer``/``Basic`` schemes, vendor key formats and
    PEM private-key blocks.

    ``gap`` redacts the text *between* credential fields, where each caller
    keeps its own rule: trace masking replaces vendor key formats, while
    provider-error logging applies its own field pass.
    """

    value = PEM_BLOCK_RE.sub(REDACTED, value)
    value = _ESCAPED_QUOTED_FIELD_RE.sub(
        lambda match: _redact_escaped_quoted_field(match, names_credential), value
    )
    value = _QUOTED_FIELD_RE.sub(lambda match: _redact_quoted_field(match, names_credential), value)
    value = _bearer_re(boundary).sub(_redact_bearer, value)
    redacted: list[str] = []
    end = 0
    for match in _FIELD_PREFIX_RE.finditer(value):
        if match.start() < end:
            continue  # inside an already-redacted value
        if not _names_sensitive_field(value, match, names_credential):
            continue
        replacement = _redact_field_value(value, match, boundary)
        if replacement is None:
            continue
        field_text, field_end = replacement
        redacted.extend((gap(value[end : match.start()]), field_text))
        end = field_end
    redacted.append(gap(value[end:]))
    return "".join(redacted)


__all__ = [
    "PEM_BLOCK_RE",
    "REDACTED",
    "SENSITIVE_KEY_TOKENS",
    "TEXT_BOUNDARY",
    "URL_BOUNDARY",
    "VENDOR_TOKEN_RE",
    "ValueBoundary",
    "is_credential_name",
    "redact_credentials",
]
