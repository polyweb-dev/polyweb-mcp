"""Unit tests for deterministic PII/secret scrubber and soft-block quality gate."""

from __future__ import annotations

import time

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
        ("Bearer dGVzdHRva2VuMTI=", "sensitive:bearer_token"),
        ("Bearer abcdefghijklmn==", "sensitive:bearer_token"),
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
        ("connect to api.localhost", "sensitive:internal_host"),
        ("connect to app.home.arpa", "sensitive:internal_host"),
        ("check http://192.168.1.50/admin", "sensitive:private_host"),
        ("check http://10.0.0.1:8080/metrics", "sensitive:private_host"),
        ("fetch http://169.254.169.254/latest/meta-data", "sensitive:private_host"),
        ("visit http://localhost:3000/api", "sensitive:private_host"),
        ("ipv6 http://[::1]:8080/status", "sensitive:private_host"),
        ("zone http://[fe80::1%25en0%25extra]/status", "sensitive:private_host"),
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
    assert detect_sensitive_text("See api.localhost.example.com for docs") is None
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
        ("**http://10.0.0.1**", "sensitive:private_host"),
        ("_http://10.0.0.1_", "sensitive:private_host"),
        ("~http://10.0.0.1~", "sensitive:private_host"),
        ("|http://10.0.0.1|", "sensitive:private_host"),
        ("|http://10.0.0.1|next|", "sensitive:private_host"),
        ("{http://10.0.0.1}", "sensitive:private_host"),
        ("https://example.com/a_b~c", None),
        ("https://example.com/users/{id}", None),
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
        ("http://0177.0.0.1/admin", "sensitive:private_host"),
        ("http://2130706433/admin", "sensitive:private_host"),
        ("http://0x7f000001/admin", "sensitive:private_host"),
        ("http://127.1/admin", "sensitive:private_host"),
        ("http://169.254\u3002169.254/latest/meta-data", "sensitive:private_host"),
        ("http://localhost\u3002/api", "sensitive:private_host"),
        ("http://db\u3002internal/status", "sensitive:private_host"),
        ("http://[64:ff9b::169.254.169.254]/latest", "sensitive:private_host"),
        ("http://[64:ff9b:1::169.254.169.254]/latest", "sensitive:private_host"),
        ("http://[::ffff:0:10.0.0.1]/admin", "sensitive:private_host"),
        ("http://[2001:0:4136:e378:8000:63bf:5601:5601]/latest", "sensitive:private_host"),
        ("http://[fe80::1%25en0%25extra]/", "sensitive:private_host"),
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
        (".", False),
        ("localhost", True),
        ("LOCALHOST.", True),
        ("localhost\u3002", True),
        ("db\u3002internal", True),
        ("db\u3002\u3002internal", True),
        ("münchen.de", False),
        ("metadata.goog", True),
        ("instance-data", True),
        ("service.local", True),
        ("db.corp.internal", True),
        ("host.home.arpa", True),
        ("10.1.2.3", True),
        ("172.16.0.1", True),
        ("192.168.1.1", True),
        ("127.0.0.1", True),
        ("0177.0.0.1", True),
        ("2130706433", True),
        ("0x7f000001", True),
        ("0x7f.0.0.1", True),
        ("127.1", True),
        ("0", True),
        ("0.1.2.3", True),
        ("169.254.169.254", True),
        ("169.254\u3002169.254", True),
        ("100.64.0.1", True),
        ("100.100.100.200", True),
        ("0.0.0.0", True),
        ("255.255.255.255", True),
        ("224.0.0.1", True),
        ("::1", True),
        ("[::1]", True),
        ("fe80::1", True),
        ("[fe80::1%25en0%25extra]", True),
        ("fd00:ec2::254", True),
        ("::ffff:127.0.0.1", True),
        ("[64:ff9b::169.254.169.254]", True),
        ("[64:ff9b:1::169.254.169.254]", True),
        ("[::ffff:0:10.0.0.1]", True),
        ("::10.0.0.1", True),
        ("2001:0:4136:e378:8000:63bf:5601:5601", True),
        ("2001:0:a9fe:a9fe:8000:63bf:f7f7:f7f7", True),
        ("2002:0a00:0001::1", True),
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
    assert (
        detect_soft_block_content("Access Denied\nRay ID 123\nError 1020") == "quality:soft_block"
    )
    assert (
        detect_soft_block_content("Automated requests detected; solve CAPTCHA")
        == "quality:soft_block"
    )
    assert (
        detect_soft_block_content("DataDome protection triggered\nComplete captcha")
        == "quality:soft_block"
    )
    assert detect_soft_block_content("Blocked by PerimeterX security") == "quality:soft_block"
    assert detect_soft_block_content("Just a moment while loading articles.") is None
    assert detect_soft_block_content("Real article body about Qdrant HNSW quantization.") is None


