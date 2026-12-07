"""Exact browser origin parsing shared by settings and the browser auth guard.

Settings validate the operator origin allowlist with these helpers, and
``polyweb.infrastructure.browser_auth`` re-exports them for the request-time
Origin check, so both apply one definition of a valid origin.
"""

import ipaddress
from urllib.parse import urlsplit

_LOOPBACK_NAMES = frozenset({"localhost"})


def is_loopback_host(host: str | None) -> bool:
    """Return whether a host name or numeric address names the local machine."""

    if not host:
        return False
    normalized = host.strip().strip("[]").lower()
    if normalized in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def normalize_origin(value: str) -> str | None:
    """Return the exact origin form of ``value``, or ``None`` when it is invalid.

    A valid origin has a scheme, a host, and an optional port. It has no
    userinfo, path, query, fragment, or wildcard. HTTPS is mandatory outside
    loopback development, where a numeric host must be a real loopback address.
    """

    text = value.strip()
    if not text or len(text) > 255 or "*" in text:
        return None
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.query or parsed.fragment:
        return None
    if parsed.path not in {"", "/"}:
        return None
    host = parsed.hostname
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme == "http" and not is_loopback_host(host):
        return None
    authority_host = f"[{host}]" if ":" in host else host
    authority = authority_host if port is None else f"{authority_host}:{port}"
    return f"{parsed.scheme}://{authority}"


__all__ = ["is_loopback_host", "normalize_origin"]
