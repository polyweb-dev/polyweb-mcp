"""Unit tests for the masked full request a trace shows for debugging."""

from __future__ import annotations

import json
import time
import uuid

import pytest

from polyweb.infrastructure.trace_request import (
    MAX_REQUEST_JSON_CHARS,
    mask_text,
    mask_value,
    masked_options_json,
    masked_request_json,
)
from polyweb.models.contracts import FetchRequest, SearchRequest


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("mail bob.smith+x@example.co.uk now", "mail [EMAIL] now"),
        ("card 4111 1111 1111 1111 ok", "card [CARD] ok"),
        ("card 4111-1111-1111-1112 fails Luhn", "card 4111-1111-1111-1112 fails Luhn"),
        ("call +1 (415) 555-0100 today", "call [PHONE] today"),
        ("call 415-555-0100 today", "call [PHONE] today"),
        ("host 192.168.10.4 and ::1", "host [IP] and [IP]"),
        ("v6 fe80::1ff:fe23:4567:890a", "v6 [IP]"),
        # The scheme word stays: it tells an operator which credential was
        # sent, and only the credential itself is secret.
        ("Bearer abc.def and api_key=s3cr3t", "Bearer [REDACTED] and api_key=[REDACTED]"),
        ("key pw_abcdefgh123 and sk-abcdefghijkl", "key [REDACTED] and [REDACTED]"),
    ],
)
def test_mask_text_masks_secrets_and_personal_data(text: str, expected: str) -> None:
    assert mask_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "released 2024-01-15 at 12:30:45",
        "population 1000000000 in 2024",
        "version 1.2.3.4567 of rust 1.80",
        "999.1.1.1 is not an address",
    ],
)
def test_mask_text_leaves_ordinary_numbers_alone(text: str) -> None:
    assert mask_text(text) == text


def test_mask_value_keeps_credential_keys_with_a_redacted_value() -> None:
    masked = mask_value(
        {"headers": {"Authorization": "x"}, "nested": [{"api_key": "k", "q": "a@b.io"}], "n": 3}
    )
    assert masked == {
        "headers": "[REDACTED]",
        "nested": [{"api_key": "[REDACTED]", "q": "[EMAIL]"}],
        "n": 3,
    }


def test_masked_request_json_records_every_field_including_defaults() -> None:
    request = SearchRequest(
        project_id="00000000-0000-4000-8000-000000000001",
        query="who emailed ada@example.com",
        provider_options={"firecrawl": {"scrape_options": {"headers": {"Cookie": "sid=1"}}}},
    )
    body = json.loads(masked_request_json(request))
    assert (
        body["project_id"] == "00000000-0000-4000-8000-000000000001"
        and body["query"] == "who emailed [EMAIL]"
    )
    assert body["limit"] == request.limit and body["routing"]["mode"] == "auto"
    assert body["provider_options"]["firecrawl"]["scrape_options"]["headers"] == "[REDACTED]"


def test_masked_request_json_masks_a_fetch_url() -> None:
    body = json.loads(
        masked_request_json(FetchRequest(url="https://10.0.0.7/u?mail=ada@example.com"))
    )
    assert body["url"] == "https://[IP]/u?mail=[EMAIL]"


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("https://admin:SuperSecret123@localhost:8080/x", "SuperSecret123"),
        ("https://example.com/cb?access_token=gho_SECRET123&state=ok", "gho_SECRET123"),
        (
            "https://example.com/cb?client_secret=CLIENT_SEC_999&x_api_key=XKEY_888",
            "CLIENT_SEC_999",
        ),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("api_key: supersecret123", "supersecret123"),
        ("Cookie: session=abc123secret", "abc123secret"),
        ("key fs_live_abcdef123456_SecretValueHere1234567890", "SecretValueHere"),
        ("key tvly-dev-SecretKey1234567890", "SecretKey1234567890"),
    ],
)
def test_mask_text_redacts_url_userinfo_compound_keys_headers_and_vendor_tokens(
    text: str, secret: str
) -> None:
    masked = mask_text(text)
    assert secret not in masked


def test_mask_text_preserves_trailing_query_params_after_redacted_secret() -> None:
    masked = mask_text("https://example.com/search?api_key=SECRET123&q=hello&page=2")
    assert "SECRET123" not in masked
    assert "q=hello" in masked
    assert "page=2" in masked


