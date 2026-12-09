"""Unit tests for SemVer 2.0.0 comparison and ordered upgrade-path resolution."""

from __future__ import annotations

from itertools import pairwise

import pytest

from polyweb.models.release import (
    ChannelIndex,
    InstalledState,
    ReleaseDocsLinks,
    ReleaseImages,
    ReleaseManifest,
    ReleaseVerification,
    UpgradeMetadata,
)
from polyweb.services.release_planner import (
    UpgradePlanError,
    compare_semver,
    parse_semver,
    resolve_upgrade_plan,
)


def _img(kind: str, tag: str) -> str:
    fill = (tag.encode("utf-8").hex() * 16)[:64]
    return f"ghcr.io/polyweb-dev/polyweb-{kind}@sha256:{fill}"


def _manifest(
    version: str,
    *,
    channel: str = "beta",
    schema: str = "0009_usage_event_cost",
    min_source: str = "0.1.0",
    prev_stop: str | None = None,
    breaking: bool = False,
    verified_from: list[str] | None = None,
) -> ReleaseManifest:
    return ReleaseManifest(
        version=version,
        channel=channel,  # type: ignore[arg-type]
        git_sha="1234567" + ("a" * 33),
        built_at="2026-12-08T10:00:00Z",
        alembic_revision=schema,
        images=ReleaseImages(backend=_img("backend", version), ui=_img("ui", version)),
        upgrade=UpgradeMetadata(
            min_supported_source=min_source,
            required_previous_stop=prev_stop,
            breaking_changes=breaking,
            estimated_downtime_seconds=25,
        ),
        docs=ReleaseDocsLinks(
            guide_url=f"https://docs.polyweb.dev/{channel}/",
            release_notes_url=f"https://docs.polyweb.dev/releases/v{version.replace('.', '-')}/",
        ),
        verification=ReleaseVerification(
            smoke_passed_at="2026-12-08T10:05:00Z",
            verified_from_revisions=verified_from or [],
        ),
    )


def test_semver_precedence_and_leading_zero_rejection() -> None:
    ordered = [
        "0.1.0-alpha.1",
        "0.1.0-beta.1",
        "0.1.0-beta.2",
        "0.1.0-beta.10",
        "0.1.0",
        "0.1.1",
        "0.2.0",
        "1.0.0",
    ]
    for left, right in pairwise(ordered):
        assert compare_semver(left, right) == -1
        assert compare_semver(right, left) == 1
        assert compare_semver(left, left) == 0

    with pytest.raises(UpgradePlanError, match="invalid semantic version"):
        parse_semver("0.1.0-beta.01")


def test_resolves_multi_step_required_stops_in_order() -> None:
    r0 = _manifest("0.1.0", schema="0009_usage_event_cost", min_source="0.1.0")
    r1 = _manifest(
        "0.1.1",
        schema="0010_step_one",
        min_source="0.1.0",
        verified_from=["0009_usage_event_cost"],
    )
    r2 = _manifest(
        "0.2.0",
        schema="0011_step_two",
        min_source="0.1.1",
        prev_stop="0.1.1",
        breaking=True,
        verified_from=["0010_step_one"],
    )
    catalog = ChannelIndex(
        generated_at="2026-12-08T12:00:00Z",
        channels={"stable": None, "beta": "0.2.0", "nightly": None},
        releases={"0.1.0": r0, "0.1.1": r1, "0.2.0": r2},
    )
    installed = InstalledState(
        version="0.1.0",
        channel="beta",
        backend_digest=r0.images.backend,
        ui_digest=r0.images.ui,
        alembic_revision="0009_usage_event_cost",
    )

    plan = resolve_upgrade_plan(installed, catalog)
    assert [step.to_version for step in plan.steps] == ["0.1.1", "0.2.0"]
    assert [step.from_version for step in plan.steps] == ["0.1.0", "0.1.1"]
    assert all(step.requires_migration for step in plan.steps)
    assert plan.total_estimated_downtime_seconds == 50


