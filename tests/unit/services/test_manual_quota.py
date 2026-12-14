"""Unit tests for manual-quota reset-day resolution."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import cast
from uuid import UUID, uuid4

import pytest

from polyweb.infrastructure.secrets import ProviderName
from polyweb.models.credentials import CredentialOperation
from polyweb.models.projects import CredentialInstanceRead, CredentialOwnerScope
from polyweb.persistence.pools import StoredPoolLink
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.manual_quota import resolve_manual_reset_day

PROVIDER = ProviderName.KEENABLE
LEGACY_KEY = f"manual_quota:{PROVIDER.value}"


@dataclass
class _FakeRepository:
    """In-memory repository double exercising manual_quota without SQLite."""

    settings: dict[str, object] = field(default_factory=dict)
    credentials: list[CredentialInstanceRead] = field(default_factory=list)
    links: list[StoredPoolLink] = field(default_factory=list)
    session_errors: list[Exception | None] = field(default_factory=list)
    setting_error: Exception | None = None
    _session_calls: int = 0

    async def get_runtime_setting(self, key: str) -> object:
        if self.setting_error is not None:
            raise self.setting_error
        return self.settings.get(key)

    @asynccontextmanager
    async def session(self) -> AsyncIterator["_FakeRepository"]:
        idx = self._session_calls
        self._session_calls += 1
        if idx < len(self.session_errors) and self.session_errors[idx] is not None:
            raise cast(Exception, self.session_errors[idx])
        yield self

    async def list_active_for_provider(
        self, *, account_id: UUID, provider_type: str
    ) -> list[CredentialInstanceRead]:
        del account_id
        return [c for c in self.credentials if c.provider_type == provider_type]

    async def links_for_credentials(self, *, credential_ids: set[UUID]) -> list[StoredPoolLink]:
        return [link for link in self.links if link.credential_id in credential_ids]


@pytest.fixture(autouse=True)
def _patch_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("polyweb.services.manual_quota.CredentialRepository", lambda s: s)
    monkeypatch.setattr("polyweb.services.manual_quota.UpstreamPoolRepository", lambda s: s)


def _cred(cred_id: UUID | None = None) -> CredentialInstanceRead:
    return CredentialInstanceRead(
        id=cred_id or uuid4(),
        provider_type=PROVIDER.value,
        owner_scope=CredentialOwnerScope.SYSTEM,
        owner_project_id=None,
        label="key",
        auth_mode="api_key",
        generation=1,
        status="active",
    )


def _link(
    cred_id: UUID, pool_id: UUID, *, op: CredentialOperation = CredentialOperation.SEARCH
) -> StoredPoolLink:
    return StoredPoolLink(
        credential_id=cred_id,
        operation=op,
        pool_id=pool_id,
        provider_type=PROVIDER.value,
        version=1,
    )


def _payload(
    day: int = 15,
    *,
    start: str | None = None,
    end: str | None = None,
    cred_id: UUID | None = None,
    pool_id: UUID | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {
        "billing_start": start or f"2026-03-{day:02d}",
        "billing_end": end or f"2026-04-{day:02d}",
        "allowance": "100000",
        "current_usage": "0",
        "note": None,
        "updated_at": "2026-03-15T00:00:00+00:00",
    }
    if cred_id is not None:
        body["credential_id"] = str(cred_id)
    if pool_id is not None:
        body["pool_id"] = str(pool_id)
    return body


async def _resolve(
    repo: _FakeRepository | None, *, cred_id: UUID | None = None, pool_id: UUID | None = None
) -> int | None:
    return await resolve_manual_reset_day(
        cast(SQLiteRepository | None, repo), PROVIDER, credential_id=cred_id, pool_id=pool_id
    )


async def test_direct_scoped_setting_hits_pool_and_credential_with_pool_precedence() -> None:
    cred_id, pool_id = uuid4(), uuid4()
    repo = _FakeRepository(
        settings={
            f"{LEGACY_KEY}#cred:{cred_id}": _payload(
                start="2026-02-28", end="2026-03-31", cred_id=cred_id
            ),
            f"{LEGACY_KEY}#pool:{pool_id}": _payload(12, pool_id=pool_id),
        }
    )
    assert await _resolve(repo, cred_id=cred_id) == 31
    assert await _resolve(repo, pool_id=pool_id) == 12
    assert await _resolve(repo, cred_id=cred_id, pool_id=pool_id) == 12


@pytest.mark.parametrize(
    "corrupt_direct",
    [
        pytest.param("not-a-dict", id="non-dict"),
        pytest.param(
            {"billing_start": "bad-date", "updated_at": "2026-03-15T00:00:00+00:00"},
            id="invalid-date",
        ),
        pytest.param({**_payload(), "updated_at": None}, id="missing-updated-at"),
    ],
)
async def test_invalid_direct_setting_falls_through_to_scoped_lookup(
    corrupt_direct: object,
) -> None:
    cred, pool_id = _cred(), uuid4()
    repo = _FakeRepository(
        credentials=[cred],
        links=[_link(cred.id, pool_id)],
        settings={
            f"{LEGACY_KEY}#cred:{cred.id}": corrupt_direct,
            f"{LEGACY_KEY}#pool:{pool_id}": _payload(19, pool_id=pool_id),
        },
    )
    assert await _resolve(repo, cred_id=cred.id) == 19


async def test_unscoped_lookup_uses_inferred_owner_or_provider_record() -> None:
    cred1, cred2 = _cred(), _cred()
    single = _FakeRepository(
        credentials=[cred1],
        settings={f"{LEGACY_KEY}#cred:{cred1.id}": _payload(7, cred_id=cred1.id)},
    )
    assert await _resolve(single) == 7

    assert (
        await _resolve(_FakeRepository(credentials=[cred1], settings={LEGACY_KEY: _payload(11)}))
        == 11
    )

    multi = _FakeRepository(
        credentials=[cred1, cred2],
        settings={
            f"{LEGACY_KEY}#cred:{cred1.id}": _payload(7, cred_id=cred1.id),
            LEGACY_KEY: _payload(22),
        },
    )
    assert await _resolve(multi) == 22
    multi.settings.pop(LEGACY_KEY)
    assert await _resolve(multi) is None

    scope_err = _FakeRepository(
        credentials=[cred1],
        session_errors=[RuntimeError("session unavailable")],
        settings={LEGACY_KEY: _payload(25)},
    )
    assert await _resolve(scope_err) == 25


async def test_explicit_scope_lookup_distinguishes_only_owner_vs_multi_owner() -> None:
    cred1, cred2, pool1, pool2 = _cred(), _cred(), uuid4(), uuid4()

    linked = _FakeRepository(
        credentials=[cred1],
        links=[_link(cred1.id, pool1)],
        settings={f"{LEGACY_KEY}#pool:{pool1}": _payload(9, pool_id=pool1)},
    )
    assert await _resolve(linked, cred_id=cred1.id) == 9
    assert (
        await _resolve(
            _FakeRepository(credentials=[cred1], settings={LEGACY_KEY: _payload(14)}),
            cred_id=cred1.id,
        )
        == 14
    )

    multi_untagged = _FakeRepository(
        credentials=[cred1, cred2],
        links=[_link(cred1.id, pool1), _link(cred2.id, pool2)],
        settings={LEGACY_KEY: _payload(14)},
    )
    assert await _resolve(multi_untagged, cred_id=cred1.id) is None
    assert await _resolve(multi_untagged, pool_id=pool1) is None

    multi_tagged = _FakeRepository(
        credentials=[cred1, cred2],
        links=[_link(cred1.id, pool1), _link(cred2.id, pool2)],
        settings={LEGACY_KEY: _payload(18, pool_id=pool1)},
    )
    assert await _resolve(multi_tagged, pool_id=pool1) == 18
    assert await _resolve(multi_tagged, cred_id=cred1.id, pool_id=pool1) == 18
    assert await _resolve(multi_tagged, pool_id=pool2) is None


_C1, _C2, _P1, _P2 = uuid4(), uuid4(), uuid4(), uuid4()


@pytest.mark.parametrize(
    ("query_cred", "query_pool", "legacy_value", "expected"),
    [
        pytest.param(_C1, None, None, None, id="missing-legacy"),
        pytest.param(_C1, None, "corrupt", None, id="non-dict-legacy"),
        pytest.param(
            _C1,
            None,
            {"billing_start": "bad", "updated_at": "2026-03-15T00:00:00+00:00"},
            None,
            id="unparseable-legacy",
        ),
        pytest.param(None, _P1, _payload(16, pool_id=_P1), 16, id="pool-match"),
        pytest.param(_C1, _P1, _payload(16, pool_id=_P1), 16, id="pool-and-cred-match-pool"),
        pytest.param(None, _P1, _payload(16, pool_id=_P2), None, id="pool-mismatch"),
        pytest.param(None, _P1, _payload(16, cred_id=_C1), None, id="pool-query-with-cred-legacy"),
        pytest.param(_C1, _P1, _payload(16, cred_id=_C1), None, id="cred-pool-query-cred-legacy"),
        pytest.param(_C1, None, _payload(21, cred_id=_C1), 21, id="cred-match-without-pool"),
        pytest.param(_C1, None, _payload(21, cred_id=_C1, pool_id=_P1), None, id="cred-with-pool"),
        pytest.param(_C1, None, _payload(21, cred_id=_C2), None, id="cred-mismatch"),
        pytest.param(_C1, None, _payload(21), None, id="cred-query-untagged-legacy"),
    ],
)
async def test_scope_error_falls_back_to_matching_legacy_record(
    query_cred: UUID | None, query_pool: UUID | None, legacy_value: object, expected: int | None
) -> None:
    repo = _FakeRepository(settings={} if legacy_value is None else {LEGACY_KEY: legacy_value})
    assert await _resolve(repo, cred_id=query_cred, pool_id=query_pool) == expected


async def test_multi_pool_credential_scope_error_uses_legacy_fallback() -> None:
    cred, pool1, pool2 = _cred(), uuid4(), uuid4()
    repo = _FakeRepository(
        credentials=[cred],
        links=[
            _link(cred.id, pool1, op=CredentialOperation.SEARCH),
            _link(cred.id, pool2, op=CredentialOperation.FETCH),
        ],
        settings={LEGACY_KEY: _payload(23, cred_id=cred.id)},
    )
    assert await _resolve(repo, cred_id=cred.id) == 23


async def test_storage_and_scope_errors_return_none_gracefully() -> None:
    assert await _resolve(None) is None
    assert await _resolve(None, cred_id=uuid4(), pool_id=uuid4()) is None

    cred_id = uuid4()
    legacy = {LEGACY_KEY: _payload(17, cred_id=cred_id)}

    broken = _FakeRepository(credentials=[_cred(cred_id)], setting_error=RuntimeError("db read"))
    assert await _resolve(broken, cred_id=cred_id) is None

    all_fail = _FakeRepository(
        session_errors=[RuntimeError("db locked"), RuntimeError("db locked")], settings=legacy
    )
    assert await _resolve(all_fail, cred_id=cred_id) is None

    explicit_fails = _FakeRepository(
        credentials=[_cred(cred_id)],
        session_errors=[None, RuntimeError("transient sqlite error")],
        settings=legacy,
    )
    assert await _resolve(explicit_fails, cred_id=cred_id) is None
