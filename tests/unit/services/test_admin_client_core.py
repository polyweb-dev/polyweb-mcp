"""Unit tests for AdminApiClient, validators, secret serialization, and domain clients."""

import json
import traceback
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from pydantic import BaseModel, Field, SecretStr

from polyweb.models import credentials, project_routing, projects, vault
from polyweb.models.client import ClientErrorCode as E
from polyweb.services import admin_client as ac
from polyweb.services.api_client import PolywebApiClient, PolywebClientError

S, mc, mr, mp, mv = SecretStr, credentials, project_routing, projects, vault
_R, _NO, _ANY, _T, _OP = httpx.Response, object(), object(), "2026-12-12T12:00:00Z", ["search"]
_P, _U, _K, _L = uuid4(), uuid4(), uuid4(), uuid4()
_PS, _US, _KS, _LS = map(str, (_P, _U, _K, _L))
_RT, _UJ, _PJ = dict(limit=5, window_seconds=60), dict(user_id=_US), dict(project_id=_PS)
_B = dict(status="active", created_by=_US, created_at=_T)
_EX = dict(provider_type="exa", label="k", auth_mode="api_key")
_AK = _EX | dict(id=_KS, status="active")
_PL = dict(provider_type="exa", label="p", rate=_RT, operations=_OP, operation_limits=None)
_J = _B | dict(id=_PS, account_id=_PS, name="A", slug="a", version=1)
_MEM = _PJ | _UJ | dict(email="u@e.test", status="active", roles=["project_member"], version=1)
_KM = _PJ | _B | dict(id=_KS, label="k", prefix="fs_1", scopes=["search.execute"], expires_at=None)
_VK = _AK | dict(generation=1, created_at=_T, capacity=_RT, overcommit=True, pool_count=0)
_VP = _PL | _PJ | dict(id=_LS, credential_id=_KS, budget_used_usd=1.25)
_VK["contention_mode"], _VP["budget"] = "equal", dict(limit=10.5, period="month")
_PP = _PL | dict(pool_id=_LS, key_label="k", owner=_UJ, budget=None, budget_used=0, overcommit=True)
_PC = _AK | dict(owner_scope="system", generation=None, can_manage=False, permitted_operations=_OP)


def _harness(tok="jwt-human"):
    seen, nxt = [], [_R(200, json=[])]

    def h(req):
        q = f"?{req.url.query.decode()}" if req.url.query else ""
        body = json.loads(req.content) if req.content else None
        seen.append((f"{req.method} {req.url.path}{q}", body))
        return nxt[0]

    api = PolywebApiClient("https://a.test", bearer_token=S(tok), transport=httpx.MockTransport(h))

    async def g(coro, rt, r=_NO, b=_NO):
        if r is _NO:
            nxt[0] = _R(204)
        elif r is None:
            nxt[0] = _R(200, content=b"null", headers={"content-type": "application/json"})
        else:
            nxt[0] = _R(200, json=r)
        out, (m, path) = await coro, rt.split(" ", 1)
        assert seen[-1][0] == f"{m} /api/v1{path}" and (out is None) == (r in (_NO, None))
        assert b is _ANY or seen[-1][1] == (None if b is _NO else b)
        return out

    return ac.AdminApiClient(api), seen, g