@pytest.mark.parametrize(
    ("label", "fn"),
    [
        ("inline_host_and_email_dots_20kb", lambda: detect_sensitive_text("a" + ".a" * 10_000)),
        ("inline_host_and_email_dots_50kb", lambda: detect_sensitive_text("a" + ".a" * 25_000)),
        ("email_at_dots_50kb", lambda: detect_sensitive_text("a@" + "a." * 25_000 + "!")),
        (
            "url_unbalanced_parens_50kb",
            lambda: detect_sensitive_text("http://e.com/" + ")" * 50_000),
        ),
        (
            "url_unbalanced_brackets_50kb",
            lambda: detect_sensitive_text("http://e.com/" + "]" * 50_000),
        ),
        (
            "url_alternating_punct_50kb",
            lambda: detect_sensitive_text("http://e.com/" + ")." * 25_000),
        ),
        (
            "soft_block_just_a_moment_title_49kb",
            lambda: detect_soft_block_content("hello", title="just a moment " * 3_500),
        ),
        (
            "soft_block_datadome_title_50kb",
            lambda: detect_soft_block_content("hello", title="datadome " * 5_500),
        ),
    ],
)
def test_scrubber_adversarial_payloads_complete_in_linear_time(label: str, fn) -> None:
    started = time.perf_counter()
    result = fn()
    elapsed = time.perf_counter() - started
    assert result is None
    assert elapsed < 0.5, f"{label} took {elapsed:.3f}s (expected < 0.5s)"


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


