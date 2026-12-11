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
    ("text", "expected"),
    [
        ("Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_abcdef", "sensitive:bearer_token"),
        ("sk-proj-1234567890abcdefghijklmnop", "sensitive:openai_key"),
        ("sk-1234567890abcdefghijklmnop", "sensitive:openai_key"),
        ("AKIAIOSFODNN7EXAMPLE", "sensitive:aws_access_key"),
        ("ASIAIOSFODNN7EXAMPLE", "sensitive:aws_access_key"),
        ("ghp_1234567890abcdefghijklmnop", "sensitive:github_token"),
        ("xoxb-123456789012-123456789012-abcdef", "sensitive:slack_token"),
        ("fs_live_abcdef1234567890", "sensitive:polyweb_api_key"),
        (
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV",
            "sensitive:jwt_token",
        ),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA", "sensitive:private_key_pem"),
        ("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkq", "sensitive:private_key_pem"),
        ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk", "sensitive:private_key_pem"),
        ("api_key=abcdef1234567890", "sensitive:generic_api_key"),
        ("password: 'supersecretpassword123'", "sensitive:generic_api_key"),
        ("contact alice@example.com for invoice", "pii:email"),
        ("ssn 123-45-6789 lookup", "pii:ssn"),
        ("card 4532 0151 1283 0366", "pii:credit_card"),
        ("query corp.internal wiki docs", "sensitive:internal_host"),
        ("ping nas.lan dashboard", "sensitive:internal_host"),
        ("check http://192.168.1.50/admin", "sensitive:private_host"),
        ("check http://10.0.0.1:8080/metrics", "sensitive:private_host"),
        ("fetch http://169.254.169.254/latest/meta-data", "sensitive:private_host"),
        ("visit http://localhost:3000/api", "sensitive:private_host"),
        ("ipv6 http://[::1]:8080/status", "sensitive:private_host"),
        ("creds http://user:pass@example.com/private", "sensitive:url_userinfo"),
    ],
)
def test_detect_sensitive_text_flags_secrets_pii_and_private_hosts(
    text: str, expected: str
) -> None:
    assert detect_sensitive_text(text) == expected


def test_detect_sensitive_text_allows_safe_queries_and_non_luhn_numbers() -> None:
    assert detect_sensitive_text("") is None
    assert detect_sensitive_text("python 3.12 asyncio taskgroup tutorial") is None
    assert detect_sensitive_text("order reference 1234567890123456") is None
    assert detect_sensitive_text("short number 123456789012") is None
    assert detect_sensitive_text("long number 12345678901234567890") is None
    assert (
        detect_sensitive_text("See (https://en.wikipedia.org/wiki/Python_(programming_language)).")
        is None
    )
    # Non-Luhn ID before a real Luhn credit card must still catch the card via finditer.
    assert (
        detect_sensitive_text("order 1234567890123456 card 4532 0151 1283 0366")
        == "pii:credit_card"
    )


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("[http://10.0.0.1](http://10.0.0.1)", "sensitive:private_host"),
        ("[https://192.168.1.1](https://192.168.1.1)", "sensitive:private_host"),
        ("[http://169.254.169.254](http://169.254.169.254)", "sensitive:private_host"),
        ("[http://user:pass@example.com](http://user:pass@example.com)", "sensitive:url_userinfo"),
        ("[https://example.com](http://10.0.0.1)", "sensitive:private_host"),
        ("[https://example.com](http://user:pass@example.com)", "sensitive:url_userinfo"),
        ("[http://10.0.0.1](https://example.com)", "sensitive:private_host"),
        ("[http://[::1]](http://[::1])", "sensitive:private_host"),
        ("[http://[::1]:8080](http://[::1]:8080)", "sensitive:private_host"),
        ("[http://10.0.0.1][ref]", "sensitive:private_host"),
        ("Check `http://10.0.0.1` for metrics", "sensitive:private_host"),
        ("Check (http://10.0.0.1).", "sensitive:private_host"),
        ("Local [https://127.0.0.1] link", "sensitive:private_host"),
        ("IPv6 [http://[::1]:8080/status] check", "sensitive:private_host"),
        ("[https://example.com](https://example.com)", None),
    ],
)
def test_sec06_markdown_autolinks_do_not_corrupt_host_or_userinfo_extraction(
    markdown: str, expected: str | None
) -> None:
    assert detect_sensitive_text(markdown) == expected
    assert detect_sensitive_items([markdown]) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://user:pass@example.com/page", "sensitive:url_userinfo"),
        ("https://token@example.com/page", "sensitive:url_userinfo"),
        ("https://:secret@example.com/page", "sensitive:url_userinfo"),
        ("http://127.0.0.1:8080/health", "sensitive:private_host"),
        ("http://169.254.169.254/latest/meta-data", "sensitive:private_host"),
        ("http://[fd00:ec2::254]/latest/meta-data", "sensitive:private_host"),
        ("http://100.100.100.200/latest/meta-data", "sensitive:private_host"),
        ("http://[::ffff:169.254.169.254]/latest", "sensitive:private_host"),
        ("http://metadata.goog/computeMetadata/v1/", "sensitive:private_host"),
        ("https://db.corp.internal/status", "sensitive:private_host"),
        ("https://example.com/search?api_key=abcdef1234567890", "sensitive:generic_api_key"),
        ("https://example.com/users/alice%40example.com/profile", "pii:email"),
        ("https://example.com/docs#api_key%3Dabcdef1234567890", "sensitive:generic_api_key"),
        ("https://example.com/proxy?next=http%3A%2F%2F10.0.0.1%2Fadmin", "sensitive:private_host"),
        ("https://docs.python.org/3/library/asyncio.html", None),
        ("https://[your-host]:8080/api", None),
    ],
)
def test_detect_sensitive_url(url: str, expected: str | None) -> None:
    assert detect_sensitive_url(url) == expected


