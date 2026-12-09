"""Domain contracts for versioned Polyweb releases, signing, and host upgrades."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ReleaseChannel = Literal["stable", "beta", "nightly", "dev"]
PublishedChannel = Literal["stable", "beta", "nightly"]
SignatureAlgorithm = Literal["ed25519", "ml-dsa-65"]
JobStatus = Literal[
    "pending",
    "preflight",
    "quiescing",
    "backing_up",
    "migrating",
    "starting",
    "verifying",
    "step_verified",
    "completed",
    "rolling_back",
    "rolled_back",
    "failed",
    "halted_operator_required",
]

# Strict SemVer 2.0.0 grammar: numeric prerelease identifiers MUST NOT have leading zeroes (§9).
_PRERELEASE_ID = r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
SEMVER_PATTERN = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    rf"(?:-(?P<prerelease>{_PRERELEASE_ID}(?:\.{_PRERELEASE_ID})*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")
GIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")
IMAGE_DIGEST_PATTERN = re.compile(r"^(?P<repo>[a-z0-9./_-]+)@sha256:(?P<digest>[0-9a-f]{64})$")

DEFAULT_ALLOWED_BACKEND_REPOS: frozenset[str] = frozenset({"ghcr.io/polyweb-dev/polyweb-backend"})
DEFAULT_ALLOWED_UI_REPOS: frozenset[str] = frozenset({"ghcr.io/polyweb-dev/polyweb-ui"})
DEFAULT_ALLOWED_IMAGE_REPOS: frozenset[str] = (
    DEFAULT_ALLOWED_BACKEND_REPOS | DEFAULT_ALLOWED_UI_REPOS
)


def _validate_semver(value: str) -> str:
    cleaned = value.removeprefix("v")
    if not SEMVER_PATTERN.fullmatch(cleaned):
        raise ValueError(f"invalid semantic version: {value!r}")
    return cleaned


def _validate_image_digest(value: str) -> str:
    if not IMAGE_DIGEST_PATTERN.fullmatch(value):
        raise ValueError(f"image reference must include an immutable @sha256 digest: {value!r}")
    return value


class BuildInfo(BaseModel):
    """Exact build identity reported by a running Polyweb component."""

    model_config = ConfigDict(frozen=True)

    version: str
    git_sha: str
    channel: ReleaseChannel
    built_at: str
    alembic_head: str
    docs_url: str
    release_notes_url: str


class ReleaseImages(BaseModel):
    """Immutable digest-pinned container images for one release."""

    model_config = ConfigDict(frozen=True)

    backend: str
    ui: str

    @field_validator("backend", "ui")
    @classmethod
    def _must_be_digest_pinned(cls, value: str) -> str:
        return _validate_image_digest(value)


class UpgradeMetadata(BaseModel):
    """Declared upgrade constraints and metadata for one release."""

    model_config = ConfigDict(frozen=True)

    min_supported_source: str
    required_previous_stop: str | None = None
    breaking_changes: bool = False
    estimated_downtime_seconds: int = Field(default=30, ge=0)

    @field_validator("min_supported_source")
    @classmethod
    def _valid_min_source(cls, value: str) -> str:
        return _validate_semver(value)

    @field_validator("required_previous_stop")
    @classmethod
    def _valid_stop(cls, value: str | None) -> str | None:
        return None if value is None else _validate_semver(value)


class ReleaseDocsLinks(BaseModel):
    """Documentation and release-note URLs published for one release."""

    model_config = ConfigDict(frozen=True)

    guide_url: str
    release_notes_url: str


class ReleaseVerification(BaseModel):
    """Pre-publication smoke verification receipt recorded in the manifest."""

    model_config = ConfigDict(frozen=True)

    smoke_passed_at: str
    verified_from_revisions: list[str] = Field(default_factory=list)


class ReleaseManifest(BaseModel):
    """Canonical metadata for one verified Polyweb release."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    version: str
    channel: PublishedChannel
    git_sha: str
    built_at: str
    alembic_revision: str
    images: ReleaseImages
    upgrade: UpgradeMetadata
    docs: ReleaseDocsLinks
    verification: ReleaseVerification
    changelog_summary: str = ""

    @field_validator("version")
    @classmethod
    def _valid_version(cls, value: str) -> str:
        return _validate_semver(value)

    @field_validator("git_sha")
    @classmethod
    def _valid_git_sha(cls, value: str) -> str:
        if not GIT_SHA_PATTERN.fullmatch(value):
            raise ValueError(f"invalid git_sha: {value!r}")
        return value


class SignatureEntry(BaseModel):
    """One detached signature entry inside a crypto-agile manifest envelope."""

    model_config = ConfigDict(frozen=True)

    alg: SignatureAlgorithm
    key_id: str
    sig: str