@pytest.mark.parametrize(
    "text",
    [
        "b1bf827b-4686-4908-8025-f05f75a00769",
        "years 2020 2021 2022",
        "https://example.com/posts/2024-01-15-01",
        "the bearer of bad news",
    ],
)
def test_mask_text_preserves_uuidv4_and_ordinary_prose_and_urls(text: str) -> None:
    assert mask_text(text) == text


def test_mask_text_email_regex_avoids_quadratic_redos() -> None:
    payload = "a" * 10_000
    started = time.perf_counter()
    assert mask_text(payload) == payload
    elapsed = time.perf_counter() - started
    assert elapsed < 0.1, f"mask_text took {elapsed:.2f}s on 10 KB input (quadratic ReDoS)"


def test_masked_request_json_caps_oversized_payloads() -> None:
    request = SearchRequest(
        query="polyweb",
        domains=[f"site-{index}.example.com" for index in range(3000)],
    )
    encoded = masked_request_json(request)
    assert len(encoded) <= 32_768


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://alice:s3cr3t!pass@example.com/path", "https://[REDACTED]@example.com/path"),
        ("SSN 123-45-6789", "SSN [SSN]"),
        ("max_tokens=500", "max_tokens=500"),
        ("Cookie: a=1; b=secret2", "Cookie: [REDACTED]"),
        ('password="multi word secret" ok', 'password="[REDACTED]" ok'),
        ("refresh_token=abc&user_password=x", "refresh_token=[REDACTED]&user_password=[REDACTED]"),
        ("keys AKIAABCDEFGHIJKLMNOP ghp_" + "a" * 24, "keys [REDACTED] [REDACTED]"),
    ],
)
def test_mask_text_review_round_cases(text: str, expected: str) -> None:
    assert mask_text(text) == expected


def _growth(unit: str, small: int, large: int) -> float:
    """How much masking slows down when the input grows by ``large / small``.

    Wall-clock budgets fail on a slow or loaded CI machine while still passing
    a quadratic implementation on a fast one, so these tests measure *growth*
    instead: linear masking grows with the ratio of the sizes, quadratic with
    its square.
    """

    def elapsed(repeats: int) -> float:
        payload = unit * repeats
        started = time.perf_counter()
        mask_text(payload)
        return max(time.perf_counter() - started, 1e-6)

    # Warm the pattern caches so the first call does not carry their cost.
    mask_text(unit * small)
    return elapsed(large) / elapsed(small)


@pytest.mark.parametrize("unit", ["a@", "1 ", "a:", "+1 "])
def test_mask_text_is_linear_on_adversarial_input(unit: str) -> None:
    # Four times the input costs about four times as much when masking is
    # linear, and about sixteen when it is not. The bound sits between them.
    assert _growth(unit, 12_500, 50_000) < 8.0


def test_mask_text_leaves_every_uuid_alone() -> None:
    values = [str(uuid.uuid4()) for _ in range(2_000)]
    assert [mask_text(value) for value in values] == values


def test_mask_value_masks_keys_tuples_and_non_finite_numbers() -> None:
    masked = mask_value({"ada@example.com": (1.5, float("nan")), "total_max_tokens": 9})
    assert masked == {"[EMAIL]": [1.5, "nan"], "total_max_tokens": 9}


def test_masked_request_json_cuts_long_lists_and_stays_valid_json() -> None:
    request = SearchRequest(query="polyweb", domains=[f"s{i}.example.com" for i in range(3000)])
    body = json.loads(masked_request_json(request))
    assert body["domains"][-1] == "[2900 more items]" and len(body["domains"]) == 101


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"api_key": "SUPER_SECRET_123"}', '{"api_key": "[REDACTED]"}'),
        ('{"Authorization": "Basic dXNlcjpwYXNz"}', '{"Authorization": "[REDACTED]"}'),
        ("{'x-api-key': 'XKEY_SECRET'}", "{'x-api-key': '[REDACTED]'}"),
        ("https://user:p@ss@localhost:8080/path", "https://[REDACTED]@localhost:8080/path"),
        ("https://" + "u" * 400 + ":pw@h/x", "https://[REDACTED]@h/x"),
        ("?cookie=abc&q=hello", "?cookie=[REDACTED]&q=hello"),
        ("Authorization: ApiKey SECRETKEY99", "Authorization: ApiKey [REDACTED]"),
        ("key FC-ABCDEF0123456789ABCDEF01", "key [REDACTED]"),
        ("auth_tokens=a1 refresh_tokens=b2", "auth_tokens=[REDACTED] refresh_tokens=[REDACTED]"),
        ("max_output_tokens=500", "max_output_tokens=500"),
    ],
)
def test_mask_text_review_round_two_cases(text: str, expected: str) -> None:
    assert mask_text(text) == expected


