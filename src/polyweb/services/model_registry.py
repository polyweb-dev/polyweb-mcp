"""Shared Model & Intelligence Registry: vault CAS, legacy bridging, capability resolution."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import partial
from typing import Any, Final, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters import cache_reranker as cr
from polyweb.infrastructure import cache_scrubber as scrub
from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import model_registry as mr
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models.users import UserPrincipal
from polyweb.persistence import settings as ps
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services import cache_admin as ca
from polyweb.services import cache_admin_probes as probes
from polyweb.services import settings as ss
from polyweb.services.cache_policy import embedding_fingerprint

MODELS_NAMESPACE: Final = "models"
MODELS_SCHEMA_VERSION: Final = 1
_CONFLICT: Final = "the settings operation conflicts with existing data"
_DECISIONS_DEFAULT_TIMEOUT_MS: Final = 3000
_LSYS: Final = {"embedding": "embedding", "rerank": "rerank", "decisions": "classifier"}
_LPRJ: Final = {"rerank": "rerank", "decisions": "classifier"}
_EDEF: Final = {"tei": "default", "fastembed": ce.DEFAULT_FASTEMBED_MODEL}

type _S = mr.CapabilitySlot
type _B = mr.CapabilityBinding | None
type _SMap = dict[_S, _B]
type _Plan = dict[str, tuple[str | None, bool]]
type _Http = httpx.AsyncClient | None
type _SD = sm.SystemSettingsDocument
type _PD = pm.ProjectSettingsDocument
type _ST = ps.StoredSettings | None
type _ReqP = Callable[[Sequence[pm.PermissionAction]], Awaitable[None]]


def model_vault_slot_name(slot: str, rev: int = 0, *, project_id: UUID | None = None) -> str:
    """Return the revision-scoped encrypted vault slot name for a capability."""
    bad_rev = isinstance(rev, bool) or not isinstance(rev, int) or rev < 0
    if slot not in mr.CAPABILITY_SLOTS or bad_rev:
        raise ValueError(f"invalid capability slot or vault_revision: {slot!r}, {rev!r}")
    if project_id is None:
        if slot in _LSYS:
            return ca.vault_slot_name(_LSYS[slot], rev)
        return f"models.system.{slot}.r{rev}"
    if slot in _LPRJ:
        return ca.project_vault_slot_name(project_id, _LPRJ[slot], rev)
    return f"models.project.{project_id}.{slot}.r{rev}"


def sanitize_model_error(
    raw: str, *, secrets: Sequence[str | None] = (), fallback: str = "Model operation failed"
) -> str:
    """Scrub literal, URL-encoded, and heuristic-detected secrets from model errors."""
    cleaned = ca.sanitize_detail(raw, secrets=secrets, fallback=fallback)
    reason = scrub.detect_sensitive_text(cleaned)
    return fallback if reason and reason.startswith("sensitive:") else cleaned


def _eff_url(slot: _S, be: str, url: str | None, en: bool = True) -> str | None:
    if not en or be in ("none", "fastembed", "heuristic", "systemone_mock"):
        return None
    if slot == "decisions" and be == "systemone_http" and url is None:
        return cc.DEFAULT_OPENROUTER_BASE_URL
    return url


def _orig(slot: _S, be: str, url: str | None, en: bool = True) -> str | None:
    return cm.cache_endpoint_origin(_eff_url(slot, be, url, en))


def infer_preset_and_mode(
    slot: _S, be: str, url: str | None
) -> tuple[mr.ProviderPresetId, mr.DeploymentMode]:
    """Infer provider preset ID and deployment mode from legacy backend/URL settings."""
    if be in ("fastembed", "tei"):
        pr = mr.MODEL_PROVIDER_PRESETS_BY_ID[cast(mr.ProviderPresetId, be)]
        return pr.id, pr.deployment_mode
    if be in ("heuristic", "none") or not (eff := _eff_url(slot, be, url)):
        return "custom", ("local" if be == "heuristic" else "custom")
    p = urlsplit(eff)
    host = (p.hostname or "").rstrip(".").lower()
    priv = scrub.is_private_or_internal_host(host)
    for pr in mr.MODEL_PROVIDER_PRESETS:
        dp = urlsplit(pr.default_base_url or "")
        dh = (dp.hostname or "").lower()
        if dh and pr.deployment_mode == "cloud" and (host == dh or host.endswith(f".{dh}")):
            return pr.id, "cloud"
        if priv and dp.port and p.port == dp.port and pr.id in ("ollama", "lm_studio"):
            return pr.id, pr.deployment_mode
    if be == "systemone_http" and priv:
        return "local_systemone", "self_hosted"
    return ("custom", "local") if priv else ("custom", "custom")


def _fp(b: _B) -> str | None:
    if b is None or not b.enabled or b.backend == "none":
        return None
    mdl = b.model or _EDEF.get(b.backend)
    if mdl is None:
        return None
    return embedding_fingerprint(model_id=mdl, dimensions=b.dimensions or 512)


def _clean(value: str | None) -> str | None:
    return value.strip() or None if value is not None else None


async def _read_vault_slot(
    store: AsyncSecretStore, slot_name: str, session: AsyncSession | None = None
) -> str | None:
    if session is not None and isinstance(store, ca.SessionSecretStore):
        return _clean(await store.get_in_session(session, slot_name))
    return _clean(await store.get(slot_name))


async def _slot_has_secret(
    s: AsyncSession, store: AsyncSecretStore | None, slot_name: str | None
) -> bool:
    if not slot_name or not isinstance(store, ca.SessionSecretStore):
        return False
    return _clean(await store.get_in_session(s, slot_name)) is not None


def _from_leg(src: object, slot: mr.ActiveCapabilitySlot, vs: str | None, orig: str | None) -> _B:
    px = _LSYS[slot]
    if (be_e := getattr(src, f"{px}_backend")) is None:
        return None
    be, u, m = be_e.value, getattr(src, f"{px}_base_url"), getattr(src, f"{px}_model")
    en = be != "none"
    dims = getattr(src, "embedding_dimensions", None) if slot == "embedding" else None
    pid, mode = infer_preset_and_mode(slot, be, u)
    t_ms = _DECISIONS_DEFAULT_TIMEOUT_MS if slot == "decisions" else 5000
    a = {"enabled": en, "deployment_mode": mode, "provider_preset": pid, "backend": be}
    b = {
        "base_url": u,
        "model": m,
        "dimensions": dims,
        "timeout_ms": t_ms,
        "vault_slot": vs or None,
        "vault_origin": orig,
    }
    return mr.CapabilityBinding.model_validate(a | b)


def binding_from_cache_policy(
    src: sm.SystemCacheDefaults | cm.EffectiveCachePolicy, slot: mr.ActiveCapabilitySlot
) -> mr.CapabilityBinding:
    """Convert a legacy cache policy/defaults slot into a CapabilityBinding."""
    ov = getattr(src, f"{_LSYS[slot]}_vault_slot", None) if slot != "embedding" else None
    vs = ov if ov is not None else model_vault_slot_name(slot, src.vault_revision)
    res = _from_leg(src, slot, vs, None)
    assert res is not None
    return res


async def _resolve_secret(
    slot: _S,
    b: _B,
    store: AsyncSecretStore | None,
    *,
    target_url: str | None = None,
    session: AsyncSession | None = None,
) -> str | None:
    if b is None or store is None or not b.vault_slot:
        return None
    eff = target_url if target_url is not None else _eff_url(slot, b.backend, b.base_url, b.enabled)
    exp = b.vault_origin or _orig(slot, b.backend, b.base_url, b.enabled)
    if (to := cm.cache_endpoint_origin(eff)) is None or exp is None or to != exp:
        return None
    return await _read_vault_slot(store, b.vault_slot, session)


async def resolve_binding_secret(
    slot: _S, b: _B, store: AsyncSecretStore | None, *, target_url: str | None = None
) -> str | None:
    """Load the scoped vault secret iff target_url matches the binding's vault_origin."""
    return await _resolve_secret(slot, b, store, target_url=target_url)


