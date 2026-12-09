"""Unit tests for hybrid Ed25519 + ML-DSA-65 manifest signing and repository policy."""

from __future__ import annotations

import base64

import pytest

from polyweb.infrastructure.release_signing import (
    ManifestSignatureError,
    TrustedKeyEntry,
    TrustedKeyRing,
    generate_hybrid_keypair,
    sign_payload,
    verify_channel_index,
    verify_envelope,
    verify_release_manifest,
)
from polyweb.models.release import (
    ChannelIndex,
    ReleaseDocsLinks,
    ReleaseImages,
    ReleaseManifest,
    ReleaseVerification,
    SignatureEntry,
    UpgradeMetadata,
)

_BACKEND_DIGEST = "ghcr.io/polyweb-dev/polyweb-backend@sha256:" + ("a" * 64)
_UI_DIGEST = "ghcr.io/polyweb-dev/polyweb-ui@sha256:" + ("b" * 64)


def _sample_manifest(
    *,
    version: str = "0.1.0-beta.1",
    backend: str = _BACKEND_DIGEST,
    ui: str = _UI_DIGEST,
) -> ReleaseManifest:
    return ReleaseManifest(
        version=version,
        channel="beta",
        git_sha="9d11d3c" + ("0" * 33),
        built_at="2026-12-08T10:00:00Z",
        alembic_revision="0009_usage_event_cost",
        images=ReleaseImages(backend=backend, ui=ui),
        upgrade=UpgradeMetadata(min_supported_source="0.1.0-beta.1"),
        docs=ReleaseDocsLinks(
            guide_url="https://docs.polyweb.dev/beta/",
            release_notes_url="https://docs.polyweb.dev/releases/v0-1-0-beta-1/",
        ),
        verification=ReleaseVerification(
            smoke_passed_at="2026-12-08T10:05:00Z",
            verified_from_revisions=["0001_alpha_baseline"],
        ),
    )


def _keyring_for(*pairs) -> TrustedKeyRing:
    return TrustedKeyRing(
        [
            TrustedKeyEntry(
                key_id=pair.key_id,
                ed25519_public_pem=pair.ed25519_public_pem,
                mldsa65_public_pem=pair.mldsa65_public_pem,
            )
            for pair in pairs
        ]
    )


def test_hybrid_sign_and_verify_manifest_and_catalog() -> None:
    pair = generate_hybrid_keypair("2026-main")
    keyring = _keyring_for(pair)
    manifest = _sample_manifest()

    envelope = sign_payload(manifest, pair)
    assert {entry.alg for entry in envelope.signatures} == {"ed25519", "ml-dsa-65"}
    verified = verify_release_manifest(envelope, keyring)
    assert verified == manifest

    catalog = ChannelIndex(
        generated_at="2026-12-08T10:10:00Z",
        channels={"stable": None, "beta": "0.1.0-beta.1", "nightly": None},
        releases={"0.1.0-beta.1": manifest},
    )
    cat_env = sign_payload(catalog, pair)
    verified_cat = verify_channel_index(cat_env, keyring)
    assert verified_cat.channels["beta"] == "0.1.0-beta.1"


def test_rejects_downgrade_and_mixed_key_pair() -> None:
    pair_a = generate_hybrid_keypair("2026-a")
    pair_b = generate_hybrid_keypair("2026-b")
    keyring = _keyring_for(pair_a, pair_b)
    env_a = sign_payload(_sample_manifest(), pair_a)
    env_b = sign_payload(_sample_manifest(), pair_b)

    # Downgrade: duplicate Ed25519 without ML-DSA-65
    ed_only = [s for s in env_a.signatures if s.alg == "ed25519"]
    with pytest.raises(ManifestSignatureError, match="ml-dsa-65"):
        verify_envelope(env_a.model_copy(update={"signatures": ed_only + ed_only}), keyring)

    # Mixed pair: Ed25519 from key A + ML-DSA-65 from key B must be rejected
    mixed = [
        next(s for s in env_a.signatures if s.alg == "ed25519"),
        next(s for s in env_b.signatures if s.alg == "ml-dsa-65"),
    ]
    with pytest.raises(ManifestSignatureError, match="same trusted key_id"):
        verify_envelope(env_a.model_copy(update={"signatures": mixed}), keyring)


def test_rejects_tampered_payload_or_corrupted_pqc_signature() -> None:
    pair = generate_hybrid_keypair("2026-main")
    keyring = _keyring_for(pair)
    envelope = sign_payload(_sample_manifest(), pair)

    tampered = envelope.model_copy(
        update={"payload_json": envelope.payload_json.replace("0.1.0-beta.1", "9.9.9")}
    )
    with pytest.raises(ManifestSignatureError, match="payload_sha256"):
        verify_envelope(tampered, keyring)

    corrupted_sigs: list[SignatureEntry] = []
    for entry in envelope.signatures:
        if entry.alg == "ml-dsa-65":
            raw = bytearray(base64.b64decode(entry.sig))
            raw[0] ^= 0xFF
            corrupted_sigs.append(
                entry.model_copy(update={"sig": base64.b64encode(bytes(raw)).decode("ascii")})
            )
        else:
            corrupted_sigs.append(entry)
    with pytest.raises(ManifestSignatureError, match="ml-dsa-65"):
        verify_envelope(envelope.model_copy(update={"signatures": corrupted_sigs}), keyring)


def test_rejects_untrusted_key_untrusted_repo_and_mutable_tag() -> None:
    pair = generate_hybrid_keypair("2026-main")
    other_pair = generate_hybrid_keypair("2026-other")
    envelope = sign_payload(_sample_manifest(), pair)

    with pytest.raises(ManifestSignatureError, match="untrusted signing key_id"):
        verify_release_manifest(envelope, _keyring_for(other_pair))

    evil_manifest = _sample_manifest(
        backend="evil.example.com/polyweb-backend@sha256:" + ("c" * 64)
    )
    with pytest.raises(ManifestSignatureError, match="not from an allowed backend repository"):
        verify_release_manifest(sign_payload(evil_manifest, pair), _keyring_for(pair))

    with pytest.raises(ValueError, match="@sha256"):
        ReleaseImages(backend="ghcr.io/polyweb-dev/polyweb-backend:latest", ui=_UI_DIGEST)


def test_keyring_from_json_loads_valid_and_rejects_malformed() -> None:
    import json

    pair = generate_hybrid_keypair("2026-json")
    valid_json = json.dumps(
        {
            "keys": [
                {
                    "key_id": pair.key_id,
                    "ed25519_public_pem": pair.ed25519_public_pem,
                    "mldsa65_public_pem": pair.mldsa65_public_pem,
                }
            ]
        }
    )
    ring = TrustedKeyRing.from_json(valid_json)
    assert ring.get("2026-json") is not None
    with pytest.raises(ManifestSignatureError, match="'keys' list"):
        TrustedKeyRing.from_json("{}")
    with pytest.raises(ManifestSignatureError, match="string 'key_id'"):
        TrustedKeyRing.from_json('{"keys": [{"key_id": 123}]}')
