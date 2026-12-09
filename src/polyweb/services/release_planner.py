"""Pure SemVer comparison and ordered upgrade-path resolution for Polyweb releases."""

from __future__ import annotations

from dataclasses import dataclass

from polyweb.models.release import (
    SEMVER_PATTERN,
    ChannelIndex,
    InstalledState,
    PublishedChannel,
    ReleaseManifest,
    UpgradePlan,
    UpgradeStep,
)


class UpgradePlanError(ValueError):
    """Structured error raised when an upgrade path cannot be safely resolved."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SemVer:
    """Parsed SemVer 2.0.0 tuple implementing strict §11 precedence."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[int | str, ...]

    def _prerelease_key(self) -> tuple[int, tuple[tuple[int, int, str], ...]]:
        if not self.prerelease:
            return (1, ())
        return (
            0,
            tuple(
                (0, part, "") if isinstance(part, int) else (1, 0, part) for part in self.prerelease
            ),
        )

    def sort_key(
        self,
    ) -> tuple[int, int, int, tuple[int, tuple[tuple[int, int, str], ...]]]:
        return (self.major, self.minor, self.patch, self._prerelease_key())


def parse_semver(version: str) -> SemVer:
    """Parse a SemVer 2.0.0 string (with optional leading ``v``)."""

    cleaned = version.removeprefix("v")
    match = SEMVER_PATTERN.fullmatch(cleaned)
    if match is None:
        raise UpgradePlanError("INVALID_VERSION", f"invalid semantic version: {version!r}")
    raw_pre = match.group("prerelease")
    parts: list[int | str] = []
    if raw_pre:
        for token in raw_pre.split("."):
            parts.append(int(token) if token.isdigit() else token)
    return SemVer(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        prerelease=tuple(parts),
    )


def compare_semver(left: str, right: str) -> int:
    """Return ``-1``, ``0``, or ``1`` comparing two SemVer 2.0.0 strings."""

    a = parse_semver(left).sort_key()
    b = parse_semver(right).sort_key()
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def _resolve_target_version(
    catalog: ChannelIndex, channel: PublishedChannel, explicit_target: str | None
) -> str:
    if explicit_target is not None:
        normalized = explicit_target.removeprefix("v")
        manifest = catalog.releases.get(normalized)
        if manifest is None:
            raise UpgradePlanError(
                "VERSION_NOT_FOUND",
                f"target release {normalized!r} is not present in the verified catalog",
            )
        if manifest.channel != channel:
            raise UpgradePlanError(
                "CHANNEL_MISMATCH",
                f"target release {normalized!r} belongs to channel {manifest.channel!r}, "
                f"not {channel!r}",
            )
        return normalized
    pointed = catalog.channels.get(channel)
    if not pointed:
        raise UpgradePlanError(
            "CHANNEL_EMPTY", f"channel {channel!r} has no published verified release"
        )
    return pointed


def _validate_installed_consistency(installed: InstalledState, catalog: ChannelIndex) -> None:
    installed_ver = installed.version.removeprefix("v")
    manifest = catalog.releases.get(installed_ver)
    if manifest is None:
        return
    if installed.backend_digest and installed.backend_digest != manifest.images.backend:
        raise UpgradePlanError(
            "DIGEST_MISMATCH",
            f"installed backend image {installed.backend_digest} does not match "
            f"catalog release {installed_ver} ({manifest.images.backend})",
        )
    if installed.ui_digest and installed.ui_digest != manifest.images.ui:
        raise UpgradePlanError(
            "DIGEST_MISMATCH",
            f"installed UI image {installed.ui_digest} does not match "
            f"catalog release {installed_ver} ({manifest.images.ui})",
        )
    if installed.alembic_revision and installed.alembic_revision != manifest.alembic_revision:
        raise UpgradePlanError(
            "SCHEMA_MISMATCH",
            f"installed Alembic revision {installed.alembic_revision} does not match "
            f"catalog release {installed_ver} ({manifest.alembic_revision})",
        )


def _next_stop_cursor(
    installed_ver: str,
    cursor: str,
    manifest: ReleaseManifest,
    *,
    allow_nightly_skip: bool,
) -> str | None:
    req_stop = manifest.upgrade.required_previous_stop
    if req_stop is not None and compare_semver(req_stop, cursor) >= 0:
        raise UpgradePlanError(
            "CYCLE_DETECTED", f"required stop {req_stop} is not strictly older than {cursor}"
        )
    if compare_semver(installed_ver, manifest.upgrade.min_supported_source) >= 0:
        if req_stop is None or compare_semver(installed_ver, req_stop) >= 0:
            return None
        if allow_nightly_skip and manifest.channel == "nightly":
            return None
        return req_stop
    if req_stop is None:
        raise UpgradePlanError(
            "UNSUPPORTED_SOURCE",
            f"installed version {installed_ver} is older than {cursor}'s minimum "
            f"supported source {manifest.upgrade.min_supported_source} with no upgrade stop",
        )
    return req_stop


def _walk_required_stops(
    installed_ver: str,
    target_ver: str,
    catalog: ChannelIndex,
    *,
    allow_nightly_skip: bool,
) -> list[ReleaseManifest]:
    chain: list[ReleaseManifest] = []
    cursor: str | None = target_ver
    while cursor is not None:
        manifest = catalog.releases.get(cursor)
        if manifest is None:
            raise UpgradePlanError(
                "MISSING_STOP", f"required upgrade stop {cursor!r} is missing from the catalog"
            )
        chain.append(manifest)
        cursor = _next_stop_cursor(
            installed_ver, cursor, manifest, allow_nightly_skip=allow_nightly_skip
        )
    chain.reverse()
    return chain


