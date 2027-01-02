"""The shared credential-redaction core.

These exercise :func:`redact_credentials` directly. Provider-error logging and
trace masking both sit on it, so a regression here reaches both; their own
suites cover what each adds on top.
"""

import pytest

from polyweb.infrastructure.secret_redaction import (
    REDACTED,
    TEXT_BOUNDARY,
    URL_BOUNDARY,
    is_credential_name,
    redact_credentials,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("api_key", True),
        ("x-api-key", True),
        ("access key", True),
        ("bearer_token", True),
        ("client_secret", True),
        ("private_key", True),
        ("2fa_token", True),
        ("query", False),
        ("project_id", False),
        ("location", False),
    ],
)
def test_is_credential_name_reads_punctuation_and_case_alike(name: str, expected: bool) -> None:
    assert is_credential_name(name) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Bare and quoted field values.
        ("api_key=SUPER_SECRET_123", f"api_key={REDACTED}"),
        ('password="multi word secret"', f'password="{REDACTED}"'),
        ("access_token: gho_SECRET123", f"access_token: {REDACTED}"),
        # Multi-word and digit-prefixed names.
        ("api key: SUPER_SECRET_123", f"api key: {REDACTED}"),
        ("2fa_secret=JBSWY3DPEHPK3PXP", f"2fa_secret={REDACTED}"),
        # An auth scheme carries the credential after it, so both go together.
        ("Authorization: Basic dXNlcjpwYXNz", f"Authorization: Basic {REDACTED}"),
        ("Authorization: ApiKey SECRETKEY99", f"Authorization: ApiKey {REDACTED}"),
        ('Authorization: Bearer "token with spaces"', f'Authorization: Bearer "{REDACTED}"'),
        # Token fields can themselves contain scheme-prefixed credentials.
        ("access_token=Basic dXNlcjpwYXNz", f"access_token=Basic {REDACTED}"),
        ('access_token=Bearer "token with spaces"', f'access_token=Bearer "{REDACTED}"'),
        (
            'access_token=Digest username="demo", response="SENSITIVE_VALUE"',
            f"access_token=Digest {REDACTED}",
        ),
        # Quoted keys, as embedded JSON writes them.
        ('{"api_key": "SUPER_SECRET_123"}', f'{{"api_key": "{REDACTED}"}}'),
        # A quote that never closes keeps its opening quote.
        ('password: "my secret phrase', f'password: "{REDACTED}'),
        # Names that only look like credentials are left alone.
        ("refused: the request", "refused: the request"),
        (
            "project_id=aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa",
            "project_id=aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa",
        ),
    ],
)
def test_redact_credentials_covers_field_shapes(text: str, expected: str) -> None:
    assert redact_credentials(text) == expected


def test_redact_credentials_redacts_vendor_key_formats_without_a_field_name() -> None:
    assert redact_credentials("key sk-1234567890abcdef here") == f"key {REDACTED} here"
    assert redact_credentials("AKIAIOSFODNN7EXAMPLE") == REDACTED


def test_redact_credentials_redacts_a_pem_private_key_block() -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEoQIBAAKCAQ\n-----END RSA PRIVATE KEY-----"
    assert redact_credentials(f"before {pem} after") == f"before {REDACTED} after"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Backslash-escaped quotes, as embedded JSON arrives inside a string.
        (r"{\"api_key\": \"SUPER_SECRET_123\"}", rf"{{\"api_key\": \"{REDACTED}\"}}"),
        (r"password=\"my_secret_password\"", rf"password=\"{REDACTED}\""),
    ],
)
def test_redact_credentials_handles_escaped_quotes(text: str, expected: str) -> None:
    assert redact_credentials(text) == expected


def test_url_boundary_keeps_the_query_parameters_after_a_redacted_one() -> None:
    # A query value ends at ``&``, so the parameters behind it survive.
    assert (
        redact_credentials("https://e.com/s?api_key=SECRET&q=hello&page=2", URL_BOUNDARY)
        == f"https://e.com/s?api_key={REDACTED}&q=hello&page=2"
    )


def test_text_boundary_runs_a_value_to_the_next_space() -> None:
    # A provider error message has no query string, so ``&`` is part of the value.
    assert redact_credentials("api_key=a&b c", TEXT_BOUNDARY) == f"api_key={REDACTED} c"


def test_url_boundary_requires_a_token_shape_after_a_bare_bearer() -> None:
    # Trace text carries prose, which must survive the word "bearer".
    assert redact_credentials("the bearer of bad news", URL_BOUNDARY) == "the bearer of bad news"
    assert redact_credentials("bearer abcdef1234567890xyz", URL_BOUNDARY) == f"Bearer {REDACTED}"


def test_url_boundary_runs_a_bare_cookie_header_to_the_line_end() -> None:
    """The cookie rule needs a caller whose names include cookie keys.

    ``SENSITIVE_KEY_TOKENS`` deliberately does not list ``cookie``: provider
    error logging, the long-standing caller, has never redacted a ``Cookie:``
    header, and widening it here would change that. Trace masking passes its
    own wider predicate instead, so the rule is tested through one.
    """

    def names(key: str) -> bool:
        canonical = "".join(character for character in key.lower() if character.isalnum())
        return "cookie" in canonical or is_credential_name(key)

    # A cookie header holds ``;``-separated pairs a value regex would stop at.
    assert (
        redact_credentials(
            "Cookie: a=1; b=2\nHost: example.com", URL_BOUNDARY, names_credential=names
        )
        == f"Cookie: {REDACTED}\nHost: example.com"
    )
    # A quoted key belongs to a JSON object, where the rest of the line matters.
    assert (
        redact_credentials('{"Cookie": "a=1", "q": "hello"}', URL_BOUNDARY, names_credential=names)
        == f'{{"Cookie": "{REDACTED}", "q": "hello"}}'
    )
    # Nothing after the header name is not a value.
    assert (
        redact_credentials("after Set-Cookie:", URL_BOUNDARY, names_credential=names)
        == "after Set-Cookie:"
    )


def test_redact_credentials_does_not_cross_a_line_after_a_separator() -> None:
    assert (
        redact_credentials("Set-Cookie:\nHost: example.com", TEXT_BOUNDARY)
        == "Set-Cookie:\nHost: example.com"
    )


def test_redact_credentials_redacts_a_value_past_any_length() -> None:
    assert redact_credentials("api_key=" + "A" * 5_000 + "TAIL") == f"api_key={REDACTED}"


def test_redact_credentials_stays_linear_on_many_field_prefixes() -> None:
    import time

    def elapsed(repeats: int) -> float:
        payload = "a:" * repeats
        started = time.perf_counter()
        redact_credentials(payload, URL_BOUNDARY)
        return max(time.perf_counter() - started, 1e-6)

    elapsed(12_500)  # warm the caches
    # Four times the input costs about four times as much when the multi-word
    # name search is bounded, and about sixteen when it slices the whole text.
    assert elapsed(50_000) / elapsed(12_500) < 8.0


def test_gap_redactor_runs_between_credential_fields() -> None:
    seen: list[str] = []

    def gap(text: str) -> str:
        seen.append(text)
        return text.replace("MINE", REDACTED)

    assert (
        redact_credentials("MINE api_key=x MINE", gap=gap)
        == f"{REDACTED} api_key={REDACTED} {REDACTED}"
    )
    assert seen == ["MINE ", " MINE"]
