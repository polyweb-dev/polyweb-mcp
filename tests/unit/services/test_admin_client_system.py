"""Unit tests for AdminSystemClient covering all 34 control-plane routes and guards."""

import json
import traceback
from decimal import Decimal as D
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr as S

from polyweb.configuration.provider_config import ProviderConfigUpdate as PCU
from polyweb.models import cache_admin as mca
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
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import PolywebApiClient, PolywebClientError

_R, _NO, _ANY, _T = httpx.Response, object(), object(), "2026-12-12T12:00:00Z"
_P, _P2, _K, _L, _A = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
_PS, _P2S, _KS, _LS, _AS, _TID = *map(str, (_P, _P2, _K, _L, _A)), "0123456789abcdef" * 2
_EX, _PJ, _CB = dict(provider="exa"), dict(project_id=_PS), dict(state="closed", updated_at=_T)
_PR = dict(provider_id="exa", call_cost_usd={}, keyless_call_cost_usd={}, free=False, keyless=False)
_PSR = dict(provider_id="exa", enabled=True, enable_mask=7, support_mask=7, circuit_breaker=_CB)
_PSR["secret_presence"], _RC = "configured", dict(max_attempts=3)
_PTR = _EX | dict(ok=True, status="healthy", latency_ms=12, checked_at=_T)
_MQB = dict(billing_start="2026-12-01", billing_end="2027-01-01", allowance="1", current_usage="0")
_MQR = _EX | _MQB | dict(remaining="1", updated_at=_T)
_LIM = _EX | dict(active_auth_mode="keyed", auths=[], generated_at=_T)
_HIS, _SYN = dict(events=[], next_cursor="2026-12-12T00:00:00Z|e1"), _EX | dict(status="synced")
_SYN["observed_at"], _VK = _T, dict(key_id=_KS, label="k1", auth_mode="api_key")
_SYS = dict(revision=1, routing=_RC, execution={}, trace={}, safety_limits={}, cache={})
_RES = dict(namespace="projects", effective_settings={}, provenance_by_field={}, system_revision=1)
_PL = dict(source_project_id=_P2S, target_project_id=_PS, mode="overrides_only", fields=[])
_PL |= dict(source_revision=1, target_revision=0, system_revision=1, overrides={}, target=_RES)
_PLAN = _PL | dict(effective_snapshot={}, rejected=[], bindings=[])
_TS = dict(trace_id=_TID, started_at=_T, duration_ms=5, outcome="success")
_TRL = dict(items=[_TS], generated_at=_T, next_cursor="c1")
_Q = _EX | dict(source="observed", remaining="10", limit="100", unit_kind="USD", observed_at=_T)
_Q |= dict(remaining_percent="10.0", window="month")
_ST = dict(notice="ok", usage_totals=[], recent_usage=[], latest_quota=[_Q], latest_health=[])
_RET = _PJ | dict(id=_AS, data_class="traces", cutoff=_T, status="completed", started_at=_T)
_BLD = dict(version="1.0.0", git_sha="1234567", channel="stable", built_at=_T, alembic_head="r1")
_BLD |= dict(docs_url="https://d.test", release_notes_url="https://d.test")
_UP = dict(installed=_BLD, channel="stable", updater_configured=False)
_US = dict(job_id="j1", status="pending", progress_url="/p", target_version="1.2.3", steps=[])
_CCFG = dict(
    revision=2,
    config={},
    secrets=dict(
        qdrant_configured=False,
        embedding_configured=False,
        rerank_configured=False,
        classifier_configured=True,
    ),
)
_CPRB = dict(target="classifier", ok=True, latency_ms=4.5, detail="ready", tested_at=_T)
_CCLF = dict(
    category="evergreen",
    sub_category="encyclopedic",
    recommended_ttl_seconds=86400,
    confidence=0.95,
    source="systemone_http",
    reason="classified",
    cacheable=True,
    inference_ms=12.0,
    cacheable_score=0.9,
    model="typesafe/jev-1.14",
)