def test_rejects_bad_hop_edges_cycles_missing_stops_and_catalog_mismatches() -> None:
    # Adversarial hop: 0.4.0 has min_supported_source=0.3.0 but prev_stop=0.2.0
    r2 = _manifest("0.2.0", min_source="0.1.0")
    r4 = _manifest("0.4.0", min_source="0.3.0", prev_stop="0.2.0")
    bad_hop_catalog = ChannelIndex(
        generated_at="2026-12-08T12:00:00Z",
        channels={"stable": None, "beta": "0.4.0", "nightly": None},
        releases={"0.2.0": r2, "0.4.0": r4},
    )
    installed = InstalledState(
        version="0.1.0",
        channel="beta",
        backend_digest="",
        ui_digest="",
        alembic_revision="0009_usage_event_cost",
    )
    with pytest.raises(UpgradePlanError) as err:
        resolve_upgrade_plan(installed, bad_hop_catalog)
    assert err.value.code == "UNSUPPORTED_SOURCE"

    # Backward stop: 0.4.0 points to 0.5.0
    r5 = _manifest("0.5.0", min_source="0.1.0")
    r4_back = _manifest("0.4.0", min_source="0.1.0", prev_stop="0.5.0")
    cycle_catalog = ChannelIndex(
        generated_at="2026-12-08T12:00:00Z",
        channels={"stable": None, "beta": "0.4.0", "nightly": None},
        releases={"0.4.0": r4_back, "0.5.0": r5},
    )
    with pytest.raises(UpgradePlanError) as err_cycle:
        resolve_upgrade_plan(installed, cycle_catalog)
    assert err_cycle.value.code == "CYCLE_DETECTED"

    # Catalog consistency: mismatched key vs version rejected at validation boundary
    with pytest.raises(ValueError, match="does not match manifest version"):
        ChannelIndex(
            generated_at="2026-12-08T12:00:00Z",
            channels={"stable": None, "beta": None, "nightly": None},
            releases={"9.9.9": r2},
        )


def test_equal_version_up_to_date_and_digest_drift_rejection() -> None:
    r0 = _manifest("0.1.0", schema="0009_usage_event_cost")
    catalog = ChannelIndex(
        generated_at="2026-12-08T12:00:00Z",
        channels={"stable": None, "beta": "0.1.0", "nightly": None},
        releases={"0.1.0": r0},
    )
    up_to_date = InstalledState(
        version="0.1.0",
        channel="beta",
        backend_digest=r0.images.backend,
        ui_digest=r0.images.ui,
        alembic_revision="0009_usage_event_cost",
    )
    noop = resolve_upgrade_plan(up_to_date, catalog)
    assert noop.steps == []
    assert noop.target_version == "0.1.0"

    drifted = up_to_date.model_copy(update={"backend_digest": _img("backend", "hand-built-local")})
    with pytest.raises(UpgradePlanError) as err:
        resolve_upgrade_plan(drifted, catalog)
    assert err.value.code == "DIGEST_MISMATCH"


def test_nightly_channel_skip_and_nightly_to_beta_restore_guard() -> None:
    n1 = _manifest(
        "0.2.0-nightly.20261208",
        channel="nightly",
        min_source="0.1.0",
        prev_stop="0.2.0-nightly.20261207",
    )
    b1 = _manifest("0.1.1", channel="beta", min_source="0.1.0")
    catalog = ChannelIndex(
        generated_at="2026-12-08T12:00:00Z",
        channels={"stable": None, "beta": "0.1.1", "nightly": "0.2.0-nightly.20261208"},
        releases={"0.2.0-nightly.20261208": n1, "0.1.1": b1},
    )

    from_older = InstalledState(
        version="0.1.0",
        channel="nightly",
        backend_digest="",
        ui_digest="",
        alembic_revision="0009_usage_event_cost",
    )
    nightly_plan = resolve_upgrade_plan(from_older, catalog, channel="nightly")
    assert [step.to_version for step in nightly_plan.steps] == ["0.2.0-nightly.20261208"]

    from_nightly = InstalledState(
        version="0.2.0-nightly.20261208",
        channel="nightly",
        backend_digest=n1.images.backend,
        ui_digest=n1.images.ui,
        alembic_revision="0009_usage_event_cost",
    )
    back_to_beta = resolve_upgrade_plan(from_nightly, catalog, channel="beta")
    assert back_to_beta.requires_backup_restore_only is True
    assert back_to_beta.steps == []