@pytest.mark.parametrize(
    "secret",
    ["sk-1234567890abcdef", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk"],
)
def test_mask_value_masks_before_cutting_a_long_string(secret: str) -> None:
    cut = mask_value("a" * 2_037 + " " + secret, (2_048, 100))
    assert isinstance(cut, str) and secret[:6] not in cut


def test_masked_options_json_stays_valid_json_and_redacts_escaped_values() -> None:
    body = json.loads(
        masked_options_json(
            {"location": "Cookie: sid=1", "note": 'password="multi word secret" ok', "n": 1}
        )
    )
    assert body == {"location": "Cookie: [REDACTED]", "note": 'password="[REDACTED]" ok', "n": 1}


# Review round 3: a ``Cookie:`` header name with nothing after it must not crash.
@pytest.mark.parametrize(
    "text",
    [
        "what does a browser put after Set-Cookie:",
        "Cookie:",
        "Set-Cookie:   ",
        '{"Cookie":',
    ],
)
def test_mask_text_does_not_crash_on_a_trailing_cookie_header_name(text: str) -> None:
    assert isinstance(mask_text(text), str)


def test_masked_request_json_records_a_query_ending_in_a_cookie_header_name() -> None:
    request = SearchRequest(
        project_id=uuid.uuid4(), query="what does a browser put after Set-Cookie:"
    )
    body = json.loads(masked_request_json(request))
    assert body["query"].startswith("what does a browser put after Set-Cookie:")


def test_masked_options_json_handles_an_option_ending_in_a_cookie_header_name() -> None:
    options = json.loads(masked_options_json({"location": "Cookie:"}))
    assert options["location"].startswith("Cookie:")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("what does a browser put after Set-Cookie:", "what does a browser put after Set-Cookie:"),
        ('password: "my secret phrase', 'password: "[REDACTED]'),
        ('api_key = "unterminated secret value', 'api_key = "[REDACTED]'),
        ('{"Cookie": "a=1", "q": "hello"}', '{"Cookie": "[REDACTED]", "q": "hello"}'),
    ],
)
def test_mask_text_review_round_three_cases(text: str, expected: str) -> None:
    assert mask_text(text) == expected


