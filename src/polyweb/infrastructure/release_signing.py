"""Post-quantum hybrid (Ed25519 + ML-DSA-65) manifest signing and verification."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, mldsa
from pydantic import BaseModel

from polyweb.models.release import (
    DEFAULT_ALLOWED_BACKEND_REPOS,
    DEFAULT_ALLOWED_UI_REPOS,
    IMAGE_DIGEST_PATTERN,
    ChannelIndex,
    ReleaseManifest,
    SignatureAlgorithm,
    SignatureEntry,
    SignedManifestEnvelope,
)

DEFAULT_REQUIRED_ALGORITHMS: frozenset[SignatureAlgorithm] = frozenset({"ed25519", "ml-dsa-65"})


class ManifestSignatureError(ValueError):
    """Raised when a signed release manifest fails authenticity or policy checks."""


@dataclass(frozen=True)
class HybridKeyPair:
    """One paired classical (Ed25519) + post-quantum (ML-DSA-65) signing keypair."""

    key_id: str
    ed25519_private_pem: str
    ed25519_public_pem: str
    mldsa65_private_pem: str
    mldsa65_public_pem: str


@dataclass(frozen=True)
class TrustedKeyEntry:
    """Trusted public keys associated with one ``key_id``."""

    key_id: str
    ed25519_public_pem: str | None = None
    mldsa65_public_pem: str | None = None


class TrustedKeyRing:
    """Pinned set of trusted release-signing public keys (unique key_ids)."""

    def __init__(self, entries: list[TrustedKeyEntry]) -> None:
        keys: dict[str, TrustedKeyEntry] = {}
        for entry in entries:
            if entry.key_id in keys:
                raise ManifestSignatureError(
                    f"duplicate signing key_id in keyring: {entry.key_id!r}"
                )
            keys[entry.key_id] = entry
        self._keys = keys

    def get(self, key_id: str) -> TrustedKeyEntry | None:
        return self._keys.get(key_id)

    @staticmethod
    def _parse_entry(item: object) -> TrustedKeyEntry:
        if not isinstance(item, dict) or not isinstance(item.get("key_id"), str):
            raise ManifestSignatureError("each keyring entry must specify string 'key_id'")
        ed_pem = item.get("ed25519_public_pem")
        ml_pem = item.get("mldsa65_public_pem")
        return TrustedKeyEntry(
            key_id=item["key_id"],
            ed25519_public_pem=str(ed_pem) if isinstance(ed_pem, str) else None,
            mldsa65_public_pem=str(ml_pem) if isinstance(ml_pem, str) else None,
        )

    @classmethod
    def from_json(cls, raw: str) -> TrustedKeyRing:
        """Load a keyring from JSON ``{"keys": [{"key_id": ..., "ed25519_public_pem": ...}]}``."""

        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("keys"), list):
            raise ManifestSignatureError("keyring JSON must contain a 'keys' list")
        return cls([cls._parse_entry(item) for item in parsed["keys"]])


def generate_hybrid_keypair(key_id: str) -> HybridKeyPair:
    """Generate a new paired Ed25519 + ML-DSA-65 (NIST FIPS 204) keypair."""

    if not key_id.strip():
        raise ValueError("key_id must not be empty")
    ed_priv = ed25519.Ed25519PrivateKey.generate()
    ml_priv = mldsa.MLDSA65PrivateKey.generate()
    return HybridKeyPair(
        key_id=key_id,
        ed25519_private_pem=ed_priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii"),
        ed25519_public_pem=ed_priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii"),
        mldsa65_private_pem=ml_priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii"),
        mldsa65_public_pem=ml_priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii"),
    )


def canonical_json(payload: BaseModel) -> str:
    """Serialize a Pydantic contract into deterministic UTF-8 JSON for signing."""

    return json.dumps(
        payload.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _load_ed25519_private(pem: str) -> ed25519.Ed25519PrivateKey:
    key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise ManifestSignatureError("expected an Ed25519 private key")
    return key


def _load_mldsa65_private(pem: str) -> mldsa.MLDSA65PrivateKey:
    key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    if not isinstance(key, mldsa.MLDSA65PrivateKey):
        raise ManifestSignatureError("expected an ML-DSA-65 private key")
    return key


def sign_payload(payload: BaseModel, keypair: HybridKeyPair) -> SignedManifestEnvelope:
    """Sign ``payload`` with both Ed25519 and ML-DSA-65 into one crypto-agile envelope."""

    payload_text = canonical_json(payload)
    payload_bytes = payload_text.encode("utf-8")
    digest = hashlib.sha256(payload_bytes).hexdigest()

    ed_sig = _load_ed25519_private(keypair.ed25519_private_pem).sign(payload_bytes)
    ml_sig = _load_mldsa65_private(keypair.mldsa65_private_pem).sign(payload_bytes)
    return SignedManifestEnvelope(
        payload_sha256=digest,
        payload_json=payload_text,
        signatures=[
            SignatureEntry(
                alg="ed25519",
                key_id=keypair.key_id,
                sig=base64.b64encode(ed_sig).decode("ascii"),
            ),
            SignatureEntry(
                alg="ml-dsa-65",
                key_id=keypair.key_id,
                sig=base64.b64encode(ml_sig).decode("ascii"),
            ),
        ],
    )


def _verify_ed25519(trusted: TrustedKeyEntry, raw_sig: bytes, payload_bytes: bytes) -> None:
    if trusted.ed25519_public_pem is None:
        raise ManifestSignatureError(f"key {trusted.key_id!r} has no Ed25519 public key")
    pub = serialization.load_pem_public_key(trusted.ed25519_public_pem.encode("ascii"))
    if not isinstance(pub, ed25519.Ed25519PublicKey):
        raise ManifestSignatureError("trusted Ed25519 public key has wrong type")
    pub.verify(raw_sig, payload_bytes)


def _verify_mldsa65(trusted: TrustedKeyEntry, raw_sig: bytes, payload_bytes: bytes) -> None:
    if trusted.mldsa65_public_pem is None:
        raise ManifestSignatureError(f"key {trusted.key_id!r} has no ML-DSA-65 public key")
    pub = serialization.load_pem_public_key(trusted.mldsa65_public_pem.encode("ascii"))
    if not isinstance(pub, mldsa.MLDSA65PublicKey):
        raise ManifestSignatureError("trusted ML-DSA-65 public key has wrong type")
    pub.verify(raw_sig, payload_bytes)


def _verify_one_signature(
    entry: SignatureEntry, payload_bytes: bytes, keyring: TrustedKeyRing
) -> None:
    trusted = keyring.get(entry.key_id)
    if trusted is None:
        raise ManifestSignatureError(f"untrusted signing key_id: {entry.key_id!r}")
    try:
        raw_sig = base64.b64decode(entry.sig, validate=True)
    except Exception as error:
        raise ManifestSignatureError(f"invalid base64 signature for {entry.alg}") from error

    try:
        if entry.alg == "ed25519":
            _verify_ed25519(trusted, raw_sig, payload_bytes)
        else:
            _verify_mldsa65(trusted, raw_sig, payload_bytes)
    except InvalidSignature as error:
        raise ManifestSignatureError(
            f"{entry.alg} signature verification failed for key {entry.key_id!r}"
        ) from error


def verify_envelope(
    envelope: SignedManifestEnvelope,
    keyring: TrustedKeyRing,
) -> bytes:
    """Verify payload digest and a paired hybrid signature set from one trusted key_id."""

    payload_bytes = envelope.payload_json.encode("utf-8")
    actual_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    if actual_sha256 != envelope.payload_sha256:
        raise ManifestSignatureError("envelope payload_sha256 does not match payload_json")

    verified_by_key: dict[str, set[SignatureAlgorithm]] = {}
    for entry in envelope.signatures:
        _verify_one_signature(entry, payload_bytes, keyring)
        verified_by_key.setdefault(entry.key_id, set()).add(entry.alg)

    if any(DEFAULT_REQUIRED_ALGORITHMS.issubset(algs) for algs in verified_by_key.values()):
        return payload_bytes

    all_verified = set().union(*verified_by_key.values()) if verified_by_key else set()
    missing = DEFAULT_REQUIRED_ALGORITHMS - all_verified
    if missing:
        missing_names = ", ".join(sorted(missing))
        raise ManifestSignatureError(
            f"envelope is missing required signature algorithm(s): {missing_names}"
        )
    raise ManifestSignatureError(
        "required hybrid signatures must come from the same trusted key_id"
    )


def assert_allowed_images(manifest: ReleaseManifest) -> None:
    """Reject any release image outside its role-specific pinned repository allowlist."""

    checks = (
        ("backend", manifest.images.backend, DEFAULT_ALLOWED_BACKEND_REPOS),
        ("ui", manifest.images.ui, DEFAULT_ALLOWED_UI_REPOS),
    )
    for label, ref, allowlist in checks:
        match = IMAGE_DIGEST_PATTERN.fullmatch(ref)
        if match is None or match.group("repo") not in allowlist:
            raise ManifestSignatureError(
                f"release {manifest.version} {label} image is not from an allowed {label} "
                f"repository: {ref}"
            )


def verify_release_manifest(
    envelope: SignedManifestEnvelope,
    keyring: TrustedKeyRing,
) -> ReleaseManifest:
    """Verify a signed single-release manifest and validate its image repositories."""

    payload_bytes = verify_envelope(envelope, keyring)
    manifest = ReleaseManifest.model_validate_json(payload_bytes)
    assert_allowed_images(manifest)
    return manifest


def verify_channel_index(
    envelope: SignedManifestEnvelope,
    keyring: TrustedKeyRing,
) -> ChannelIndex:
    """Verify a signed release channel index and every referenced image digest."""

    payload_bytes = verify_envelope(envelope, keyring)
    index = ChannelIndex.model_validate_json(payload_bytes)
    for manifest in index.releases.values():
        assert_allowed_images(manifest)
    return index


__all__ = [
    "DEFAULT_REQUIRED_ALGORITHMS",
    "HybridKeyPair",
    "ManifestSignatureError",
    "TrustedKeyEntry",
    "TrustedKeyRing",
    "assert_allowed_images",
    "canonical_json",
    "generate_hybrid_keypair",
    "sign_payload",
    "verify_channel_index",
    "verify_envelope",
    "verify_release_manifest",
]