def _harness(tok: str = "jwt-human"):
    seen, nxt = [], [_R(200, json=[])]

    def h(req: httpx.Request) -> httpx.Response:
        q = f"?{req.url.query.decode()}" if req.url.query else ""
        seen.append((f"{req.method} {req.url.path}{q}", json.loads(req.content or "null")))
        return nxt[0]

    api = PolywebApiClient("https://a.test", bearer_token=S(tok), transport=httpx.MockTransport(h))

    async def g(coro, rt, r=_NO, b=_NO, st=200, headers=None):
        if r is _NO:
            nxt[0] = _R(204)
        elif r is None:
            nxt[0] = _R(st, content=b"null", headers={"content-type": "application/json"})
        else:
            nxt[0] = _R(st, json=r, headers=headers)
        out, (m, path) = await coro, rt.split(" ", 1)
        pref = "" if path.startswith(("/stats", "/dashboard")) else "/api/v1"
        assert seen[-1][0] == f"{m} {pref}{path}" and (out is None) == (r in (_NO, None))
        assert b is _ANY or seen[-1][1] == (None if b is _NO else b)
        return out

    return AdminApiClient(api), seen, g


async def test_admin_system_client_all_routes() -> None:
    c, seen, g = _harness()
    X, ex, pj = c.system, "/providers/exa", f"/projects/{_PS}"
    AM, LO = ml.AuthMode.KEYED, ml.LimitOperation.SEARCH
    mqu, mqn = mc.ManualQuotaUpdate.model_validate(_MQB), _MQB | {"note": None}
    lr_d = _EX | dict(auth_mode=AM, operation=LO, version=1, plan_name="Pro")
    cp = ml.CRDPriceProfile(native_usd_per_unit=D("0.01"))
    lru, lrb = ml.LimitRecordUpdate(**lr_d, conversion_profile=cp), lr_d | dict(auth_mode="keyed")
    lrb |= dict(operation="search", conversion_profile={"native_usd_per_unit": "0.01"})
    bud, bud_b = mq.USDBudgetPayload(version=1, search_usd=D(10)), dict(version=1, period="month")
    bud_b |= dict(search_usd="10", fetch_usd="0")
    srd, rs = ms.SystemRoutingDefaults(max_attempts=5), mp.RoutingSettings(max_attempts=4)
    su = ms.SystemSettingsUpdate(expected_revision=0, routing=srd)
    pu, pr = ms.ProjectSettingsUpdate(expected_revision=1, routing=rs), ms.ProjectSettingsUpdate
    pr, pr_b = pr(expected_revision=1, trace=None), {"expected_revision": 1, "trace": None}
    su_b = {"expected_revision": 0, "routing": {"max_attempts": 5}}
    pu_b = {"expected_revision": 1, "routing": {"max_attempts": 4}}
    cr_d = dict(source_project_id=_P2, expected_source_revision=1, expected_target_revision=0)
    cr, rrb = ms.SettingsCopyRequest(**cr_d, expected_system_revision=1), {"data_class": "traces"}
    rr, rrb["cutoff"] = mt.RetentionRunRequest(data_class=RDC.TRACES), None
    ur, urb = mr.StartUpdateRequest(target_version="1.2.3"), {"target_version": "1.2.3"}
    urb |= {"channel": None, "idempotency_key": None}
    rcu, eb = mc.RoutingConfigUpdate(max_attempts=5), {"exa_monthly_budget_usd": None}
    hq = "limit=10&auth_mode=keyed&cursor=2026-12-12T00%3A00%3A00Z%7Ce1"
    tq = "limit=10&operation=search&outcome=error&cursor=cur1"
    uq, qk, ql = "channel=beta&target_version=v1.2.3", f"credential_id={_KS}", f"pool_id={_LS}"
    lt_k = dict(limit=10, operation=mo.TraceOperation.SEARCH, outcome="error", cursor="cur1")
    up_k = dict(channel="beta", target_version="v1.2.3")
    hl_k = dict(auth_mode="keyed", limit=10, cursor="2026-12-12T00:00:00Z|e1")
    lt, glh, gup = X.list_project_traces, X.get_limit_history, X.get_system_update_plan
    ppl, pmq, use = X.patch_provider_limit, X.put_manual_quota, _PJ | dict(generated_at=_T)
    cpy, trd = _PLAN | dict(bindings_copied=[], audit_event_id=_AS), _TS | dict(input="q", spans=[])
    dsh = _ST | dict(generated_at=_T, provider_limits=[_LIM])
    async with c:
        for row in (
            (X.list_provider_prices(), "GET /provider-prices", [_PR]),
            (X.list_providers(), "GET /providers", [_PSR]),
            (X.get_provider("exa"), f"GET {ex}", _PSR),
            (X.patch_provider("exa", PCU(enabled=False)), f"PATCH {ex}", _PSR, {"enabled": False}),
            (X.patch_provider("exa", PCU(exa_monthly_budget_usd=None)), f"PATCH {ex}", _PSR, eb),
            (X.test_provider("exa"), f"POST {ex}/test", _PTR),
            (X.reset_circuit_breaker("exa"), f"POST {ex}/circuit-breaker/reset", _EX | _CB),
            (X.get_routing_config(), "GET /routing/config", _RC),
            (X.put_routing_config(rcu), "PUT /routing/config", _RC, {"max_attempts": 5}),
            (X.get_manual_quota("exa"), f"GET {ex}/manual-quota", None),
            (X.get_manual_quota("exa", credential_id=_K), f"GET {ex}/manual-quota?{qk}", _MQR),
            (X.get_manual_quota("exa", pool_id=_L), f"GET {ex}/manual-quota?{ql}", _MQR),
            (pmq("exa", mqu, credential_id=_K), f"PUT {ex}/manual-quota?{qk}", _MQR, mqn),
            (X.delete_manual_quota("exa"), f"DELETE {ex}/manual-quota"),
            (X.delete_manual_quota("exa", pool_id=_L), f"DELETE {ex}/manual-quota?{ql}"),
            (X.get_provider_limits("exa"), f"GET {ex}/limits", _LIM),
            (ppl("exa", "keyed", "search", lru), f"PATCH {ex}/limits/keyed/search", _LIM, lrb),
            (X.put_usd_budget("exa", AM, bud), f"PUT {ex}/budgets/keyed", _LIM, bud_b),
            (glh("exa"), f"GET {ex}/limits/history?limit=50", _HIS),
            (glh("exa", **hl_k), f"GET {ex}/limits/history?{hq}", _HIS),
            (X.sync_provider_limits("exa"), f"POST {ex}/limits/sync", _SYN),
            (X.list_vault_key_usage("exa"), f"GET {ex}/limits/keys", [_VK]),
            (X.sync_vault_key_limits("exa", _K), f"POST {ex}/limits/keys/{_KS}/sync", _SYN),
            (X.get_system_settings(), "GET /system/settings", _SYS),
            (X.put_system_settings(su), "PUT /system/settings", _SYS, su_b),
            (X.get_project_settings(_P), f"GET {pj}/settings", _RES),
            (X.put_project_settings(_P, pu), f"PUT {pj}/settings", _RES, pu_b),
            (X.put_project_settings(_P, pr), f"PUT {pj}/settings", _RES, pr_b),
            (X.preview_settings_copy(_P, cr), f"POST {pj}/settings/copy/preview", _PLAN, _ANY),
            (X.apply_settings_copy(_P, cr), f"POST {pj}/settings/copy", cpy, _ANY),
            (lt(_P), f"GET {pj}/traces?limit=50", _TRL),
            (lt(_P, **lt_k), f"GET {pj}/traces?{tq}", _TRL),
            (X.get_project_trace(_P, _TID), f"GET {pj}/traces/{_TID}", trd),
            (X.get_project_usage(_P), f"GET {pj}/usage?limit=20", use),
            (X.get_project_dashboard(_P, limit=7), f"GET {pj}/dashboard?limit=7", use),
            (X.run_project_retention(_P, rr), f"POST {pj}/retention/runs", _RET, rrb),
            (X.get_system_version(), "GET /system/version", _BLD),
            (gup(), "GET /system/updates/plan", _UP),
            (gup(**up_k), f"GET /system/updates/plan?{uq}", _UP),
            (X.start_system_update(ur), "POST /system/updates", _US, urb, 202),
        ):
            await g(*row)
        st = await g(X.get_system_stats(), "GET /stats?limit=20", _ST)
        db = await g(X.get_system_dashboard(limit=5), "GET /dashboard?limit=5", dsh)
        assert st.latest_quota[0].remaining_percent == D("10.0")
        assert st.latest_quota[0].window == "month" and db.provider_limits[0].provider == "exa"
        ccu = mca.CacheSystemConfigUpdate(
            expected_revision=1,
            config=ms.SystemCacheDefaults(),
            classifier_api_key=S("sk-clf-wire"),
        )
        cc_out = await g(X.get_system_cache_config(), "GET /system/cache/config", _CCFG)
        assert cc_out.secrets.classifier_configured is True
        await g(X.put_system_cache_config(ccu), "PUT /system/cache/config", _CCFG, _ANY)
        assert seen[-1][1]["classifier_api_key"] == "sk-clf-wire"
        ct_req = mca.CacheConnectionTestRequest(
            target=mca.CacheTestTarget.CLASSIFIER,
            classifier_base_url="http://127.0.0.1:8080",
            classifier_api_key=S("sk-probe-wire"),
        )
        await g(
            X.test_system_cache_connection(ct_req),
            "POST /system/cache/test-connection",
            _CPRB,
            {
                "target": "classifier",
                "classifier_base_url": "http://127.0.0.1:8080",
                "classifier_api_key": "sk-probe-wire",
            },
        )
        cl_req = mca.CacheClassifyRequest(query="what is tcp")
        cl_out = await g(
            X.classify_system_cache_query(cl_req),
            "POST /system/cache/systemone/classify",
            _CCLF,
            {"query": "what is tcp", "backend": None, "operation": "search"},
        )
        assert cl_out.category.value == "evergreen" and len(seen) == 46
        for coro, sec in (
            (X.put_system_cache_config(ccu), "sk-clf-wire"),
            (X.test_system_cache_connection(ct_req), "sk-probe-wire"),
        ):
            with pytest.raises(PolywebClientError) as ei:
                await g(coro, "PUT /x", {"detail": f"bad key {sec}"}, _ANY, 422)
            assert sec not in ei.value.payload.detail and "[REDACTED]" in ei.value.payload.detail
        special = "sk-clf-A9+/=?"
        special_ccu = mca.CacheSystemConfigUpdate(
            expected_revision=1, config=ms.SystemCacheDefaults(), classifier_api_key=special
        )
        with pytest.raises(PolywebClientError) as ei:
            await g(
                X.put_system_cache_config(special_ccu),
                "PUT /x",
                {
                    "detail": "bad sk-clf-A9%2b%2f%3d%3f",
                    "provider": special,
                    "code": special,
                },
                _ANY,
                422,
                headers={"X-Trace-Id": special},
            )
        dumped = str(ei.value.payload.model_dump())
        assert special not in dumped and "sk-clf-A9%2b" not in dumped.lower()
        assert ei.value.__context__ is None and ei.value.__cause__ is None
        assert ei.value.payload.provider == "[REDACTED]"
        assert ei.value.payload.server_code == "[REDACTED]"
        assert ei.value.payload.trace_id == "[REDACTED]"

        pcm_resp = dict(
            project_id=_PS,
            revision=3,
            config={},
            system_defaults={},
            secrets=dict(rerank_configured=False, classifier_configured=False),
        )
        pcm_got = await g(
            X.get_project_cache_models(_P), f"GET /projects/{_PS}/cache/models", pcm_resp
        )
        assert pcm_got.revision == 3
        p_sec = "sk-proj-rr-A9+/=?"
        p_upd = mca.ProjectCacheModelsUpdate(
            expected_revision=3,
            config=mp.ProjectCacheModelOverrides(),
            rerank_api_key=S(p_sec),
        )
        pcm_put = await g(
            X.put_project_cache_models(_P, p_upd),
            f"PUT /projects/{_PS}/cache/models",
            pcm_resp | {"revision": 4},
            _ANY,
        )
        assert pcm_put.revision == 4
        p_prb = mca.ProjectCacheModelProbeRequest(target="classifier", classifier_api_key=S(p_sec))
        pcm_prb = await g(
            X.test_project_cache_model_connection(_P, p_prb),
            f"POST /projects/{_PS}/cache/models/test-connection",
            _CPRB,
            {"target": "classifier", "classifier_api_key": p_sec},
        )
        assert pcm_prb.ok is True
        for coro in (
            X.put_project_cache_models(_P, p_upd),
            X.test_project_cache_model_connection(_P, p_prb),
        ):
            with pytest.raises(PolywebClientError) as ei:
                await g(
                    coro,
                    "PUT /x",
                    {
                        "detail": f"bad {p_sec} sk-proj-rr-A9%2b%2f%3d%3f",
                        "provider": p_sec,
                        "code": p_sec,
                    },
                    _ANY,
                    422,
                    headers={"X-Trace-Id": p_sec},
                )
            dumped = str(ei.value.payload.model_dump())
            assert p_sec not in dumped and "sk-proj-rr-a9%2b" not in dumped.lower()
            assert ei.value.__context__ is None and ei.value.__cause__ is None
            assert ei.value.payload.provider == "[REDACTED]"
            assert ei.value.payload.server_code == "[REDACTED]"
            assert ei.value.payload.trace_id == "[REDACTED]"