def _akw(b: mr.CapabilityBinding, key: str | None, priv: bool, http: _Http) -> dict[str, Any]:
    a = {"base_url": b.base_url, "model": b.model, "api_key": key, "client": http}
    return a | {"timeout_seconds": b.timeout_ms / 1000.0, "allow_private_endpoints": priv}


def build_embedder_from_binding(
    b: _B, key: str | None = None, priv: bool = True, strict: bool = True, http: _Http = None
) -> ce.EmbeddingAdapter | None:
    """Build an embedding adapter from a CapabilityBinding, or None if disabled."""
    ok = ca.require_bool(priv, "allow_private_endpoints")
    if b is None or not b.enabled or b.backend == "none":
        return None
    if b.backend != "fastembed" and (not b.base_url or _fp(b) is None):
        return None
    return probes.build_embedding_adapter(
        backend=cm.EmbeddingBackendKind(b.backend),
        base_url=b.base_url,
        model=b.model,
        api_key=key,
        dimensions=b.dimensions,
        strict_dimensions=strict,
        timeout_seconds=b.timeout_ms / 1000.0,
        allow_private_endpoints=ok,
        client=http,
    )


def build_reranker_from_binding(
    b: _B, key: str | None = None, priv: bool = True, http: _Http = None
) -> cr.RerankerAdapter | None:
    """Build a reranker adapter from a CapabilityBinding, or None if disabled."""
    ok = ca.require_bool(priv, "allow_private_endpoints")
    if b is None or not b.enabled or b.backend == "none" or not b.base_url:
        return None
    return cr.build_reranker_adapter(
        backend=cm.RerankBackendKind(b.backend), **_akw(b, key, ok, http)
    )


