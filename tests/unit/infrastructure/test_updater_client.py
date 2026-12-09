"""Unit tests for updater HMAC signing, secret validation, and nonce replay cache."""

from __future__ import annotations

import pytest

from polyweb.infrastructure.updater_client import (
    HMAC_ACTOR_HEADER,
    HMAC_NONCE_HEADER,
    HMAC_SIGNATURE_HEADER,
    HMAC_TIMESTAMP_HEADER,
    ReplayCache,
    UpdaterClient,
    UpdaterClientError,
    sign_updater_request,
    validate_hmac_secret,
    verify_updater_request,
)

_VALID_SECRET = "updater-hmac-secret-minimum-32-characters!!"


def test_hmac_secret_validation_rejects_empty_whitespace_and_short_secrets() -> None:
    for bad in ("", "   ", " " * 32, "too-short-secret"):
        with pytest.raises(ValueError, match="at least 32 characters"):
            validate_hmac_secret(bad)
        with pytest.raises(ValueError, match="at least 32 characters"):
            sign_updater_request(
                secret=bad,
                method="POST",
                path="/_updater/internal/plan",
                actor="admin-1",
            )
        with pytest.raises(ValueError, match="at least 32 characters"):
            UpdaterClient("http://127.0.0.1:8299", bad)

    assert validate_hmac_secret(_VALID_SECRET) == _VALID_SECRET


def test_sign_and_verify_enforces_nonce_and_rejects_replay_within_window() -> None:
    cache = ReplayCache()
    now = 1_700_000_000
    headers = sign_updater_request(
        secret=_VALID_SECRET,
        method="POST",
        path="/_updater/internal/jobs",
        actor="admin-1",
        body=b'{"target_version":"0.1.1"}',
        timestamp=now,
    )
    assert len(headers[HMAC_NONCE_HEADER]) == 32

    actor = verify_updater_request(
        secret=_VALID_SECRET,
        method="POST",
        path="/_updater/internal/jobs",
        timestamp_header=headers[HMAC_TIMESTAMP_HEADER],
        nonce_header=headers[HMAC_NONCE_HEADER],
        actor_header=headers[HMAC_ACTOR_HEADER],
        signature_header=headers[HMAC_SIGNATURE_HEADER],
        body=b'{"target_version":"0.1.1"}',
        now=now + 5,
        replay_cache=cache,
    )
    assert actor == "admin-1"

    # Replaying the exact same signed request inside the skew window must fail
    with pytest.raises(UpdaterClientError, match="replayed"):
        verify_updater_request(
            secret=_VALID_SECRET,
            method="POST",
            path="/_updater/internal/jobs",
            timestamp_header=headers[HMAC_TIMESTAMP_HEADER],
            nonce_header=headers[HMAC_NONCE_HEADER],
            actor_header=headers[HMAC_ACTOR_HEADER],
            signature_header=headers[HMAC_SIGNATURE_HEADER],
            body=b'{"target_version":"0.1.1"}',
            now=now + 10,
            replay_cache=cache,
        )

    # Missing or malformed nonce is rejected
    with pytest.raises(UpdaterClientError, match="missing updater authentication"):
        verify_updater_request(
            secret=_VALID_SECRET,
            method="POST",
            path="/_updater/internal/jobs",
            timestamp_header=headers[HMAC_TIMESTAMP_HEADER],
            nonce_header=None,
            actor_header=headers[HMAC_ACTOR_HEADER],
            signature_header=headers[HMAC_SIGNATURE_HEADER],
            body=b'{"target_version":"0.1.1"}',
            now=now + 5,
            replay_cache=cache,
        )

    with pytest.raises(UpdaterClientError, match="invalid updater nonce"):
        verify_updater_request(
            secret=_VALID_SECRET,
            method="POST",
            path="/_updater/internal/jobs",
            timestamp_header=headers[HMAC_TIMESTAMP_HEADER],
            nonce_header="short",
            actor_header=headers[HMAC_ACTOR_HEADER],
            signature_header=headers[HMAC_SIGNATURE_HEADER],
            body=b'{"target_version":"0.1.1"}',
            now=now + 5,
            replay_cache=cache,
        )


def test_replay_cache_prunes_expired_nonces_and_does_not_record_invalid_signatures() -> None:
    cache = ReplayCache(max_entries=2)
    now = 1_700_000_000
    headers = sign_updater_request(
        secret=_VALID_SECRET,
        method="POST",
        path="/_updater/internal/plan",
        actor="admin-1",
        body=b"{}",
        timestamp=now,
    )

    # Invalid signature must not poison the replay cache for the legitimate nonce
    with pytest.raises(UpdaterClientError, match="invalid updater HMAC signature"):
        verify_updater_request(
            secret=_VALID_SECRET,
            method="POST",
            path="/_updater/internal/plan",
            timestamp_header=headers[HMAC_TIMESTAMP_HEADER],
            nonce_header=headers[HMAC_NONCE_HEADER],
            actor_header=headers[HMAC_ACTOR_HEADER],
            signature_header="0" * 64,
            body=b"{}",
            now=now,
            replay_cache=cache,
        )

    # Legitimate request with that nonce still succeeds once
    assert (
        verify_updater_request(
            secret=_VALID_SECRET,
            method="POST",
            path="/_updater/internal/plan",
            timestamp_header=headers[HMAC_TIMESTAMP_HEADER],
            nonce_header=headers[HMAC_NONCE_HEADER],
            actor_header=headers[HMAC_ACTOR_HEADER],
            signature_header=headers[HMAC_SIGNATURE_HEADER],
            body=b"{}",
            now=now,
            replay_cache=cache,
        )
        == "admin-1"
    )

    # Expired entries are pruned on subsequent checks
    assert cache.check_and_record("b" * 32, now=now + 120, expires_at=now + 180) is True
    assert headers[HMAC_NONCE_HEADER] not in cache._seen