def test_mask_value_does_not_split_a_marker_at_the_cut() -> None:
    cut = mask_value("a" * 2_043 + " sk-1234567890abcdef", (2_048, 100))
    assert isinstance(cut, str) and "[REDAC" not in cut and cut.endswith("…[10 more characters]")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Percent-encoding hides both credentials and personal data from a raw
        # text scan, so each query parameter is also read decoded.
        ("https://e.com/u?mail=ada%40example.com", "https://e.com/u?mail=[REDACTED]"),
        (
            "https://e.com/l?next=https%3A%2F%2Fa%3ASuperSecret123%40int.corp%2Fp",
            "https://e.com/l?next=[REDACTED]",
        ),
        ("https://e.com/s?q=api_key%3DSUPER_SECRET_123", "https://e.com/s?q=[REDACTED]"),
        ("https://e.com/c?auth=Bearer%20myOpaqueSecretToken1", "https://e.com/c?auth=[REDACTED]"),
        ("https://e.com/c?q=Bearer+myOpaqueSecretToken12345", "https://e.com/c?q=[REDACTED]"),
        ("https://e.com/u?phone=%2B1-415-555-0100", "https://e.com/u?phone=[REDACTED]"),
        ("https://e.com/u?card=4111%201111%201111%201111", "https://e.com/u?card=[REDACTED]"),
        # Presigned cloud URLs carry the credential in a signature parameter,
        # which reads as neither a credential name nor a secret shape.
        (
            "https://a.blob.core.windows.net/c/b?sv=1&sig=aBcD1",
            "https://a.blob.core.windows.net/c/b?sv=1&sig=[REDACTED]",
        ),
        (
            "https://storage.googleapis.com/b/o?GoogleAccessId=svc&Signature=SIG1",
            "https://storage.googleapis.com/b/o?GoogleAccessId=[REDACTED]&Signature=[REDACTED]",
        ),
        (
            "https://s3.amazonaws.com/b/k?X-Amz-Signature=abc&X-Amz-Date=20240101",
            "https://s3.amazonaws.com/b/k?X-Amz-Signature=[REDACTED]&X-Amz-Date=20240101",
        ),
    ],
)
def test_mask_text_masks_url_encoded_and_presigned_credentials(text: str, expected: str) -> None:
    assert mask_text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Embedded JSON arrives inside a query or a provider option with every
        # quote backslash-escaped.
        (r"{\"api_key\": \"SUPER_SECRET_123\"}", r"{\"api_key\": \"[REDACTED]\"}"),
        (r"password=\"my_secret_password\"", r"password=\"[REDACTED]\""),
        (r"{\"Authorization\": \"Basic dXNlcjpwYXNz\"}", r"{\"Authorization\": \"[REDACTED]\"}"),
        (r"{\"x-api-key\": \"XKEY_SECRET\"}", r"{\"x-api-key\": \"[REDACTED]\"}"),
        # Multi-word and digit-prefixed names.
        ("api key: SUPER_SECRET_123", "api key: [REDACTED]"),
        ("secret key: SUPER_SECRET_123", "secret key: [REDACTED]"),
        ("2fa_token=987654", "2fa_token=[REDACTED]"),
        ("2fa_secret=JBSWY3DPEHPK3PXP", "2fa_secret=[REDACTED]"),
        # A quoted token after an auth scheme.
        ('Authorization: Bearer "my_secret_token_12345"', 'Authorization: Bearer "[REDACTED]"'),
        ('Bearer "my_secret_token_12345"', 'Bearer "[REDACTED]"'),
    ],
)
def test_mask_text_review_round_four_cases(text: str, expected: str) -> None:
    assert mask_text(text) == expected


def test_mask_text_redacts_a_pem_private_key_block() -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEoQIBAAKCAQ\n-----END RSA PRIVATE KEY-----"
    assert mask_text(f"key: {pem} rest") == "key: [REDACTED] rest"


def test_mask_text_redacts_a_secret_longer_than_the_old_regex_bound() -> None:
    masked = mask_text("api_key=" + "A" * 4_100 + "TAIL_SECRET_LEAK")
    assert masked == "api_key=[REDACTED]"


def test_mask_text_keeps_a_neighbouring_json_field_out_of_url_userinfo() -> None:
    text = '{"url":"https://example.com","email":"ada@example.com"}'
    assert mask_text(text) == '{"url":"https://example.com","email":"[EMAIL]"}'


def test_mask_text_does_not_cross_a_line_after_a_header_name() -> None:
    assert mask_text("Set-Cookie:\nHost: example.com") == "Set-Cookie:\nHost: example.com"


def test_mask_text_is_linear_on_repeated_field_prefixes() -> None:
    # Thousands of ``name:`` prefixes once cost 35s for 25_000 of them, because
    # the multi-word name check sliced the whole text for every one. That is
    # quadratic, so growth -- not wall-clock -- is what pins the fix.
    assert _growth("a:", 12_500, 50_000) < 8.0


def test_masked_options_json_masks_personal_data_not_only_credentials() -> None:
    options = json.loads(masked_options_json({"location": "ada@example.com, +1 415 555 0100"}))
    assert options["location"] == "[EMAIL], [PHONE]"


def test_masked_options_json_caps_oversized_options() -> None:
    encoded = masked_options_json(
        {"domains": [f"host-{index}.example.com" for index in range(3_000)]}
    )
    assert len(encoded) <= MAX_REQUEST_JSON_CHARS
    assert json.loads(encoded)["domains"][-1].endswith("more items]")


def test_mask_value_stops_at_a_depth_limit_instead_of_recursing() -> None:
    deep: object = "leaf"
    for _ in range(200):
        deep = {"next": deep}
    assert "[nested too deeply]" in json.dumps(mask_value(deep))


def test_mask_value_masks_bytes_as_text() -> None:
    assert mask_value(b"api_key=SUPER_SECRET_123") == "api_key=[REDACTED]"