def build_decisions_classifier_from_binding(
    b: _B, key: str | None = None, priv: bool = True, http: _Http = None
) -> cc.QueryClassifierAdapter | None:
    """Build a volatility/decisions classifier adapter from a CapabilityBinding."""
    ok = ca.require_bool(priv, "allow_private_endpoints")
    if b is None or not b.enabled or b.backend != "systemone_http":
        return None
    return cc.build_query_classifier(
        backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP, **_akw(b, key, ok, http)
    )


def _lkey(b: _B) -> list[object] | None:
    return None if b is None else [b.backend, b.base_url, b.model, b.dimensions, b.vault_origin]


def _leg_slot(doc: _SD | _PD, s: _S, lrev: int, pid: UUID | None) -> _B:
    is_sys = isinstance(doc, sm.SystemSettingsDocument)
    vs = model_vault_slot_name(s, lrev, project_id=pid)
    src: object = doc.cache if is_sys else doc.cache_models
    orig = None if is_sys else getattr(doc, f"cache_models_{_LPRJ[s]}_vault_origin")
    return _from_leg(src, cast(mr.ActiveCapabilitySlot, s), vs, orig)


def _merge(doc: _SD | _PD, st: _ST, pid: UUID | None = None) -> tuple[_SMap, bool, int]:
    is_sys = isinstance(doc, sm.SystemSettingsDocument)
    lmap, ek = (_LSYS, "llm_vault_revision") if is_sys else (_LPRJ, "models_vault_revision")
    lrev = doc.cache.vault_revision if is_sys else doc.cache_models_vault_revision
    raw = st.document if st else {}
    raw_slots = raw.get("slots")
    slots: Mapping[str, Any] = raw_slots if isinstance(raw_slots, Mapping) else {}
    raw_snap = raw.get("legacy_snapshot")
    snap: Mapping[str, Any] = raw_snap if isinstance(raw_snap, Mapping) else {}
    erev = int(raw.get(ek, 0))
    out: _SMap = {}
    for s in mr.CAPABILITY_SLOTS:
        vs = model_vault_slot_name(s, lrev if s in lmap else erev, project_id=pid)
        leg = _leg_slot(doc, s, lrev, pid) if s in lmap else None
        v = slots.get(s)
        if isinstance(v, Mapping):
            upd: dict[str, object] = {"vault_slot": vs}
            if v.get("vault_slot") != vs:
                upd["vault_origin"] = leg.vault_origin if (not is_sys and leg is not None) else None
            sb = mr.CapabilityBinding.model_validate(v).model_copy(update=upd)
        else:
            sb = None
        if s in lmap:
            stale = st is None or snap.get(s) != _lkey(leg) or (is_sys and sb is None)
            out[s] = leg if stale else sb
        else:
            out[s] = sb
    return out, bool(raw.get("allow_private_endpoints", True)), erev


