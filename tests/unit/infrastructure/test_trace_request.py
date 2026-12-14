"""Unit tests for the masked full request a trace shows for debugging."""

from __future__ import annotations

import json

import pytest

from polyweb.infrastructure.trace_request import mask_text, mask_value, masked_request_json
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
        ("Bearer abc.def and api_key=s3cr3t", "[REDACTED] and api_key=[REDACTED]"),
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