async def test_admin_system_validation_errors_and_auth_fence() -> None:
    c, seen, g = _harness()
    X, bud, AM, LO = c.system, mq.USDBudgetPayload(), ml.AuthMode.KEYED, ml.LimitOperation.SEARCH
    lru = ml.LimitRecordUpdate(provider="brave", auth_mode=AM, operation=LO, version=1)
    h_b = ({"limit": 0}, {"limit": 101}, {"limit": True}, {"auth_mode": "x"}, {"cursor": " "})
    t_b = ({"limit": 0}, {"operation": "x"}, {"outcome": "x"}, {"cursor": ""}, {"cursor": "a\nb"})
    u_b = ({"channel": "dev"}, {"target_version": "bad"}, {"target_version": "1.2.3\n"})
    m_b = (dict(credential_id=_K, pool_id=_L), dict(credential_id="bad"))
    p_b = (("keyed", "search"), ("x", "search"), ("keyed", "x"))
    lim_b = ((X.get_project_usage, (_P,), 101), (X.get_project_dashboard, (_P,), False))
    lim_b += ((X.get_system_stats, (), 0), (X.get_system_dashboard, (), 101))
    bad = [
        *[X.get_provider(p) for p in ("../etc", "exa?x=1")],
        X.patch_provider("exa", PCU(priority=10)),
        X.put_usd_budget("exa", "../x", bud),
        X.sync_vault_key_limits("exa", "bad"),
        X.get_project_settings("../x"),
        X.get_project_cache_models("../x"),
        X.get_project_trace(_P, "bad"),
        *[fn(*a, limit=v) for fn, a, v in lim_b],
        *[X.get_manual_quota("exa", **kw) for kw in m_b],
        *[X.patch_provider_limit("exa", m, o, lru) for m, o in p_b],
        *[X.get_limit_history("exa", **kw) for kw in h_b],
        *[X.list_project_traces(_P, **kw) for kw in t_b],
        *[X.get_system_update_plan(**kw) for kw in u_b],
        X.get_system_update_plan(target_version="1\u0661.2.3"),
        X.start_system_update(mr.StartUpdateRequest(target_version="bad\nsec-echo")),
    ]
    bq1 = _ST | {"latest_quota": [_Q | {"window": ["sec-leak"]}]}
    bq2 = _ST | {"latest_quota": [_Q | {"remaining_percent": ["sec-leak"]}]}
    bq3 = _ST | {"latest_quota": [_Q | {"remaining_percent": True}]}
    async with c:
        for coro in bad:
            with pytest.raises(ValueError) as vei:
                await coro
            assert "sec-echo" not in str(vei.value)
        assert seen == []
        for raw in (["bad"], bq1, bq2, bq3, _ST | {"latest_quota": ["sec-leak"]}):
            with pytest.raises(PolywebClientError) as ei:
                await g(X.get_system_stats(), "GET /stats?limit=20", raw)
            assert ei.value.payload.code is E.INVALID_RESPONSE
            assert ei.value.__cause__ is None and ei.value.__context__ is None
            assert "sec-leak" not in "".join(traceback.format_exception(ei.value))
    kc, kseen, _ = _harness("fs_live_project_key_999")
    kx = kc.system
    fns = (kx.list_providers, kx.get_system_settings, kx.get_system_stats, kx.get_system_version)
    async with kc:
        for fn in fns:
            with pytest.raises(PolywebClientError) as ei:
                await fn()
            assert ei.value.payload.code is E.UNAUTHENTICATED
    assert kseen == []
