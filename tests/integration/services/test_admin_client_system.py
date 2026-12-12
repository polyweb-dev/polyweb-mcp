"""End-to-end integration tests for AdminSystemClient against real FastAPI and SQLite."""

import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from decimal import Decimal as D
from uuid import uuid4

import httpx
import pytest

from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import ProviderConfigUpdate as PCU
from polyweb.models import contracts as mc
from polyweb.models import observability as mo
from polyweb.models import projects as mp
from polyweb.models import provider_limits as ml
from polyweb.models import quota_api as mq
from polyweb.models import release as mr
from polyweb.models import retention as mt
from polyweb.models import settings as ms
from polyweb.models.client import ClientErrorCode as E
from polyweb.models.schema_enums import RetentionDataClass as RDC
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import PolywebApiClient, PolywebClientError
from tests.fixtures.auth import TEMP_PASSWORD, create_temp_user, temp_email


async def _err(coro) -> E:
    with pytest.raises(PolywebClientError) as ei:
        await coro
    return ei.value.payload.code


async def test_admin_system_client_e2e(tmp_path, auth_secret, monkeypatch):
    keep = {"POLYWEB_AUTH_JWT_SECRET", "POLYWEB_PROVIDER_MOCK_URL"}
    for k in [k for k in os.environ if k.startswith("POLYWEB_") and k not in keep]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POLYWEB_UPDATER_URL", "")
    monkeypatch.setenv("POLYWEB_UPDATER_HMAC_SECRET", "")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "admin-system-int-test-key")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "master.key"))
    get_settings.cache_clear()
    async with AsyncExitStack() as st:
        st.callback(get_settings.cache_clear)
        repo = await SQLiteRepository.open(tmp_path / "admin-sys.db")
        st.push_async_callback(repo.close)
        app = create_app([], repository=repo)
        await st.enter_async_context(app.router.lifespan_context(app))
        tx, base = httpx.ASGITransport(app=app), "http://127.0.0.1:8201"
        au = await create_temp_user(repo, temp_email("sadm"), system_admin=True)
        mu = await create_temp_user(repo, temp_email("smem"), system_admin=False)
        async with PolywebApiClient(base, transport=tx) as anon:
            at = (await anon.login(au.email, TEMP_PASSWORD, persist=False)).access_token
            mtok = (await anon.login(mu.email, TEMP_PASSWORD, persist=False)).access_token

        def mk(t):
            return AdminApiClient(PolywebApiClient(base, bearer_token=t, transport=tx))

        def keyed(lim):
            return next(a for a in lim.auths if a.auth_mode is ml.AuthMode.KEYED)

        adm, mem = await st.enter_async_context(mk(at)), await st.enter_async_context(mk(mtok))
        P, X, mX, PC = adm.projects, adm.system, mem.system, mp.ProjectCreate
        AM, LO = ml.AuthMode.KEYED, ml.LimitOperation.SEARCH
        p1, p2 = await P.create_project(PC(name="One")), await P.create_project(PC(name="Two"))
        d1 = ("list_provider_prices", "list_providers", "get_routing_config", "get_system_settings")
        for m in (*d1, "get_system_stats", "get_system_dashboard", "get_system_update_plan"):
            assert await _err(getattr(mX, m)()) is E.FORBIDDEN
        for m in ("get_provider_limits", "list_vault_key_usage"):
            assert await _err(getattr(mX, m)("exa")) is E.FORBIDDEN
        assert await _err(mX.get_project_settings(p1.id)) is E.NOT_FOUND
        assert (await mX.get_system_version()).version
        await P.add_member(p1.id, mp.ProjectMemberAdd(user_id=mu.id))
        mps = mX.get_project_settings
        assert len(await mX.list_provider_prices()) >= 8 and (await mps(p1.id)).project_id == p1.id
        rs, rreq = mp.RoutingSettings(max_attempts=4), mt.RetentionRunRequest(data_class=RDC.TRACES)
        psu = ms.ProjectSettingsUpdate(expected_revision=0, routing=rs)
        for co in (mX.put_project_settings(p1.id, psu), mX.run_project_retention(p1.id, rreq)):
            assert await _err(co) is E.FORBIDDEN
        assert len(await X.list_provider_prices()) >= 8 and len(await X.list_providers()) >= 8
        assert (await X.get_provider("exa")).provider_id == "exa"
        assert not (await X.patch_provider("exa", PCU(enabled=False))).enabled
        assert (await X.patch_provider("exa", PCU(enabled=True))).enabled
        assert (await X.reset_circuit_breaker("exa")).state is mc.BreakerState.CLOSED
        rc = await X.put_routing_config(mc.RoutingConfigUpdate(max_attempts=5))
        assert rc.max_attempts == 5 and (await X.get_routing_config()).max_attempts == 5
        mq_d = dict(billing_start="2026-12-01", billing_end="2027-01-01", allowance=50)
        gm = X.get_manual_quota
        mqu = mc.ManualQuotaUpdate.model_validate(mq_d | {"current_usage": 10})
        assert await gm("brave") is None
        assert (await X.put_manual_quota("brave", mqu)).remaining == D(40)
        assert (got := await gm("brave")) and got.allowance == D(50)
        assert await X.delete_manual_quota("brave") is None and await gm("brave") is None
        k1 = keyed(await X.get_provider_limits("exa"))
        assert k1.search is not None
        lr_d = dict(provider="exa", auth_mode=AM, operation=LO, version=k1.search.version)
        lru = ml.LimitRecordUpdate(**lr_d, plan_name="Pro")
        bud = mq.USDBudgetPayload(search_usd=D(10))
        l2 = keyed(await X.patch_provider_limit("exa", "keyed", "search", lru))
        l3 = keyed(await X.put_usd_budget("exa", "keyed", bud))
        assert l2.search.plan_name == "Pro" and l3.grants.search_granted_usd == D(10)
        hist = await X.get_limit_history("exa", auth_mode="keyed", limit=10)
        assert any(ev.reason == "grant" for ev in hist.events)
        lku = X.list_vault_key_usage
        assert (await X.sync_provider_limits("exa")).status == "skipped" and await lku("exa") == []
        sys0, srd = await X.get_system_settings(), ms.SystemRoutingDefaults(max_attempts=6)
        su = ms.SystemSettingsUpdate(expected_revision=sys0.revision, routing=srd)
        sys1, ps1 = await X.put_system_settings(su), await X.put_project_settings(p1.id, psu)
        assert sys1.revision == 1 and sys1.routing.max_attempts == 6 and ps1.project_revision == 1
        t_rev = (await X.get_project_settings(p2.id)).project_revision
        cp_d = dict(source_project_id=p1.id, expected_source_revision=1)
        cp_d |= dict(expected_target_revision=t_rev, expected_system_revision=sys1.revision)
        creq = ms.SettingsCopyRequest(**cp_d)
        for fn in (X.preview_settings_copy, X.apply_settings_copy):
            assert (await fn(p2.id, creq)).target.effective_settings["routing.max_attempts"] == 4
        now, AT = datetime.now(UTC), mo.ActorType.HUMAN
        attr = mo.ExecutionAttribution(project_id=p1.id, actor_type=AT, actor_id=au.id)
        ev_d = dict(provider="exa", operation=mc.UsageOperation.SEARCH, units=D(1), observed_at=now)
        await repo.record_usage(mc.UsageEvent(**ev_d), attribution=attr)
        sn_d = dict(provider="exa", source=mc.QuotaSource.OBSERVED, remaining=D(10), limit=D(100))
        sn_d |= dict(unit_kind=mc.UnitKind.USD, observed_at=now, metadata={"window": "month"})
        await repo.record_quota(mc.QuotaSnapshot(**sn_d))
        assert (await X.list_project_traces(p1.id, limit=10)).items == []
        for fn in (X.get_project_usage, X.get_project_dashboard):
            assert (await fn(p1.id, limit=10)).totals[0].provider == "exa"
        q0 = (await X.get_system_stats(limit=10)).latest_quota[0]
        assert q0.remaining_percent == D("10.0") and q0.window == "month"
        assert len((await X.get_system_dashboard(limit=10)).provider_limits) >= 8
        assert (await X.run_project_retention(p1.id, rreq)).deleted_rows == 0
        ver, plan = await X.get_system_version(), await X.get_system_update_plan(channel="stable")
        assert not plan.updater_configured and plan.installed.version == ver.version
        upd = mr.StartUpdateRequest(target_version="1.2.3")
        for co, code in (
            (X.test_provider("exa"), E.SERVICE_UNAVAILABLE),
            (X.sync_vault_key_limits("exa", uuid4()), E.NOT_FOUND),
            (X.get_project_trace(p1.id, "a" * 32), E.NOT_FOUND),
            (X.start_system_update(upd), E.SERVICE_UNAVAILABLE),
        ):
            assert await _err(co) is code