@pytest.mark.parametrize(
    ("malformed_url", "expected"),
    [
        ("http://[bad?token=sk-1234567890abcdef1234567890]", "sensitive:openai_key"),
        ("http://[bad]/user@corp.com", "pii:email"),
        ("http://[bad]?api_key=sk%2D1234567890abcdef1234567890", "sensitive:openai_key"),
        ("http://[bad]?api_key%3Dabcdef1234567890", "sensitive:generic_api_key"),
        ("http://[bad]?user=alice%40corp.com", "pii:email"),
        ("http://[bad]/db.corp.internal", "sensitive:internal_host"),
        ("http://[bad]?next=http%3A%2F%2F10.0.0.1%2Fadmin", "sensitive:private_host"),
        ("http://[bad]?next=http%3A%2F%2Fuser%3Apass%40example.com", "sensitive:url_userinfo"),
        ("http://user:pass@[bad]/path", "sensitive:url_userinfo"),
        ("http://10.0.0.1](http://10.0.0.1)", "sensitive:private_host"),
        ("//[bad?token=sk-1234567890abcdef1234567890]", "sensitive:openai_key"),
    ],
)
def test_sec06_malformed_ipv6_urlsplit_error_falls_back_to_raw_and_unquoted_scan(
    malformed_url: str, expected: str
) -> None:
    assert detect_sensitive_url(malformed_url) == expected


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("[]", False),
        ("localhost", True),
        ("LOCALHOST.", True),
        ("metadata.goog", True),
        ("instance-data", True),
        ("service.local", True),
        ("db.corp.internal", True),
        ("host.home.arpa", True),
        ("10.1.2.3", True),
        ("172.16.0.1", True),
        ("192.168.1.1", True),
        ("127.0.0.1", True),
        ("169.254.169.254", True),
        ("100.64.0.1", True),
        ("100.100.100.200", True),
        ("0.0.0.0", True),
        ("224.0.0.1", True),
        ("::1", True),
        ("[::1]", True),
        ("fe80::1", True),
        ("fd00:ec2::254", True),
        ("::ffff:127.0.0.1", True),
        ("ff02::1", True),
        ("8.8.8.8", False),
        ("2606:4700:4700::1111", False),
        ("docs.qdrant.tech", False),
    ],
)
def test_is_private_or_internal_host(host: str | None, expected: bool) -> None:
    assert is_private_or_internal_host(host) is expected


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
    assert (
        detect_soft_block_content("Loading...", title="Attention Required! | Cloudflare")
        == "quality:soft_block"
    )
    assert detect_soft_block_content("Real article body about Qdrant HNSW quantization.") is None


def test_detect_sensitive_items_allows_public_emails_but_blocks_secrets_and_private_urls() -> None:
    assert detect_sensitive_items(["Contact press@example.org for media inquiries"]) is None
    assert (
        detect_sensitive_items(["Leaked key: AKIAIOSFODNN7EXAMPLE"]) == "sensitive:aws_access_key"
    )
    assert (
        detect_sensitive_items(["Key:\n-----BEGIN PRIVATE KEY-----\nabc"])
        == "sensitive:private_key_pem"
    )
    assert (
        detect_sensitive_items(["Visit http://10.0.0.5/internal-api"]) == "sensitive:private_host"
    )
    assert (
        detect_sensitive_items(["See wiki.corp.internal for details"]) == "sensitive:internal_host"
    )
    assert detect_sensitive_items(["See http://user:pass@[bad]/path"]) == "sensitive:url_userinfo"
    assert detect_sensitive_items(["Reference [https://example.com] for docs."]) is None
    assert detect_sensitive_items(["Template https://[your-host]:8080/api endpoint"]) is None
