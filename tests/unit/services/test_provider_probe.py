"""Unit tests for administrative provider connection probing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from polyweb.infrastructure.secrets import ProviderName
from polyweb.models.contracts import HealthStatus, ProviderHealth
from polyweb.models.credentials import CredentialOperation, CredentialStatus
from polyweb.models.execution_failures import ExecutionAuthorityUnavailable
from polyweb.models.projects import CredentialInstanceRead, CredentialOwnerScope
from polyweb.services.credentials import ResolvedCredential
from polyweb.services.pool_materializer import keyless_credential_id
from polyweb.services.provider_probe import (
    ProviderProbeScopeError,
    ProviderProbeUnavailable,
    _observation_detail,
    _ordered_candidates,
    probe_provider_connection,
)


class _ProbeStub:
    def __init__(
        self,
        name: str,
        *,
        status: HealthStatus = HealthStatus.HEALTHY,
        message: str | None = None,
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self._status = status
        self._message = message
        self._error = error

    async def health(self) -> ProviderHealth:
        if self._error is not None:
            raise self._error
        return ProviderHealth(
            provider=self.name,
            status=self._status,
            checked_at=datetime.now(UTC),
            message=self._message,
        )


def _cred(provider: str, *, auth_mode: str = "api_key", cred_id: UUID | None = None) -> Any:
    return CredentialInstanceRead(
        id=cred_id or uuid4(),
        provider_type=provider,
        owner_scope=CredentialOwnerScope.SYSTEM,
        owner_project_id=None,
        label="test",
        auth_mode=auth_mode,
        generation=1,
        status=CredentialStatus.ACTIVE,
    )


def test_ordered_candidates_and_observation_detail() -> None:
    public_id = UUID(keyless_credential_id("keenable"))
    public_cred = _cred("keenable", auth_mode="keyless", cred_id=public_id)
    owned_keyless = _cred("keenable", auth_mode="keyless")
    keyed = _cred("keenable", auth_mode="api_key")
    oauth = _cred("keenable", auth_mode="oauth")
    ordered = _ordered_candidates([public_cred, owned_keyless, keyed, oauth], ProviderName.KEENABLE)
    assert [c.id for c in ordered] == [keyed.id, oauth.id, owned_keyless.id, public_cred.id]

    now = datetime.now(UTC)
    redacted = ProviderHealth(
        provider="exa", status=HealthStatus.UNAVAILABLE, checked_at=now, message="bad secret-1"
    )
    assert _observation_detail(redacted, secrets=("secret-1",)) == "bad [REDACTED]"
    assert (
        "unknown"
        in (
            _observation_detail(
                ProviderHealth(provider="exa", status=HealthStatus.UNKNOWN, checked_at=now)
            )
            or ""
        ).lower()
    )
    assert (
        "unavailable"
        in (
            _observation_detail(
                ProviderHealth(provider="exa", status=HealthStatus.UNAVAILABLE, checked_at=now)
            )
            or ""
        ).lower()
    )
    assert (
        _observation_detail(
            ProviderHealth(provider="exa", status=HealthStatus.HEALTHY, checked_at=now)
        )
        is None
    )


async def test_probe_scope_validation_injected_fallback_and_lease_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injected: Any = _ProbeStub("exa", status=HealthStatus.HEALTHY)
    assert (
        await probe_provider_connection(ProviderName.EXA, routes=[injected], execution=None)
    ).ok is True

    with pytest.raises(ProviderProbeScopeError, match="not both"):
        await probe_provider_connection(
            ProviderName.EXA, routes=[], execution=None, credential_id=uuid4(), pool_id=uuid4()
        )
    with pytest.raises(ProviderProbeUnavailable, match="exa"):
        await probe_provider_connection(ProviderName.EXA, routes=[], execution=None)
    with pytest.raises(ProviderProbeScopeError, match="credential store"):
        await probe_provider_connection(
            ProviderName.EXA, routes=[injected], execution=None, credential_id=uuid4()
        )

    secret_value = "unit-secret-9999"
    resolved = ResolvedCredential(
        credential_id=uuid4(),
        provider_type="exa",
        generation=1,
        permitted_operations=frozenset({CredentialOperation.SEARCH}),
        secret=SecretStr(secret_value),
        auth_mode="api_key",
    )

    async def _fake_resolve(*_args: Any, **_kwargs: Any) -> ResolvedCredential:
        return resolved

    async def _fake_config(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("polyweb.services.provider_probe._resolve_probe_credential", _fake_resolve)
    monkeypatch.setattr("polyweb.services.provider_probe.effective_config_for_name", _fake_config)

    @dataclass
    class _Lease:
        adapter: Any
        released: int = 0

        def release(self) -> None:
            self.released += 1

    class _Exec:
        repository = None

        def __init__(self, lease: _Lease | None, error: Exception | None = None) -> None:
            self._lease, self._error = lease, error

        async def _lease_adapter(self, _cred: Any, _cfg: Any) -> _Lease:
            if self._error is not None:
                raise self._error
            assert self._lease is not None
            return self._lease

    lease_ok = _Lease(_ProbeStub("exa", status=HealthStatus.HEALTHY))
    ok = await probe_provider_connection(
        ProviderName.EXA,
        routes=[],
        execution=_Exec(lease_ok),  # type: ignore[arg-type]
    )
    assert ok.ok is True and ok.status is HealthStatus.HEALTHY and lease_ok.released == 1

    lease_err = _Lease(_ProbeStub("exa", error=RuntimeError(f"vendor 401 for {secret_value}")))
    failed = await probe_provider_connection(
        ProviderName.EXA,
        routes=[],
        execution=_Exec(lease_err),  # type: ignore[arg-type]
    )
    assert failed.ok is False and failed.status is HealthStatus.UNAVAILABLE
    assert secret_value not in (failed.detail or "") and lease_err.released == 1

    with pytest.raises(ProviderProbeUnavailable, match="stopped"):
        await probe_provider_connection(
            ProviderName.EXA,
            routes=[],
            execution=_Exec(None, ExecutionAuthorityUnavailable("stopped")),  # type: ignore[arg-type]
        )