async def test_validators_parsers_secrets_lifecycle_and_fence() -> None:
    tid = "0123456789abcdef" * 2
    assert ac.uuid_segment(_P) == ac.uuid_segment(_PS.upper()) == ac.uuid_segment(_P.hex) == _PS
    assert ac.slug_segment("open_router-1") == "open_router-1" and ac.slug_segment("a" * 64)
    assert ac.trace_id_segment(tid) == tid and ac.parse_dict({"ok": 1}) == {"ok": 1}
    bu = (True, False, 1, None, "", f" {_PS}", f"{_PS}\n", f"{{{_PS}}}", f"urn:uuid:{_PS}", "sk-l")
    bs = ("", "-x", "_x", "Exa", "a" * 65, "exa\n", "../x", "a/b", "a?b=1", "a%2fb", 1, True)
    bt = ("", "0" * 31, "0" * 33, "A" * 32, f"{tid}\n", "g" * 32, 1, True)
    for fn, pat, leak, bads in (
        (lambda x: ac.uuid_segment(x, label="p"), "p must be a valid UUID", "sk-l", bu),
        (lambda x: ac.slug_segment(x, label="p"), "p must be a lowercase slug", "Exa", bs),
        (ac.trace_id_segment, "32-character lowercase hex", "A" * 32, bt),
    ):
        for b in bads:
            with pytest.raises(ValueError, match=pat) as ei:
                fn(b)
            assert leak not in str(ei.value)

    class _Box(BaseModel):
        tok: S = Field(alias="apiToken")
        nest: dict[str, S]
        items: tuple[S, ...]
        opt: str | None = None

    box = _Box(apiToken=S("s-1"), nest={"k": S("s-2")}, items=(S("s-3"),))
    for rev, vals in ((False, ("**********",) * 3), (True, ("s-1", "s-2", "s-3"))):
        want = {"apiToken": vals[0], "nest": {"k": vals[1]}, "items": [vals[2]]}
        assert ac.dump_payload(box, exclude_unset=True, reveal_secrets=rev) == want
    assert all(x not in repr(box) for x in ("s-1", "s-2", "s-3"))
    bad_sec = "sec-bad"
    bad_obj = {"id": bad_sec}
    for fn, raw in (
        (lambda r: ac.parse_model(mp.ProjectRead, r), bad_obj),
        (lambda r: ac.parse_list(mp.ProjectRead, r), {"not": "list"}),
        (lambda r: ac.parse_list(mp.ProjectRead, r), [bad_obj]),
        (lambda r: ac.parse_dict(r, label="cat"), ["not-dict"]),
    ):
        with pytest.raises(PolywebClientError) as ei:
            fn(raw)
        assert ei.value.payload.code is E.INVALID_RESPONSE
        assert ei.value.__cause__ is None and ei.value.__context__ is None
        assert bad_sec not in "".join(traceback.format_exception(ei.value))
    kc, seen, _ = _harness("fs_live_project_key_999")
    async with kc:
        for coro in (kc.projects.list_projects(), kc.vault.list_keys()):
            with pytest.raises(PolywebClientError) as ei:
                await coro
            assert ei.value.payload.code is E.UNAUTHENTICATED
    await (c2 := _harness()[0]).aclose()
    assert seen == [] and kc.api._client.is_closed and c2.api._client.is_closed