def _validate_and_build_steps(
    installed: InstalledState,
    ordered_manifests: list[ReleaseManifest],
) -> list[UpgradeStep]:
    """Validate every individual hop edge before emitting the step sequence."""

    steps: list[UpgradeStep] = []
    current_version = installed.version.removeprefix("v")
    current_schema = installed.alembic_revision

    for manifest in ordered_manifests:
        if compare_semver(current_version, manifest.version) >= 0:
            raise UpgradePlanError(
                "INVALID_HOP",
                f"upgrade hop {current_version} -> {manifest.version} is not strictly forward",
            )
        if compare_semver(current_version, manifest.upgrade.min_supported_source) < 0:
            raise UpgradePlanError(
                "UNSUPPORTED_SOURCE",
                f"hop source {current_version} is below {manifest.version}'s minimum supported "
                f"source {manifest.upgrade.min_supported_source}",
            )
        verified_sources = manifest.verification.verified_from_revisions
        if (
            verified_sources
            and current_schema
            and current_schema != manifest.alembic_revision
            and current_schema not in verified_sources
        ):
            raise UpgradePlanError(
                "UNVERIFIED_SCHEMA_PATH",
                f"release {manifest.version} has not been verified from schema {current_schema}",
            )
        steps.append(
            UpgradeStep(
                from_version=current_version,
                to_version=manifest.version,
                backend_image=manifest.images.backend,
                ui_image=manifest.images.ui,
                expected_alembic_revision=manifest.alembic_revision,
                requires_migration=manifest.alembic_revision != current_schema,
                breaking_changes=manifest.upgrade.breaking_changes,
                estimated_downtime_seconds=manifest.upgrade.estimated_downtime_seconds,
                release_notes_url=manifest.docs.release_notes_url,
                docs_url=manifest.docs.guide_url,
            )
        )
        current_version = manifest.version
        current_schema = manifest.alembic_revision
    return steps


def _same_build_as_target(installed: InstalledState, target_manifest: ReleaseManifest) -> bool:
    if installed.version.removeprefix("v") != target_manifest.version:
        return False
    if installed.backend_digest and installed.backend_digest != target_manifest.images.backend:
        return False
    return not installed.ui_digest or installed.ui_digest == target_manifest.images.ui


def _equal_precedence_plan(
    installed: InstalledState,
    target_manifest: ReleaseManifest,
    channel: PublishedChannel,
) -> UpgradePlan:
    if _same_build_as_target(installed, target_manifest):
        return UpgradePlan(
            installed=installed,
            target_version=target_manifest.version,
            channel=channel,
            steps=[],
            total_estimated_downtime_seconds=0,
            notes=["Installation is already at the target version."],
        )
    raise UpgradePlanError(
        "DIGEST_MISMATCH",
        f"installed build {installed.version} shares SemVer precedence with "
        f"{target_manifest.version} but has different build/image digests",
    )


def _downgrade_plan(
    installed: InstalledState,
    installed_ver: str,
    resolved_target: str,
    effective_channel: PublishedChannel,
) -> UpgradePlan:
    if installed.channel == "nightly" and effective_channel in {"beta", "stable"}:
        return UpgradePlan(
            installed=installed,
            target_version=resolved_target,
            channel=effective_channel,
            steps=[],
            total_estimated_downtime_seconds=0,
            requires_backup_restore_only=True,
            notes=[
                f"Moving from nightly {installed_ver} back to {effective_channel} "
                f"{resolved_target} has no verified in-place downgrade path; "
                "restore a compatible backup checkpoint instead."
            ],
        )
    raise UpgradePlanError(
        "DOWNGRADE_NOT_SUPPORTED",
        f"target {resolved_target} is older than installed version {installed_ver}",
    )


def resolve_upgrade_plan(
    installed: InstalledState,
    catalog: ChannelIndex,
    *,
    target_version: str | None = None,
    channel: PublishedChannel | None = None,
) -> UpgradePlan:
    """Resolve the complete verified upgrade plan before touching production."""

    effective_channel: PublishedChannel = channel or (
        installed.channel if installed.channel in {"stable", "beta", "nightly"} else "beta"
    )
    installed_ver = installed.version.removeprefix("v")
    parse_semver(installed_ver)
    resolved_target = _resolve_target_version(catalog, effective_channel, target_version)
    _validate_installed_consistency(installed, catalog)

    cmp = compare_semver(installed_ver, resolved_target)
    if cmp == 0:
        return _equal_precedence_plan(
            installed, catalog.releases[resolved_target], effective_channel
        )
    if cmp > 0:
        return _downgrade_plan(installed, installed_ver, resolved_target, effective_channel)

    ordered = _walk_required_stops(
        installed_ver,
        resolved_target,
        catalog,
        allow_nightly_skip=(effective_channel == "nightly"),
    )
    steps = _validate_and_build_steps(installed, ordered)
    total_downtime = sum(step.estimated_downtime_seconds for step in steps)
    notes = [
        f"Resolved {len(steps)} ordered upgrade step(s): "
        + " -> ".join([installed_ver, *(step.to_version for step in steps)])
    ]
    if any(step.breaking_changes for step in steps):
        notes.append("One or more steps include breaking changes; review release notes first.")
    return UpgradePlan(
        installed=installed,
        target_version=resolved_target,
        channel=effective_channel,
        steps=steps,
        total_estimated_downtime_seconds=total_downtime,
        notes=notes,
    )


__all__ = [
    "SemVer",
    "UpgradePlanError",
    "compare_semver",
    "parse_semver",
    "resolve_upgrade_plan",
]
