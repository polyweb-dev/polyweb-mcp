"""Isolated vault access, ownership, and update field-resolution tests."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    CredentialInstanceRead,
    CredentialOwnerScope,
    PermissionAction,
    ScopeType,
)
from polyweb.models.vault import PoolRate, VaultKeyUpdate
from polyweb.persistence.credentials import CredentialRepository, StoredVaultCredential
from polyweb.services.authorization import AuthorizationDenied
from polyweb.services.control_errors import ResourceInvalid, ResourceNotFound
from polyweb.services.vault_keys import (
    ResolvedVaultKeyUpdate,
    _owned,
    _require_vault,
    resolve_vault_key_update,
)


class _FakeSession:
    """Minimal session double capturing the row handed to ``add()``."""

    def __init__(self) -> None:
        self.added: list[object] = []
        self.flushed = False

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        self.flushed = True


def _stored_vault_key(
    *,
    label: str = "primary",
    overcommit: bool = True,
    contention_mode: str = "equal",
) -> StoredVaultCredential:
    user_id = uuid4()
    credential = CredentialInstanceRead(
        id=uuid4(),
        provider_type="tavily",
        owner_scope=CredentialOwnerScope.SYSTEM,
        owner_project_id=None,
        label=label,
        auth_mode="api_key",
        generation=1,
        status="active",
    )
    return StoredVaultCredential(
        credential=credential,
        owner_user_id=user_id,
        overcommit=overcommit,
        contention_mode=contention_mode,
    )


@pytest.mark.asyncio
async def test_vault_denies_user_without_live_admin_role() -> None:
    session = AsyncMock()
    user_id = uuid4()
    with patch("polyweb.services.vault_keys.ProjectRepository") as projects:
        projects.return_value.user_can_use_vault = AsyncMock(return_value=False)
        with pytest.raises(AuthorizationDenied) as error:
            await _require_vault(session, user_id)
        projects.assert_called_once_with(session)
        projects.return_value.user_can_use_vault.assert_awaited_once_with(user_id)
    decision = error.value.decision
    assert decision.allowed is False
    assert decision.reason == "vault access required"
    assert decision.required_permission is PermissionAction.SYSTEM_CREDENTIALS_MANAGE
    assert decision.scope_type is ScopeType.SYSTEM
    assert decision.scope_id == DEFAULT_INSTALLATION_ACCOUNT_ID


@pytest.mark.asyncio
async def test_vault_allows_user_with_live_admin_role() -> None:
    session = AsyncMock()
    user_id = uuid4()
    with patch("polyweb.services.vault_keys.ProjectRepository") as projects:
        projects.return_value.user_can_use_vault = AsyncMock(return_value=True)
        assert await _require_vault(session, user_id) is None
        projects.assert_called_once_with(session)
        projects.return_value.user_can_use_vault.assert_awaited_once_with(user_id)


@pytest.mark.asyncio
async def test_foreign_or_deleted_key_is_not_found() -> None:
    session = AsyncMock()
    user_id = uuid4()
    key_id = uuid4()
    with (
        patch("polyweb.services.vault_keys.ProjectRepository") as projects,
        patch("polyweb.services.vault_keys.CredentialRepository") as credentials,
    ):
        projects.return_value.user_can_use_vault = AsyncMock(return_value=True)
        credentials.return_value.get_owned = AsyncMock(return_value=None)
        with pytest.raises(ResourceNotFound, match=r"^credential is not available$"):
            await _owned(session, user_id, key_id)
        credentials.assert_called_once_with(session)
        credentials.return_value.get_owned.assert_awaited_once_with(user_id, key_id)


@pytest.mark.asyncio
async def test_owned_denies_without_querying_credentials() -> None:
    session = AsyncMock()
    user_id = uuid4()
    key_id = uuid4()
    with (
        patch("polyweb.services.vault_keys.ProjectRepository") as projects,
        patch("polyweb.services.vault_keys.CredentialRepository") as credentials,
    ):
        projects.return_value.user_can_use_vault = AsyncMock(return_value=False)
        with pytest.raises(AuthorizationDenied):
            await _owned(session, user_id, key_id)
        credentials.assert_not_called()


@pytest.mark.asyncio
async def test_owned_returns_matching_credential() -> None:
    session = AsyncMock()
    user_id = uuid4()
    key_id = uuid4()
    expected = _stored_vault_key()
    with (
        patch("polyweb.services.vault_keys.ProjectRepository") as projects,
        patch("polyweb.services.vault_keys.CredentialRepository") as credentials,
    ):
        projects.return_value.user_can_use_vault = AsyncMock(return_value=True)
        credentials.return_value.get_owned = AsyncMock(return_value=expected)
        actual = await _owned(session, user_id, key_id)
        assert actual is expected
        credentials.assert_called_once_with(session)
        credentials.return_value.get_owned.assert_awaited_once_with(user_id, key_id)


@pytest.mark.asyncio
async def test_insert_rejects_non_system_owner_user() -> None:
    """The vault SYSTEM+owner convention keeps project-private keys separate."""

    with pytest.raises(ValueError, match="vault credentials must be system scoped"):
        await CredentialRepository(_FakeSession()).insert_credential(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            provider_type="keenable",
            owner_scope=CredentialOwnerScope.PROJECT,
            owner_project_id=uuid4(),
            label="free-tier",
            auth_mode="keyless",
            created_by=uuid4(),
            owner_user_id=uuid4(),
        )


def test_resolve_vault_key_update_preserves_policy_and_skips_unset_capacity() -> None:
    strict_ratio = _stored_vault_key(overcommit=False, contention_mode="ratio")
    assert resolve_vault_key_update(strict_ratio, VaultKeyUpdate()) == ResolvedVaultKeyUpdate(
        update_capacity=False,
        capacity_rate=None,
        capacity_rate_window_seconds=None,
        label=None,
        overcommit=False,
        contention_mode="ratio",
    )

    permissive_equal = _stored_vault_key(overcommit=True, contention_mode="equal")
    assert resolve_vault_key_update(
        permissive_equal, VaultKeyUpdate(label=None)
    ) == ResolvedVaultKeyUpdate(
        update_capacity=False,
        capacity_rate=None,
        capacity_rate_window_seconds=None,
        label=None,
        overcommit=True,
        contention_mode="equal",
    )


def test_resolve_vault_key_update_handles_capacity_set_zero_unknown_and_clear() -> None:
    key = _stored_vault_key()

    explicit_rate = resolve_vault_key_update(
        key, VaultKeyUpdate(capacity=PoolRate(limit=25, window_seconds=30))
    )
    assert explicit_rate.update_capacity is True
    assert explicit_rate.capacity_rate == 25
    assert explicit_rate.capacity_rate_window_seconds == 30

    zero_rate = resolve_vault_key_update(
        key, VaultKeyUpdate(capacity=PoolRate(limit=0, window_seconds=7))
    )
    assert zero_rate.update_capacity is True
    assert zero_rate.capacity_rate == 0
    assert zero_rate.capacity_rate_window_seconds == 7

    unknown_limit = resolve_vault_key_update(
        key, VaultKeyUpdate(capacity=PoolRate(limit=None, window_seconds=19))
    )
    assert unknown_limit.update_capacity is True
    assert unknown_limit.capacity_rate is None
    assert unknown_limit.capacity_rate_window_seconds == 19

    cleared = resolve_vault_key_update(key, VaultKeyUpdate(capacity=None))
    assert cleared.update_capacity is True
    assert cleared.capacity_rate is None
    assert cleared.capacity_rate_window_seconds is None


def test_resolve_vault_key_update_validates_label_and_updates_policy() -> None:
    key = _stored_vault_key(overcommit=True, contention_mode="equal")

    updated = resolve_vault_key_update(
        key,
        VaultKeyUpdate(label="renamed-key", overcommit=False, contention_mode="ratio"),
    )
    assert updated == ResolvedVaultKeyUpdate(
        update_capacity=False,
        capacity_rate=None,
        capacity_rate_window_seconds=None,
        label="renamed-key",
        overcommit=False,
        contention_mode="ratio",
    )

    re_enabled = resolve_vault_key_update(
        _stored_vault_key(overcommit=False, contention_mode="ratio"),
        VaultKeyUpdate(overcommit=True, contention_mode="equal"),
    )
    assert re_enabled.overcommit is True
    assert re_enabled.contention_mode == "equal"

    for bad_label in ("bad\nlabel", "bad\x00label"):
        with pytest.raises(ResourceInvalid) as error:
            resolve_vault_key_update(key, VaultKeyUpdate(label=bad_label))
        assert error.value.code == "INVALID_LABEL"
        assert str(error.value) == "invalid credential label"


def test_legacy_over_30d_vault_key_details_remains_readable_and_label_updatable() -> None:
    from polyweb.models.provider_limits import MAX_RATE_WINDOW_SECONDS
    from polyweb.models.vault import VaultKeyDetails

    legacy_win = MAX_RATE_WINDOW_SECONDS + 86_400
    details = VaultKeyDetails(
        id=uuid4(),
        provider_type="tavily",
        label="legacy-key",
        auth_mode="api_key",
        status="active",
        generation=1,
        created_at="2026-01-01T00:00:00+00:00",
        capacity=PoolRate(limit=100, window_seconds=legacy_win),
        overcommit=True,
        contention_mode="equal",
        pool_count=1,
    )
    assert details.capacity is not None and details.capacity.window_seconds == legacy_win
    resolved = resolve_vault_key_update(_stored_vault_key(), VaultKeyUpdate(label="renamed"))
    assert resolved.update_capacity is False and resolved.label == "renamed"
