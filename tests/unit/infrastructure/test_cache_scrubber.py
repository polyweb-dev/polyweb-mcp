"""Unit tests for deterministic PII/secret scrubber and soft-block quality gate."""

from __future__ import annotations

import pytest

from polyweb.infrastructure.cache_scrubber import (
    detect_sensitive_items,
    detect_sensitive_text,
    detect_sensitive_url,
    detect_soft_block_content,
    is_private_or_internal_host,
)


@pytest.mark.parametrize(
    ("text", "expected_prefix"),
    [
        ("Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_abcdef", "sensitive:bearer_token"),
        ("sk-proj-1234567890abcdefghijklmnop", "sensitive:openai_key"),
        ("AKIAIOSFODNN7EXAMPLE", "sensitive:aws_access_key"),
        ("ghp_1234567890abcdefghijklmnop", "sensitive:github_token"),
        ("fs_live_abcdef1234567890", "sensitive:polyweb_api_key"),
        ("contact alice@example.com for invoice", "pii:email"),
        ("ssn 123-45-6789 lookup", "pii:ssn"),
        ("card 4532 0151 1283 0366", "pii:credit_card"),
        ("query corp.internal wiki docs", "sensitive:internal_host"),
        ("check http://192.168.1.50/admin", "sensitive:private_host"),
        ("check http://10.0.0.1:8080/metrics", "sensitive:private_host"),
    ],
)
def test_detect_sensitive_text_flags_secrets_pii_and_private_hosts(
    text: str, expected_prefix: str
) -> None:
    reason = detect_sensitive_text(text)
    assert reason == expected_prefix


def test_detect_sensitive_text_allows_normal_queries_and_non_luhn_numbers() -> None:
    assert detect_sensitive_text("python 3.12 asyncio taskgroup tutorial") is None
    assert detect_sensitive_text("order reference 1234567890123456") is None
    # Non-Luhn ID before a real Luhn credit card must still catch the card via finditer.
    assert (
        detect_sensitive_text("order 1234567890123456 card 4532 0151 1283 0366")
        == "pii:credit_card"
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://user:pass@example.com/page", "sensitive:url_userinfo"),
        ("http://127.0.0.1:8080/health", "sensitive:private_host"),
        ("http://169.254.169.254/latest/meta-data", "sensitive:private_host"),
        ("https://db.corp.internal/status", "sensitive:private_host"),
        ("https://example.com/search?api_key=abcdef1234567890", "sensitive:generic_api_key"),
        ("https://example.com/users/alice%40example.com/profile", "pii:email"),
        ("https://example.com/docs#api_key%3Dabcdef1234567890", "sensitive:generic_api_key"),
        ("https://docs.python.org/3/library/asyncio.html", None),
    ],
)
def test_detect_sensitive_url(url: str, expected: str | None) -> None:
    assert detect_sensitive_url(url) == expected


def test_is_private_or_internal_host() -> None:
    assert is_private_or_internal_host("localhost") is True
    assert is_private_or_internal_host("10.1.2.3") is True
    assert is_private_or_internal_host("service.local") is True
    assert is_private_or_internal_host("8.8.8.8") is False
    assert is_private_or_internal_host("docs.qdrant.tech") is False


def test_detect_soft_block_content() -> None:
    assert detect_soft_block_content("   ") == "quality:empty_content"
    assert (
        detect_soft_block_content("Just a moment... Checking your browser on Cloudflare")
        == "quality:soft_block"
    )
    assert (
        detect_soft_block_content("Please verify you are human to continue") == "quality:soft_block"
    )
    assert (
        detect_soft_block_content("<div class='cf-turnstile'></div>", title="Challenge")
        == "quality:soft_block"
    )
    assert detect_soft_block_content("Real article body about Qdrant HNSW quantization.") is None


def test_detect_sensitive_items_allows_public_emails_but_blocks_tokens_and_private_hosts() -> None:
    assert detect_sensitive_items(["Contact press@example.org for media inquiries"]) is None
    assert (
        detect_sensitive_items(["Leaked key: AKIAIOSFODNN7EXAMPLE"]) == "sensitive:aws_access_key"
    )
    assert (
        detect_sensitive_items(["Visit http://10.0.0.5/internal-api"]) == "sensitive:private_host"
    )
    assert (
        detect_sensitive_items(["See wiki.corp.internal for details"]) == "sensitive:internal_host"
    )
    # Bracketed / placeholder URLs must never raise ValueError (HTTP 500 regression)
    assert detect_sensitive_items(["Reference [https://example.com] for docs."]) is None
    assert detect_sensitive_items(["Template https://[your-host]:8080/api endpoint"]) is None
    assert detect_sensitive_items(["Local [https://127.0.0.1] link"]) == "sensitive:private_host"
    assert (
        detect_sensitive_items(["IPv6 [http://[::1]:8080/status] check"])
        == "sensitive:private_host"
    )
    assert detect_sensitive_url("https://[your-host]:8080/api") is None