def _bump(p: _Plan) -> bool:
    return any(v is not None or t for v, t in p.values())


async def _plan_slot(
    s: AsyncSession,
    store: AsyncSecretStore | None,
    sl: _S,
    prev: _B,
    u: mr.CapabilityBindingUpdate | None,
    rst: bool,
) -> tuple[tuple[str | None, bool], _B, str | None]:
    if rst:
        has = prev is not None and (
            prev.vault_origin is not None or await _slot_has_secret(s, store, prev.vault_slot)
        )
        return (None, has), None, None
    if u is None:
        return (None, False), prev, (prev.vault_origin if prev else None)
    nk, no = ca.clean_secret(u.api_key), _orig(sl, u.backend, u.base_url, u.enabled)
    if nk is not None and no is None:
        raise ss.SettingsValidationError(f"{sl} api_key requires an active HTTP endpoint")
    ps = prev.vault_origin if prev is not None else None
    pc = _orig(sl, prev.backend, prev.base_url, prev.enabled) if prev is not None else None
    chg = (ps != no) if ps is not None else (pc != no)
    has = ps is not None
    if not has and prev is not None and nk is None and not u.clear_api_key:
        has = await _slot_has_secret(s, store, prev.vault_slot)
    tomb = u.clear_api_key or (chg and nk is None and has)
    orig = None if tomb else (no if (nk is not None or has) else None)
    dims = (u.dimensions if u.dimensions is not None else 512) if sl == "embedding" else None
    ex = {"api_key", "clear_api_key"}
    d = u.model_dump(exclude=ex) | {"dimensions": dims, "vault_origin": orig}
    return (None if tomb else nk, tomb), mr.CapabilityBinding.model_validate(d), orig


async def _plan_all(
    s: AsyncSession,
    store: AsyncSecretStore | None,
    cur_b: _SMap,
    upd: mr.ProjectModelsOverrideUpdate,
    lmap: Mapping[str, str],
    is_sys: bool,
    priv: bool,
) -> tuple[_Plan, _Plan, dict[str, str | None], _SMap]:
    lp: _Plan = {"qdrant": (None, False)} if is_sys else {}
    ep: _Plan = {}
    lo: dict[str, str | None] = {}
    nb: _SMap = {}
    for sl in mr.CAPABILITY_SLOTS:
        u = getattr(upd, sl)
        rst = sl in upd.model_fields_set and u is None and (not is_sys or sl == "llm")
        act, nb[sl], orig = await _plan_slot(s, store, sl, cur_b[sl], u, rst)
        if sl in lmap:
            lp[lmap[sl]], lo[lmap[sl]] = act, orig
        else:
            ep[sl] = act
    for sl, b in nb.items():
        if b is not None and (url := _eff_url(sl, b.backend, b.base_url, b.enabled) or b.base_url):
            cm.validate_cache_endpoint_url(url, allow_private=priv)
    return lp, ep, lo, nb