async def test_admin_projects_and_vault_clients_all_routes() -> None:
    c, seen, g = _harness()
    P, V, m, k = c.projects, c.vault, f"/projects/{_PS}", f"/projects/{_PS}/api-keys"
    vk, vp, ir = f"/account/vault/keys/{_KS}", f"/account/vault/pools/{_LS}", _KM | {"key": "fs_1"}
    VU, OC, sro = mv.VaultKeyUpdate, mp.ProviderOwnerChange, V.set_project_routing_order
    cb = dict(name="A", slug=None, initial_admin_user_id=None, initial_admin_email=None)
    ab = _UJ | dict(email=None, initial_role="project_member", permissions=15)
    bb = mp.ProjectMembersBulkUpdate(changes=[mp.ProjectMemberChange(user_id=_U, permissions=12)])
    ub, ppr = mp.ProjectMemberUpdate(status="suspended"), _PJ | dict(providers=[], allocations=[])
    uo, tr = mr.OperationOrderUpdate(strategy="free_first"), _UJ | dict(unassigned_pools=[])
    ost, sb = dict(credential_id=_KS, status="pending", interval=5), {"strategy": "free_first"}
    vpr, sj = [dict(id=_PS, name="A", available_providers=["exa"])], {"status": "suspended"}
    rb = mp.ProjectApiKeyRotate(overlap_seconds=0, expires_at=None)
    ord_r, rkj = dict(revision=1, search=sb, fetch={}), dict(expected_generation=1, secret="sk-r2")
    dev = dict(user_code="AB", verification_uri="https://a.test", interval=5, expires_in=9)
    pb = _PJ | dict(id=_LS, credential_id=_KS, route_label="exa", version=1, enabled_operations=_OP)
    vc = mv.VaultKeyCreate(provider_type="exa", label="k", secret=S("sk-raw-1"))
    vcb = _EX | dict(secret="sk-raw-1", capacity=None, overcommit=True, contention_mode="equal")
    rot = mc.CredentialRotate(expected_generation=1, secret=S("sk-r2"))
    kp = mv.KeyPoolCreate(label="p", budget=mv.PoolBudget(limit=Decimal("10.50")))
    acc = _PJ | dict(permissions=["r"], roles=["a"], policy_revision=2)
    bj, rj = dict(changes=[_UJ | dict(permissions=12)]), dict(overlap_seconds=0, expires_at=None)
    async with c:
        for row in (
            (P.list_projects(), "GET /projects?include_archived=true", [_J]),
            (P.list_projects(include_archived=False), "GET /projects?include_archived=false", [_J]),
            (P.list_system_projects(), "GET /system/projects?include_archived=true", [_J]),
            (
                P.list_system_projects(include_archived=False),
                "GET /system/projects?include_archived=false",
                [_J],
            ),
            (P.create_project(mp.ProjectCreate(name="A")), "POST /projects", _J, cb),
            (P.archive_project(_P), f"POST {m}/archive", _J),
            (P.get_access(_P), f"GET {m}/access", acc),
            (P.list_members(_P), f"GET {m}/members", [_MEM]),
            (P.add_member(_P, mp.ProjectMemberAdd(user_id=_U)), f"POST {m}/members", _MEM, ab),
            (P.update_member(_P, _U, ub), f"PATCH {m}/members/{_US}", _MEM, sj),
            (P.bulk_update_members(_P, bb), f"PATCH {m}/members/bulk", [_MEM], bj),
            (P.remove_member(_P, _U), f"DELETE {m}/members/{_US}"),
            (P.permission_catalog(), "GET /permissions/project-catalog", {"p": 1}),
            (P.get_provider_owner(_P), f"GET {m}/provider-owner", _UJ),
            (P.get_provider_owner(_P), f"GET {m}/provider-owner", None),
            (P.transfer_provider_owner(_P, OC(user_id=_U)), f"POST {m}/provider-owner", tr, _UJ),
            (P.list_api_keys(_P), f"GET {k}", [_KM]),
            (P.rotate_api_key(_P, _K), f"POST {k}/{_KS}/rotate", ir),
            (P.rotate_api_key(_P, _K, rb), f"POST {k}/{_KS}/rotate", ir, rj),
            (P.revoke_api_key(_P, _K), f"DELETE {k}/{_KS}"),
            (V.list_keys(), "GET /account/vault/keys", [_VK]),
            (V.create_key(vc), "POST /account/vault/keys", _VK, vcb),
            (V.update_key(_K, VU(label="r")), f"PATCH {vk}", _VK, {"label": "r"}),
            (V.update_key(_K, VU(capacity=None)), f"PATCH {vk}", _VK, {"capacity": None}),
            (V.rotate_key(_K, rot), f"POST {vk}/rotate", _VK, rkj),
            (V.delete_key(_K), f"DELETE {vk}", dict(deleted_pools=[dict(id=_LS, project_id=_PS)])),
            (V.start_oauth(_K), f"POST {vk}/oauth/device", dev),
            (V.poll_oauth(_K), f"POST {vk}/oauth/poll", ost),
            (V.oauth_status(_K), f"GET {vk}/oauth", ost),
            (V.disconnect_oauth(_K), f"DELETE {vk}/oauth"),
            (V.list_vault_projects(), "GET /account/vault/projects", vpr),
            (V.list_pools(_K), f"GET {vk}/pools", [_VP]),
            (V.get_pool(_L), f"GET {vp}", _VP),
            (V.update_pool(_L, mv.KeyPoolUpdate(label="p2")), f"PATCH {vp}", _VP, {"label": "p2"}),
            (V.delete_pool(_L), f"DELETE {vp}"),
            (V.assign_pool(_L, _P), f"POST {vp}/assign", _VP, _PJ),
            (V.unassign_pool(_L), f"POST {vp}/unassign", _VP),
            (V.copy_pool(_L, _P), f"POST {vp}/copy", _VP, _PJ),
            (V.copy_pool(_L, _P, label="D"), f"POST {vp}/copy", _VP, _PJ | {"label": "D"}),
            (V.list_project_pools(_P), f"GET {m}/pools", [_PP]),
            (V.list_project_credentials(_P), f"GET {m}/credentials", [_PC]),
            (V.get_project_providers(_P), f"GET {m}/providers", ppr),
            (V.list_project_bindings(_P), f"GET {m}/bindings", [pb]),
            (V.get_project_routing_order(_P), f"GET {m}/routing/order", ord_r),
            (sro(_P, "search", uo), f"PUT {m}/routing/order/search", ord_r, sb),
        ):
            await g(*row)
        iss = await g(P.issue_api_key(_P, mp.ProjectApiKeyCreate(label="k")), f"POST {k}", ir, _ANY)
        assert iss.key.get_secret_value() == "fs_1" and "expires_at" not in seen[-1][1]
        assert (await g(V.create_pool(_K, kp), f"POST {vk}/pools", _VP, _ANY)).id == _L
        assert seen[-1][1]["budget"] == _VP["budget"] and "sk-" not in f"{vc!r}{rot!r}"
        for bad in (P.archive_project("../x"), sro(_P, "bad_secret", uo)):
            with pytest.raises(ValueError) as ei:
                await bad
            assert "bad_secret" not in str(ei.value)
        assert len(seen) == 47
