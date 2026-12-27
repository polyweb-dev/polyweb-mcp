"""Administrative provider connection probe over injected or leased adapters.

In injected-adapter compositions (e.g. offline tests with prebuilt adapters in
``app.state._routes``), an unscoped probe calls the injected adapter directly.
In owned composition, ``app.state._routes`` is empty and per-credential
adapters are constructed lazily by :class:`ExecutionService`: this module
resolves the selected active credential (keyed, OAuth, or keyless), leases its
adapter through :meth:`ExecutionService._lease_adapter`, executes
:meth:`ProviderAdapter.health`, and always releases the lease in ``finally``.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.provider_config import ProviderConfigError
from polyweb.infrastructure.logging import redact_secrets
from polyweb.infrastructure.secrets import KEYLESS_PROVIDER_TYPES, ProviderName
from polyweb.models.contracts import HealthStatus, ProviderHealth, ProviderTestResponse
from polyweb.models.execution_failures import (
    ExecutionAuthorityUnavailable,
    ExecutionError,
    ExecutionQueueExpired,
    ExecutionQueueSaturated,
)
from polyweb.models.projects import CredentialInstanceRead
from polyweb.persistence.credentials import CredentialRepository
from polyweb.persistence.key_pools import KeyPoolRepository
from polyweb.persistence.pools import UpstreamPoolRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services.credentials import CredentialStorageUnavailable, ResolvedCredential
from polyweb.services.execution import ExecutionService
from polyweb.services.pool_materializer import keyless_credential_id
from polyweb.services.projects import ProjectStorageUnavailable
from polyweb.services.provider_runtime import effective_config_for_name


class ProviderProbeScopeError(ValueError):
    """The requested key or pool scope is invalid for this provider."""


class ProviderProbeUnavailable(RuntimeError):
    """No usable credential or adapter is available to probe this provider."""


def _elapsed_ms(started_at: float) -> int:
    """Return whole milliseconds elapsed since ``started_at`` (never negative)."""

    return int((time.perf_counter() - started_at) * 1000)


def _no_adapter_detail(provider: str) -> str:
    """Return the actionable 503 detail for an unconfigured provider."""

    return (
        f"provider {provider} has no configured credential to probe; "
        "add a credential in the vault before testing"
    )


def _probe_detail(status: HealthStatus) -> str | None:
    """Return the explanatory detail for an unproven or failed probe."""

    if status is HealthStatus.UNKNOWN:
        return (
            "provider health is unknown: no live connectivity probe is implemented for this adapter"
        )
    if status is HealthStatus.UNAVAILABLE:
        return "provider reported unavailable: the endpoint is not reachable"
    return None


def _observation_detail(
    observation: ProviderHealth, *, secrets: tuple[str, ...] = ()
) -> str | None:
    """Return the redacted observation message or the default status explanation."""

    if observation.message:
        return redact_secrets(observation.message, secrets=secrets)
    return _probe_detail(observation.status)


def _secrets_for_redaction(credential: ResolvedCredential) -> tuple[str, ...]:
    """Return non-empty secret strings that must never appear in probe output."""

    if credential.auth_mode == "keyless":
        return ()
    value = credential.secret.get_secret_value()
    return (value,) if value else ()


def _credential_rank(credential: CredentialInstanceRead, public_keyless_id: UUID | None) -> int:
    """Rank credentials: keyed/OAuth first, owned keyless next, public keyless last."""

    if credential.auth_mode != "keyless":
        return 0
    if public_keyless_id is not None and credential.id == public_keyless_id:
        return 2
    return 1


def _ordered_candidates(
    credentials: Sequence[CredentialInstanceRead], provider: ProviderName
) -> list[CredentialInstanceRead]:
    """Order active provider credentials deterministically without losing creation order."""

    public_id = (
        UUID(keyless_credential_id(provider.value))
        if provider.value in KEYLESS_PROVIDER_TYPES
        else None
    )
    return sorted(credentials, key=lambda item: _credential_rank(item, public_id))


async def _pool_candidates(
    session: AsyncSession,
    credentials: Sequence[CredentialInstanceRead],
    provider: ProviderName,
    pool_id: UUID,
) -> list[CredentialInstanceRead]:
    """Resolve active credentials belonging to one vault key pool or shared upstream pool."""

    key_pool = await KeyPoolRepository(session).get(pool_id)
    if key_pool is not None and key_pool.provider_type == provider.value:
        members = [item for item in credentials if item.id == key_pool.credential_id]
        if members:
            return members
    links = await UpstreamPoolRepository(session).links_for_credentials(
        credential_ids={item.id for item in credentials}
    )
    linked_ids = {link.credential_id for link in links if link.pool_id == pool_id}
    members = [item for item in credentials if item.id in linked_ids]
    if not members:
        raise ProviderProbeScopeError("the pool holds no active credential of this provider")
    return _ordered_candidates(members, provider)


async def _select_candidates(
    session: AsyncSession,
    credentials: Sequence[CredentialInstanceRead],
    provider: ProviderName,
    *,
    credential_id: UUID | None,
    pool_id: UUID | None,
) -> list[CredentialInstanceRead]:
    """Narrow active credentials to the explicitly named key or pool, or rank all."""

    if credential_id is not None:
        match = next((item for item in credentials if item.id == credential_id), None)
        if match is None:
            raise ProviderProbeScopeError("the key is not an active key of this provider")
        return [match]
    if pool_id is not None:
        return await _pool_candidates(session, credentials, provider, pool_id)
    return _ordered_candidates(credentials, provider)


def _missing_material_detail(
    provider: ProviderName, *, credential_id: UUID | None, pool_id: UUID | None
) -> str:
    """Return an accurate 503 detail when active credentials have no usable secret."""

    if credential_id is not None:
        return f"credential {credential_id} for provider {provider.value} has no usable secret"
    if pool_id is not None:
        return f"pool {pool_id} for provider {provider.value} has no usable credential secret"
    return _no_adapter_detail(provider.value)


async def _resolve_probe_credential(
    execution: ExecutionService,
    provider: ProviderName,
    *,
    credential_id: UUID | None,
    pool_id: UUID | None,
) -> ResolvedCredential:
    """Resolve the first active credential with loadable material for ``provider``."""

    try:
        async with execution.repository.session() as session:
            await begin_read_snapshot(session)
            credentials = await CredentialRepository(session).list_active_for_provider(
                account_id=execution.account_id,
                provider_type=provider.value,
            )
            candidates = await _select_candidates(
                session,
                credentials,
                provider,
                credential_id=credential_id,
                pool_id=pool_id,
            )
            for candidate in candidates:
                resolved = await execution.credentials.load_credential_material(session, candidate)
                if resolved is not None:
                    return resolved
    except (OperationalError, CredentialStorageUnavailable, ProjectStorageUnavailable):
        raise ProviderProbeUnavailable("the credential store is unavailable") from None
    raise ProviderProbeUnavailable(
        _missing_material_detail(provider, credential_id=credential_id, pool_id=pool_id)
    )


async def _run_health_probe(
    provider: ProviderName,
    adapter: ProviderAdapter,
    *,
    secrets: tuple[str, ...] = (),
) -> ProviderTestResponse:
    """Run ``adapter.health()`` and project its result into ``ProviderTestResponse``."""

    started_at = time.perf_counter()
    try:
        observation = await adapter.health()
    except Exception as exc:
        return ProviderTestResponse(
            provider=provider.value,
            ok=False,
            status=HealthStatus.UNAVAILABLE,
            latency_ms=_elapsed_ms(started_at),
            detail=redact_secrets(str(exc), secrets=secrets) or "health probe failed",
            checked_at=datetime.now(UTC),
        )
    return ProviderTestResponse(
        provider=provider.value,
        ok=observation.status is not HealthStatus.UNAVAILABLE,
        status=observation.status,
        latency_ms=_elapsed_ms(started_at),
        detail=_observation_detail(observation, secrets=secrets),
        checked_at=observation.checked_at,
    )


async def _run_probe_with_slot(
    provider: ProviderName,
    adapter: ProviderAdapter,
    *,
    execution: ExecutionService | None,
    secrets: tuple[str, ...] = (),
) -> ProviderTestResponse:
    """Execute ``adapter.health()`` under the provider-wide concurrency slot when applicable."""

    if execution is None or provider is not ProviderName.SCRAPECREATORS:
        return await _run_health_probe(provider, adapter, secrets=secrets)
    try:
        async with execution.provider_concurrency_slot(provider.value):
            return await _run_health_probe(provider, adapter, secrets=secrets)
    except (
        ExecutionAuthorityUnavailable,
        ExecutionQueueExpired,
        ExecutionQueueSaturated,
    ) as error:
        raise ProviderProbeUnavailable(error.detail) from None


async def _save_health(
    repo: SQLiteRepository | None, r: ProviderTestResponse, cid: UUID | None = None
) -> ProviderTestResponse:
    if repo is not None:
        with suppress(Exception):
            p, st, ts, d = r.provider, r.status, r.checked_at, r.detail
            obs = ProviderHealth(provider=p, status=st, checked_at=ts, message=d)
            await repo.record_health(obs, credential_id=cid)
    return r


async def probe_provider_connection(
    provider: ProviderName,
    *,
    routes: Sequence[ProviderAdapter],
    execution: ExecutionService | None,
    repository: SQLiteRepository | None = None,
    credential_id: UUID | None = None,
    pool_id: UUID | None = None,
) -> ProviderTestResponse:
    """Probe ``provider`` via an injected adapter or a credential-leased adapter."""

    if credential_id is not None and pool_id is not None:
        raise ProviderProbeScopeError("name either a key or a pool, not both")
    repo = repository or (execution.repository if execution else None)
    if credential_id is None and pool_id is None:
        injected = next((route for route in routes if route.name == provider.value), None)
        if injected is not None:
            res = await _run_probe_with_slot(provider, injected, execution=execution)
            return await _save_health(repo, res)
    if execution is None:
        if credential_id is not None or pool_id is not None:
            raise ProviderProbeScopeError("no credential store is available")
        raise ProviderProbeUnavailable(_no_adapter_detail(provider.value))

    credential = await _resolve_probe_credential(
        execution, provider, credential_id=credential_id, pool_id=pool_id
    )
    secrets = _secrets_for_redaction(credential)
    try:
        config = await effective_config_for_name(execution.repository, provider.value, strict=True)
        lease = await execution._lease_adapter(credential, config)
    except (
        ExecutionError,
        ExecutionAuthorityUnavailable,
        ProviderConfigError,
        CredentialStorageUnavailable,
        ProjectStorageUnavailable,
    ) as error:
        detail = redact_secrets(str(error), secrets=secrets) or _no_adapter_detail(provider.value)
        raise ProviderProbeUnavailable(detail) from None

    try:
        res = await _run_probe_with_slot(
            provider, lease.adapter, execution=execution, secrets=secrets
        )
    finally:
        lease.release()
    return await _save_health(repo, res, credential.credential_id)
