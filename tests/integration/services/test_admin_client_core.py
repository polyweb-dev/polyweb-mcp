"""End-to-end integration tests for AdminApiClient against real FastAPI and SQLite."""

import os
from contextlib import AsyncExitStack

import httpx
import pytest
from pydantic import SecretStr as S

from polyweb.configuration.config import get_settings
from polyweb.models import credentials, project_routing, projects, vault
from polyweb.models.client import ClientErrorCode as E
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import PolywebApiClient, PolywebClientError
from polyweb.services.credentials import credential_secret_slot as _slot
from tests.fixtures.auth import TEMP_PASSWORD, create_temp_user, temp_email


async def _err(coro) -> PolywebClientError:
    with pytest.raises(PolywebClientError) as ei:
        await coro
    return ei.value


async def test_admin_client_e2e(tmp_path, auth_secret, monkeypatch):
    mp, mv, mc, mr = projects, vault, credentials, project_routing
    keep = {"POLYWEB_AUTH_JWT_SECRET", "POLYWEB_PROVIDER_MOCK_URL"}
    for k in [k for k in os.environ if k.startswith("POLYWEB_") and k not in keep]:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "admin-client-int-test-key")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "master.key"))
    get_settings.cache_clear()
    async with AsyncExitStack() as st:
        st.callback(get_settings.cache_clear)
        repo = await SQLiteRepository.open(tmp_path / "admin-core.db")
        st.push_async_callback(repo.close)
        app = create_app([], repository=repo)
        await st.enter_async_context(app.router.lifespan_context(app))
        tx, base, U = httpx.ASGITransport(app=app), "http://127.0.0.1:8201", E.UNAUTHENTICATED
        au = await create_temp_user(repo, temp_email("adm"), system_admin=True)
        mu = await create_temp_user(repo, temp_email("mem"), system_admin=False)
        async with PolywebApiClient(base, transport=tx) as anon:
            at = (await anon.login(au.email, TEMP_PASSWORD, persist=False)).access_token
            mt = (await anon.login(mu.email, TEMP_PASSWORD, persist=False)).access_token

        def mk(t: S) -> AdminApiClient:
            return AdminApiClient(PolywebApiClient(base, bearer_token=t, transport=tx))

        adm, mem = await st.enter_async_context(mk(at)), await st.enter_async_context(mk(mt))
        P, V, mP, mV = adm.projects, adm.vault, mem.projects, mem.vault
        ss, MS, UO = app.state.secret_store, mp.MembershipStatus, mr.OperationOrderUpdate
        PC, MA, MU = mp.ProjectCreate, mp.ProjectMemberAdd, mp.ProjectMemberUpdate
        assert (await adm.api.whoami()).id == au.id
        assert "project.create" in (await adm.api.system_access()).permissions
        for d in (mP.list_system_projects(), mV.list_keys()):
            assert (await _err(d)).payload.code is E.FORBIDDEN
        p1, p2 = await P.create_project(PC(name="Alpha")), await P.create_project(PC(name="Beta"))
        assert {p.id for p in await P.list_projects()} == {p1.id, p2.id}
        assert {p.id for p in await P.list_system_projects()} == {p1.id, p2.id}
        assert (await P.get_access(p1.id)).project_id == p1.id and await P.permission_catalog()
        assert (ow := await P.get_provider_owner(p1.id)) and ow.user_id == au.id
        assert (await P.add_member(p1.id, MA(user_id=mu.id))).user_id == mu.id
        assert len(await P.list_members(p1.id)) == 2 and (await mP.list_projects())[0].id == p1.id
        assert (await _err(mP.archive_project(p1.id))).payload.code is E.FORBIDDEN
        assert (await P.update_member(p1.id, mu.id, MU(status=MS.SUSPENDED))).status is MS.SUSPENDED
        ch = mp.ProjectMemberChange(user_id=mu.id, status=MS.ACTIVE, permissions=12)
        bk = await P.bulk_update_members(p1.id, mp.ProjectMembersBulkUpdate(changes=[ch]))
        assert any(m.user_id == mu.id and m.status is MS.ACTIVE for m in bk)
        assert await P.remove_member(p1.id, mu.id) is None and len(await P.list_members(p1.id)) == 1
        iss = await P.issue_api_key(p1.id, mp.ProjectApiKeyCreate(label="ci"))
        assert iss.key.get_secret_value().startswith("fs_live_")
        assert [k.id for k in await P.list_api_keys(p1.id)] == [iss.id]
        async with mk(iss.key) as kc:
            ce = (await _err(kc.projects.list_projects())).payload
            se = (await _err(kc.api.request_json("GET", "/api/v1/projects"))).payload
            assert (ce.code, ce.status_code, se.code, se.status_code) == (U, None, U, 401)
        rot = await P.rotate_api_key(p1.id, iss.id, mp.ProjectApiKeyRotate(overlap_seconds=0))
        assert rot.rotated_from_id == iss.id and await P.revoke_api_key(p1.id, rot.id) is None
        vk = await V.create_key(mv.VaultKeyCreate(provider_type="exa", label="e1", secret=S("s1")))
        assert await ss.get(_slot(vk.id, 1)) == "s1" and (await V.list_keys())[0].id == vk.id
        vk = await V.update_key(vk.id, mv.VaultKeyUpdate(label="e2", capacity=mv.PoolRate(limit=5)))
        assert vk.label == "e2" and vk.capacity and vk.capacity.limit == 5
        vk = await V.rotate_key(vk.id, mc.CredentialRotate(expected_generation=1, secret=S("s2")))
        assert vk.generation == 2 and await ss.get(_slot(vk.id, 2)) == "s2"
        assert {vp.id for vp in await V.list_vault_projects()} == {p1.id, p2.id}
        pl = await V.create_pool(vk.id, mv.KeyPoolCreate(label="pool-1"))
        assert [p.id for p in await V.list_pools(vk.id)] == [pl.id]
        pl = await V.update_pool((await V.get_pool(pl.id)).id, mv.KeyPoolUpdate(label="p2"))
        pl, cp = await V.assign_pool(pl.id, p1.id), await V.copy_pool(pl.id, p2.id, label="p2c")
        assert (pl.label, pl.project_id, cp.project_id) == ("p2", p1.id, p2.id)
        pp, pc = await V.list_project_pools(p1.id), await V.list_project_credentials(p1.id)
        pr, pb = await V.get_project_providers(p1.id), await V.list_project_bindings(p1.id)
        assert ([x.pool_id for x in pp], [c.id for c in pc]) == ([pl.id], [vk.id])
        assert pr.project_id == p1.id and [b.credential_id for b in pb] == [vk.id]
        o1 = (await V.get_project_routing_order(p1.id)).search
        o2 = (await V.set_project_routing_order(p1.id, "search", UO(strategy="free_first"))).search
        assert [i.provider for i in o1.providers] == ["exa"] and o2.strategy == "free_first"
        assert not (await V.unassign_pool(pl.id)).project_id and await V.delete_pool(cp.id) is None
        assert [d.id for d in (await V.delete_key(vk.id)).deleted_pools] == [pl.id]
        assert (await P.archive_project(p1.id)).status is mp.ProjectStatus.ARCHIVED
        assert [p.id for p in await P.list_projects(include_archived=False)] == [p2.id]