def _sync_legacy(
    b: _SMap, slots: Mapping[str, str], c: sm.SystemCacheDefaults | None = None
) -> Any:
    cm_map: dict[str, type[Any]] = {
        "embedding": cm.EmbeddingBackendKind,
        "rerank": cm.RerankBackendKind,
        "decisions": cm.ClassifierBackendKind,
    }
    u: dict[str, Any] = {}
    for s, px in slots.items():
        sb = b[cast(_S, s)]
        off = "heuristic" if s == "decisions" else "none"
        be: Any = None
        if sb is not None:
            be = cm_map[s](sb.backend if sb.enabled and sb.backend != "none" else off)
        u[f"{px}_backend"] = be
        u[f"{px}_base_url"], u[f"{px}_model"] = (sb.base_url, sb.model) if sb else (None, None)
        if s == "embedding" and c is not None and sb is not None:
            u["embedding_dimensions"] = sb.dimensions or c.embedding_dimensions
    return c.model_copy(update=u) if c else pm.ProjectCacheModelOverrides.model_validate(u)


async def _get_ns(s: AsyncSession, ns: str, pid: UUID | None = None) -> _ST:
    if pid is None:
        return await ps.SystemSettingsRepository(s).get(ns)
    return await ps.ProjectSettingsRepository(s).get(project_id=pid, namespace=ns)


async def _commit_ns(
    s: AsyncSession,
    tx: ca.SessionSecretStore | None,
    plans: tuple[_Plan, _Plan, tuple[int, int]],
    nb: _SMap,
    doc: _SD | _PD,
    *,
    pid: UUID | None = None,
    npriv: bool | None = None,
) -> ps.StoredSettings:
    lp, ep, lr = plans
    lmap, ek = (_LSYS, "llm_vault_revision") if pid is None else (_LPRJ, "models_vault_revision")
    mrw = await _get_ns(s, MODELS_NAMESPACE, pid)
    mrev, per = (0, 0) if mrw is None else (mrw.revision, int(mrw.document.get(ek, 0)))
    ner = per + int(_bump(ep))
    if tx is not None and _bump(lp):
        sl = ca.VAULT_SLOTS if pid is None else ca.PROJECT_VAULT_SLOTS
        fn = ca.vault_slot_name if pid is None else partial(ca.project_vault_slot_name, pid)
        await ca.apply_vault_plan(s, tx, lp, prev_rev=lr[0], next_rev=lr[1], slots=sl, slot_fn=fn)
    if tx is not None and _bump(ep):
        esl = ("llm",) if pid is None else ("embedding", "llm")
        efn = partial(model_vault_slot_name, project_id=pid)
        await ca.apply_vault_plan(s, tx, ep, prev_rev=per, next_rev=ner, slots=esl, slot_fn=efn)
    ex = {"api_key_configured", "api_key_hint"}
    slots: dict[str, Any] = {}
    for k, b in nb.items():
        vs = model_vault_slot_name(k, lr[1] if k in lmap else ner, project_id=pid)
        if b is None:
            slots[k] = None
        else:
            stamped = b.model_copy(update={"vault_slot": vs})
            slots[k] = stamped.model_dump(mode="json", exclude=ex)
    snap = {k: _lkey(_leg_slot(doc, cast(_S, k), lr[1], pid)) for k in lmap}
    pay: dict[str, Any] = {ek: ner, "slots": slots, "legacy_snapshot": snap}
    kw: dict[str, Any] = {
        "namespace": MODELS_NAMESPACE,
        "schema_version": MODELS_SCHEMA_VERSION,
        "expected_revision": mrev,
    }
    if pid is None:
        pay["allow_private_endpoints"] = True if npriv is None else npriv
        ok = await ps.SystemSettingsRepository(s).compare_and_set(document=pay, **kw)
    else:
        ok = await ps.ProjectSettingsRepository(s).compare_and_set(
            project_id=pid, overrides=pay, **kw
        )
    if not ok:
        raise ss.SettingsRevisionConflict()
    return ps.StoredSettings(MODELS_NAMESPACE, MODELS_SCHEMA_VERSION, pay, mrev + 1)