class SignedManifestEnvelope(BaseModel):
    """Signed wrapper carrying canonical JSON bytes and multi-algorithm signatures."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    payload_sha256: str
    payload_json: str
    signatures: list[SignatureEntry] = Field(min_length=1)

    @field_validator("payload_sha256")
    @classmethod
    def _valid_sha256(cls, value: str) -> str:
        if not SHA256_HEX_PATTERN.fullmatch(value):
            raise ValueError("payload_sha256 must be 64 lowercase hex characters")
        return value


class ChannelIndex(BaseModel):
    """Signed release catalog pointing channels to verified releases."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    generated_at: str
    channels: dict[PublishedChannel, str | None]
    releases: dict[str, ReleaseManifest]

    @model_validator(mode="after")
    def _consistent_catalog_entries(self) -> ChannelIndex:
        for key, manifest in self.releases.items():
            if key != manifest.version:
                raise ValueError(
                    f"catalog key {key!r} does not match manifest version {manifest.version!r}"
                )
        for ch, target in self.channels.items():
            if target is None:
                continue
            manifest = self.releases.get(target)
            if manifest is None:
                raise ValueError(f"channel {ch!r} points to missing release {target!r}")
            if manifest.channel != ch:
                raise ValueError(
                    f"channel {ch!r} points to release {target!r} on channel {manifest.channel!r}"
                )
        return self


class InstalledState(BaseModel):
    """Observed state of the currently deployed Polyweb installation."""

    model_config = ConfigDict(frozen=True)

    version: str
    channel: ReleaseChannel
    backend_digest: str
    ui_digest: str
    alembic_revision: str
    git_sha: str = ""


class UpgradeStep(BaseModel):
    """One atomic verified stop in an ordered upgrade plan."""

    model_config = ConfigDict(frozen=True)

    from_version: str
    to_version: str
    backend_image: str
    ui_image: str
    expected_alembic_revision: str
    requires_migration: bool
    breaking_changes: bool
    estimated_downtime_seconds: int = Field(ge=0)
    release_notes_url: str
    docs_url: str


class UpgradePlan(BaseModel):
    """Full resolved upgrade path verified before touching production."""

    model_config = ConfigDict(frozen=True)

    installed: InstalledState
    target_version: str
    channel: PublishedChannel
    steps: list[UpgradeStep]
    total_estimated_downtime_seconds: int = Field(ge=0)
    requires_backup_restore_only: bool = False
    notes: list[str] = Field(default_factory=list)


class BackupCheckpoint(BaseModel):
    """Verified external backup checkpoint for SQLite and encryption key material."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    created_at: str
    database_filename: str
    database_sha256: str
    alembic_revision: str
    key_filename: str | None = None
    key_sha256: str | None = None
    salt_filename: str | None = None
    salt_sha256: str | None = None

    @model_validator(mode="after")
    def _consistent_optional_files(self) -> BackupCheckpoint:
        if (self.key_filename is None) != (self.key_sha256 is None):
            raise ValueError("key_filename and key_sha256 must be both set or both null")
        if (self.salt_filename is None) != (self.salt_sha256 is None):
            raise ValueError("salt_filename and salt_sha256 must be both set or both null")
        if self.salt_filename is not None and self.key_filename is None:
            raise ValueError("salt_filename cannot be set without key_filename")
        return self


class StepCheckpoint(BaseModel):
    """Per-step restore checkpoint recorded inside a durable update job."""

    model_config = ConfigDict(frozen=True)

    step_index: int = Field(ge=0)
    from_version: str
    to_version: str
    backup_dir: str
    db_sha256: str
    key_sha256: str | None = None
    schema_before: str
    schema_after: str | None = None
    previous_backend_image: str
    previous_ui_image: str
    verified_at: str | None = None


class UpdateJobRecord(BaseModel):
    """Durable host-updater state record surviving restarts."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    idempotency_key: str
    requested_by: str
    channel: PublishedChannel
    target_version: str
    status: JobStatus
    created_at: str
    updated_at: str
    may_have_admitted_writes: bool = False
    halt_cleared_at: str | None = None
    current_step_index: int = Field(default=0, ge=0)
    last_verified_version: str
    last_verified_backend_image: str
    last_verified_ui_image: str
    last_verified_schema: str
    steps: list[UpgradeStep] = Field(default_factory=list)
    checkpoints: list[StepCheckpoint] = Field(default_factory=list)
    events: list[str] = Field(default_factory=list)
    error: str | None = None


class StartUpdateRequest(BaseModel):
    """System-admin request to start an ordered host upgrade."""

    model_config = ConfigDict(frozen=True)

    target_version: str
    channel: PublishedChannel | None = None
    idempotency_key: str | None = None


class StartUpdateResponse(BaseModel):
    """Response returned to the dashboard after the host updater accepts a job."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    status: JobStatus
    progress_token: str | None = None
    progress_url: str
    target_version: str
    steps: list[UpgradeStep]


class SystemUpdatePlanResponse(BaseModel):
    """Read model powering the dashboard System Updates view."""

    model_config = ConfigDict(frozen=True)

    installed: BuildInfo
    channel: ReleaseChannel
    updater_configured: bool
    available_version: str | None = None
    plan: UpgradePlan | None = None
    active_job: UpdateJobRecord | None = None
    status_message: str | None = None