@pytest.mark.parametrize(
    "url",
    [
        "https://bsky.app/profile/synth.bsky.social/post/9900000000000001018",
        "https://fb.com/photo/?fbid=9900000000003030&set=a.9900000000003030",
        "https://www.facebook.com/ads/library/?id=9900000000003030",
        "https://www.facebook.com/permalink.php?story_fbid=9900000000003030&id=9900000000003030",
        "https://m.facebook.com/photo/?fbid=9900000000003030&set=a.9900000000003030",
        "https://mbasic.facebook.com/photo/?fbid=9900000000003030&set=vb.9900000000003030",
        "https://www.instagram.com/explore/locations/9900000000003030/",
        "https://www.linkedin.com/posts/synth_launch-activity-9900000000000001018-AbCd",
        "https://www.linkedin.com/feed/update/urn:li:activity:9900000000000001018/",
        "https://www.linkedin.com/feed/update/urn%3Ali%3Aactivity%3A9900000000000001018/",
        "https://www.linkedin.com/feed/update/urn:li:ugcPost:9900000000000001018/",
        "https://www.linkedin.com/feed/update/urn:li:share:9900000000000001018/",
        "https://www.linkedin.com/posts/acme_tax-credit-activity-9900000000000001018-AbCd",
        "https://pin.it/990000000000005050",
        "https://www.pinterest.com/pin/990000000000005050/",
        "https://www.reddit.com/r/python/comments/9900000000003030/title/",
        "https://www.threads.com/@synth/post/9900000000000001018",
        "https://www.threads.net/@synth/post/9900000000000001018",
        "https://www.tiktok.com/@synth/video/9900000000000002024",
        "https://www.tiktok.com/music/Synth-Track-9900000000000002024",
        "https://library.tiktok.com/ads/detail/?ad_id=9900000000000002024",
        "https://shop.tiktok.com/product/9900000000000002024",
        "https://truthsocial.com/@synth/posts/990000000000004046",
        "https://twitter.com/synth/status/9900000000000001018",
        "https://x.com/synth/status/9900000000000001018",
        "https://x.com./synth/status/9900000000000001018?q=hello%20world",
        "https://x.com:443/synth/---/9900000000000001018",
        "http://x.com:80/synth/status/9900000000000001018",
        "https://youtu.be/9900000000003030",
        "https://www.youtube.com/watch?v=9900000000003030",
    ],
)
def test_detect_sensitive_url_allows_luhn_passing_platform_entity_ids(url: str) -> None:
    assert detect_sensitive_url(url) is None


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://shop.example.com/pay?card=4532015112830366", "pii:credit_card"),
        ("https://shop.example.com/pay?id=4532015112830366", "pii:credit_card"),
        ("https://shop.example.com/checkout?id=4532015112830366", "pii:credit_card"),
        ("https://shop.example.com/orders/4532015112830366", "pii:credit_card"),
        ("https://shop.example.com/payments/4111111111111111", "pii:credit_card"),
        ("https://shop.example.com/creditcard/4111111111111111", "pii:credit_card"),
        ("https://shop.example.com/card/number/4111111111111111", "pii:credit_card"),
        ("https://shop.example.com/checkout/confirm/4111111111111111", "pii:credit_card"),
        ("https://shop.example.com/card-4111111111111111", "pii:credit_card"),
        ("https://shop.example.com/x/cc-4111111111111111", "pii:credit_card"),
        ("https://shop.example.com/search?q=4532-0151-1283-0366", "pii:credit_card"),
        ("https://shop.example.com/item?id=4532-0151-1283-0366", "pii:credit_card"),
        ("https://shop.example.com/card/4532015112830366", "pii:credit_card"),
        ("https://shop.example.com/checkout/4532015112830366", "pii:credit_card"),
        ("https://shop.example.com/docs#4532015112830366", "pii:credit_card"),
        ("https://x.com/card-4111111111111111", "pii:credit_card"),
        ("https://x.com/pay-4111111111111111", "pii:credit_card"),
        ("https://x.com/order-4111111111111111", "pii:credit_card"),
        ("https://x.com/credit-4111111111111111", "pii:credit_card"),
        ("https://x.com/card-number/4111111111111111", "pii:credit_card"),
        ("https://x.com/my-card-4111111111111111", "pii:credit_card"),
        ("https://www.facebook.com/photo/?set=cc.4111111111111111", "pii:credit_card"),
        ("https://www.facebook.com/checkout/confirm/4111111111111111", "pii:credit_card"),
        ("https://www.tiktok.com/pay?id=4532015112830366", "pii:credit_card"),
        # Embedded PANs inside entity-shaped slugs
        (
            "https://www.linkedin.com/posts/foo-4111111111111111-activity-1000000000000",
            "pii:credit_card",
        ),
        (
            "https://www.linkedin.com/posts/foo:4111111111111111-activity-1000000000000",
            "pii:credit_card",
        ),
        (
            "https://www.linkedin.com/posts/foo-activity-1000000000000-4111111111111111",
            "pii:credit_card",
        ),
        (
            "https://www.linkedin.com/posts/foo-4111-1111-1111-1111-activity-1000000000000-AbCd",
            "pii:credit_card",
        ),
        ("https://x.com/foo-4111111111111111-4532015112830366", "pii:credit_card"),
        ("https://x.com/foo-411-1111111111111", "pii:credit_card"),
        # Payment subdomains, percent-encoded/malformed hosts, and authority smuggling (B1)
        ("https://pay.facebook.com/?id=4111111111111111", "pii:credit_card"),
        ("https://billing.x.com/4111111111111111", "pii:credit_card"),
        ("https://checkout.tiktok.com/?id=4111111111111111", "pii:credit_card"),
        ("https://payments.linkedin.com/posts/foo-4111111111111111", "pii:credit_card"),
        ("https://my-wallet.reddit.com/4111111111111111", "pii:credit_card"),
        ("https://api-invoice.youtube.com/?id=4111111111111111", "pii:credit_card"),
        ("https://p%61y.x.com/4111111111111111", "pii:credit_card"),
        ("https://ch%65ckout.tiktok.com/?id=4111111111111111", "pii:credit_card"),
        ("https://b%69lling.x.com/4111111111111111", "pii:credit_card"),
        ("https://evil.com\\.x.com/4111111111111111", "pii:credit_card"),
        ("https://evil.com%2f.x.com/4111111111111111", "pii:credit_card"),
        ("https://x.com../status/4111111111111111", "pii:credit_card"),
        # Path delimiters, matrix/dot traversal, fullwidth tokens, and raw-vs-decoded paths (B3/N3)
        ("https://x.com/checkout.php?id=4111111111111111", "pii:credit_card"),
        ("https://x.com/payment.html/4111111111111111", "pii:credit_card"),
        ("https://x.com/card.foo-4111111111111111", "pii:credit_card"),
        ("https://x.com/my%20card/4111111111111111", "pii:credit_card"),
        ("https://x.com/..%2Fcheckout/4111111111111111", "pii:credit_card"),
        ("https://x.com/foo%2Fpay/4111111111111111", "pii:credit_card"),
        ("https://x.com/../4111111111111111", "pii:credit_card"),
        ("https://x.com/..;foo/status/4111111111111111", "pii:credit_card"),
        ("https://x.com/\uff50\uff41\uff59/4111111111111111", "pii:credit_card"),
        ("https://x.com/foo-4111-1111-1111-1111%5f-1000000000000", "pii:credit_card"),
        (
            "https://www.linkedin.com/posts/foo-4111-1111-1111-1111%5f-activity-1000000000000-AbCd",
            "pii:credit_card",
        ),
        ("https://x.com/status/4111111111111111%30", "pii:credit_card"),
        (
            "https://www.linkedin.com/feed/update/urn:li:activity:4111111111111111%30",
            "pii:credit_card",
        ),
        # Non-HTTP(S) schemes and mismatched/non-standard/invalid ports (N1)
        ("https://x.com:99999/status/4111111111111111", "pii:credit_card"),
        ("https://x.com:8443/status/4111111111111111", "pii:credit_card"),
        ("http://x.com:443/status/4111111111111111", "pii:credit_card"),
        ("https://x.com:80/status/4111111111111111", "pii:credit_card"),
        ("ftp://x.com/status/4111111111111111", "pii:credit_card"),
        ("javascript://x.com/4111111111111111", "pii:credit_card"),
        # Facebook-only ?set=, raw-vs-decoded query PANs, and fullwidth digits (B2/N2)
        ("https://reddit.com/?set=a.4111111111111111", "pii:credit_card"),
        ("https://pay.facebook.com/photo/?set=a.4111111111111111", "pii:credit_card"),
        ("https://x.com/?4111111111111111=1", "pii:credit_card"),
        ("https://x.com/?card=4111111111111111%61", "pii:credit_card"),
        ("https://x.com/?foo=4111-1111-1111-1111%5f", "pii:credit_card"),
        ("https://x.com/?card=4111111111111111%30", "pii:credit_card"),
        ("https://x.com/?4111111111111111%61=1", "pii:credit_card"),
        ("https://www.facebook.com/?set=a.4111111111111111%30", "pii:credit_card"),
        ("https://x.com/?id=4111111111111111%30", "pii:credit_card"),
        ("https://x.com/?id=1;card=4111111111111111%61", "pii:credit_card"),
        (
            "https://www.facebook.com/?set=a.\uff14\uff11\uff11\uff11\uff11\uff11\uff11\uff11"
            "\uff11\uff11\uff11\uff11\uff11\uff11\uff11\uff11",
            "pii:credit_card",
        ),
        (
            "https://x.com/synth/status/9900000000000001018?api_key=sk-1234567890abcdef1234567890",
            "sensitive:openai_key",
        ),
        ("https://x.com/synth/status/9900000000000001018?email=a@corp.com", "pii:email"),
        ("http://127.0.0.1/status/9900000000000001018", "sensitive:private_host"),
    ],
)
def test_detect_sensitive_url_still_flags_cards_secrets_and_private_hosts(
    url: str, expected: str
) -> None:
    assert detect_sensitive_url(url) == expected
    assert detect_sensitive_text("Charge 4532-0151-1283-0366 now") == "pii:credit_card"