class ModelRegistryService:
    """Shared Model & Intelligence Registry for config management and adapter resolution."""

    def __init__(
        self,
        repository: SQLiteRepository,
        secret_store: AsyncSecretStore | None = None,
        *,
        allow_private_endpoints: bool = True,
    ) -> None:
        self._repo, self._store = repository, secret_store
        self._priv = ca.require_bool(allow_private_endpoints, "allow_private_endpoints")

    def _epriv(self, ov: bool | None) -> bool:
        return self._priv if ov is None else ca.require_bool(ov, "allow_private_endpoints")

    async def _hyd(self, bmap: _SMap, session: AsyncSession | None = None) -> _SMap:
        out: _SMap = {}
        for s, b in bmap.items():
            if b is None:
                out[s] = None
                continue
            sec = await _resolve_secret(s, b, self._store, session=session)
            vo = b.vault_origin
            if sec is None and self._store is not None:
                vo = None
            elif vo is None and sec is not None:
                vo = _orig(s, b.backend, b.base_url, b.enabled)
            u = {
                "api_key_configured": sec is not None,
                "api_key_hint": mr.make_api_key_hint(sec),
                "vault_origin": vo,
            }
            out[s] = b.model_copy(update=u)
        return out

    async def _sys_resp(
        self, doc: _SD, st: _ST, *, session: AsyncSession | None = None
    ) -> mr.SystemModelsConfig:
        b, priv, _ = _merge(doc, st)
        h = await self._hyd(b, session=session)
        d: dict[str, object] = {
            "revision": doc.revision,
            "vault_revision": doc.cache.vault_revision,
            "allow_private_endpoints": priv,
            "embedding_fingerprint": _fp(h["embedding"]),
        }
        return mr.SystemModelsConfig.model_validate(d | h)

    async def _prj_resp(
        self,
        pid: UUID,
        rev: int,
        pd: _PD,
        pmr: _ST,
        sd: _SD,
        smr: _ST,
        *,
        session: AsyncSession | None = None,
    ) -> mr.ProjectModelsOverrideConfig:
        b, _, _ = _merge(pd, pmr, pid)
        d: dict[str, object] = {
            "project_id": pid,
            "revision": rev,
            "vault_revision": pd.cache_models_vault_revision,
            "system_defaults": await self._sys_resp(sd, smr, session=session),
        }
        h = await self._hyd(b, session=session)
        return mr.ProjectModelsOverrideConfig.model_validate(d | h)

    async def get_system_models(self, principal: UserPrincipal) -> mr.SystemModelsConfig:
        """Read system-wide capability bindings with transparent legacy cache fallback."""
        svc = ss.SettingsService(self._repo)
        try:
            async with self._repo.session() as s:
                await begin_read_snapshot(s)
                sdoc = await svc.read_system_settings_in_session(s, principal)
                st = await _get_ns(s, MODELS_NAMESPACE)
                return await self._sys_resp(sdoc, st, session=s)
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error

    async def update_system_models(
        self,
        principal: UserPrincipal,
        update: mr.SystemModelsConfigUpdate,
        *,
        allow_private_endpoints: bool | None = None,
        on_config_updated: ca.ConfigUpdatedCallback | None = None,
    ) -> mr.SystemModelsConfig:
        """Atomically update system capability bindings, vault CAS slots, and legacy cache."""
        epriv = self._epriv(allow_private_endpoints)
        svc = ss.SettingsService(self._repo)
        saved_m: list[mr.SystemModelsConfig] = []

        async def _tx(s: AsyncSession, cur: _SD) -> tuple[_SD, list[str]]:
            saved_m.clear()
            cur_m = await _get_ns(s, MODELS_NAMESPACE)
            cb, cpriv, _ = _merge(cur, cur_m)
            ap = update.allow_private_endpoints
            npriv = cpriv if ap is None else ap
            lp, ep, _, nb = await _plan_all(
                s, self._store, cb, update, _LSYS, True, epriv and npriv
            )
            lb, eb = _bump(lp), _bump(ep)
            pv = cur.cache.vault_revision
            nv = pv + int(lb)
            tx = ca.require_session_secret_store(self._store) if (lb or eb) else None
            nc = _sync_legacy(nb, _LSYS, cur.cache).model_copy(update={"vault_revision": nv})
            nxt = cur.model_copy(update={"cache": nc, "revision": cur.revision + 1})
            row = await _commit_ns(s, tx, (lp, ep, (pv, nv)), nb, nxt, npriv=npriv)
            saved_m.append(await self._sys_resp(nxt, row, session=s))
            fset = update.model_fields_set
            changed = [f"models.{sl}" for sl in mr.CAPABILITY_SLOTS if sl in fset]
            if "allow_private_endpoints" in fset:
                changed.append("models.allow_private_endpoints")
            return nxt, changed

        try:
            saved = await svc.mutate_system_settings_document(
                principal,
                expected_revision=update.expected_revision,
                transform=_tx,
            )
        except SecretSlotConflict as exc:
            raise ss.SettingsConflict("SETTINGS_CONFLICT", _CONFLICT) from exc
        await ca.notify_config_updated(on_config_updated, saved)
        return saved_m[-1]

    async def get_project_models(
        self, principal: UserPrincipal, project_id: UUID
    ) -> mr.ProjectModelsOverrideConfig:
        """Read project-level capability overrides with legacy cache_models fallback."""
        svc = ss.SettingsService(self._repo)
        try:
            async with self._repo.session() as s:
                await begin_read_snapshot(s)
                pd, rev, sd = await svc.read_project_settings_document_in_session(
                    s, principal, project_id
                )
                smr = await _get_ns(s, MODELS_NAMESPACE)
                pmr = await _get_ns(s, MODELS_NAMESPACE, project_id)
                return await self._prj_resp(project_id, rev, pd, pmr, sd, smr, session=s)
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error

    async def update_project_models(
        self,
        principal: UserPrincipal,
        project_id: UUID,
        update: mr.ProjectModelsOverrideUpdate,
        *,
        allow_private_endpoints: bool | None = None,
    ) -> mr.ProjectModelsOverrideConfig:
        """Atomically update project overrides, scoped vault CAS slots, and legacy cache_models."""
        epriv = self._epriv(allow_private_endpoints)
        sec_op = any(
            (u := getattr(update, s)) is not None and (u.api_key is not None or u.clear_api_key)
            for s in mr.CAPABILITY_SLOTS
        )
        extra = (pm.PermissionAction.CREDENTIALS_MANAGE_PRIVATE,) if sec_op else ()
        holder: list[mr.ProjectModelsOverrideConfig] = []

        async def _tx(s: AsyncSession, cp: _PD, req: _ReqP) -> tuple[_PD, list[str]]:
            holder.clear()
            smr = await _get_ns(s, MODELS_NAMESPACE)
            spriv = bool(smr.document.get("allow_private_endpoints", True)) if smr else True
            prow = await _get_ns(s, MODELS_NAMESPACE, project_id)
            cb, _, _ = _merge(cp, prow, project_id)
            lp, ep, lo, nb = await _plan_all(
                s, self._store, cb, update, _LPRJ, False, epriv and spriv
            )
            lb, eb = _bump(lp), _bump(ep)
            if (lb or eb) and not sec_op:
                await req((pm.PermissionAction.CREDENTIALS_MANAGE_PRIVATE,))
            pv = cp.cache_models_vault_revision
            nv = pv + int(lb)
            tx = ca.require_session_secret_store(self._store) if (lb or eb) else None
            up: dict[str, Any] = {
                "cache_models": _sync_legacy(nb, _LPRJ),
                "cache_models_vault_revision": nv,
                "cache_models_rerank_vault_origin": lo["rerank"],
                "cache_models_classifier_vault_origin": lo["classifier"],
            }
            np = cp.model_copy(update=up)
            row = await _commit_ns(s, tx, (lp, ep, (pv, nv)), nb, np, pid=project_id)
            sd, _ = ss.system_document(await _get_ns(s, sm.SETTINGS_NAMESPACE))
            nr = update.expected_revision + 1
            holder.append(await self._prj_resp(project_id, nr, np, row, sd, smr, session=s))
            fset = update.model_fields_set
            changed = [f"models.{sl}" for sl in mr.CAPABILITY_SLOTS if sl in fset]
            return np, changed

        try:
            await ss.SettingsService(self._repo).mutate_project_settings_document(
                principal,
                project_id,
                expected_revision=update.expected_revision,
                extra_permissions=extra,
                transform=_tx,
            )
        except SecretSlotConflict as exc:
            raise ss.SettingsConflict("SETTINGS_CONFLICT", _CONFLICT) from exc
        return holder[-1]

    async def _project_slot_in_session(self, s: AsyncSession, slot: _S, project_id: UUID) -> _B:
        p_row = await _get_ns(s, sm.SETTINGS_NAMESPACE, project_id)
        pm_row = await _get_ns(s, MODELS_NAMESPACE, project_id)
        pb, _, _ = _merge(ss.project_document(p_row), pm_row, project_id)
        return pb[slot]

    async def _effective_in_session(
        self, s: AsyncSession, slot: _S, *, project_id: UUID | None = None
    ) -> tuple[_B, bool]:
        sdoc, _ = ss.system_document(await _get_ns(s, sm.SETTINGS_NAMESPACE))
        sb, spriv, _ = _merge(sdoc, await _get_ns(s, MODELS_NAMESPACE))
        win = sb[slot]
        if project_id is not None:
            pb_slot = await self._project_slot_in_session(s, slot, project_id)
            if pb_slot is not None:
                win = pb_slot
        return win, self._priv and spriv

    async def resolve_probe_context(
        self, slot: _S, *, project_id: UUID | None = None
    ) -> tuple[_B, bool]:
        """Resolve effective binding and SSRF policy without decrypting any vault secret."""
        async with self._repo.session() as s:
            await begin_read_snapshot(s)
            return await self._effective_in_session(s, slot, project_id=project_id)

    async def resolve_effective_binding(
        self, slot: _S, *, project_id: UUID | None = None
    ) -> tuple[_B, str | None, bool]:
        """Resolve effective (binding, api_key, allow_private) for a slot and optional project."""
        async with self._repo.session() as s:
            await begin_read_snapshot(s)
            win, priv = await self._effective_in_session(s, slot, project_id=project_id)
            sec = await _resolve_secret(slot, win, self._store, session=s)
        return win, sec, priv

    async def resolve_probe_secret(
        self,
        slot: _S,
        *,
        inline_key: SecretStr | None = None,
        target_url: str | None = None,
        project_id: UUID | None = None,
    ) -> str | None:
        """Resolve an inline or same-scope, origin-matched vault secret for model probes."""
        if (inline := ca.clean_secret(inline_key)) is not None:
            return inline
        async with self._repo.session() as s:
            await begin_read_snapshot(s)
            if project_id is not None:
                win = await self._project_slot_in_session(s, slot, project_id)
            else:
                win, _ = await self._effective_in_session(s, slot, project_id=None)
            return await _resolve_secret(slot, win, self._store, target_url=target_url, session=s)

    async def resolve_embedder(
        self,
        project_id: UUID | None = None,
        *,
        http_client: _Http = None,
        strict_dimensions: bool = True,
    ) -> ce.EmbeddingAdapter | None:
        """Resolve the effective embedding adapter for system or project scope."""
        b, sec, priv = await self.resolve_effective_binding("embedding", project_id=project_id)
        return build_embedder_from_binding(b, sec, priv, strict_dimensions, http_client)

    async def resolve_reranker(
        self, project_id: UUID | None = None, *, http_client: _Http = None
    ) -> cr.RerankerAdapter | None:
        """Resolve the effective reranker adapter for system or project scope."""
        b, sec, priv = await self.resolve_effective_binding("rerank", project_id=project_id)
        return build_reranker_from_binding(b, sec, priv, http_client)

    async def resolve_decisions_classifier(
        self, project_id: UUID | None = None, *, http_client: _Http = None
    ) -> cc.QueryClassifierAdapter | None:
        """Resolve the effective decisions/volatility classifier for system or project scope."""
        b, sec, priv = await self.resolve_effective_binding("decisions", project_id=project_id)
        return build_decisions_classifier_from_binding(b, sec, priv, http_client)
