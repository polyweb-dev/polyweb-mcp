"""Model Registry helpers: vault slot naming, adapter builders, legacy cache bridge, CAS."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import partial
from typing import Any, Final, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters import cache_reranker as cr
from polyweb.infrastructure import cache_scrubber as scrub
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import model_registry as mr
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.persistence import settings as ps
from polyweb.services import cache_admin as ca
from polyweb.services import cache_admin_probes as probes
from polyweb.services import secret_slots as slots_mod
from polyweb.services import settings as ss
from polyweb.services.cache_policy import embedding_fingerprint
from polyweb.services.secret_slots import (
    PreparedVaultPlan,
    SecretSlotService,
    SessionSecretStore,
    clean_secret,
    plan_needs_bump,
    require_session_secret_store,
)

MODELS_NAMESPACE: Final = mr.MODELS_NAMESPACE
MODELS_SCHEMA_VERSION: Final = 1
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


def model_vault_slot_name(slot: str, rev: int = 0, *, project_id: UUID | None = None) -> str:
    """Return the revision-scoped encrypted vault slot name for a capability."""
    bad_rev = isinstance(rev, bool) or not isinstance(rev, int) or rev < 0
    if slot not in mr.CAPABILITY_SLOTS or bad_rev:
        raise ValueError(f"invalid capability slot or vault_revision: {slot!r}, {rev!r}")
    if project_id is None:
        if slot in _LSYS:
            return ca.vault_slot_name(_LSYS[slot], rev)
        return slots_mod.format_vault_slot_name("models.system", slot, rev)
    if slot in _LPRJ:
        return ca.project_vault_slot_name(project_id, _LPRJ[slot], rev)
    return slots_mod.format_vault_slot_name(f"models.project.{project_id}", slot, rev)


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
    if slot == "decisions" and url is None:
        return cm.default_classifier_base_url(cm.ClassifierBackendKind(be))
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
    try:
        p = urlsplit(eff)
        port = p.port
    except ValueError:
        return "custom", "custom"
    host = (p.hostname or "").rstrip(".").lower()
    priv = scrub.is_private_or_internal_host(host)
    for pr in mr.MODEL_PROVIDER_PRESETS:
        if slot not in pr.supported_capabilities:
            continue
        dp = urlsplit(pr.default_base_url or "")
        dh = (dp.hostname or "").lower()
        if dh and pr.deployment_mode == "cloud" and (host == dh or host.endswith(f".{dh}")):
            return pr.id, "cloud"
        if priv and dp.port and port == dp.port and pr.id in ("ollama", "lm_studio"):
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


def _from_leg(src: object, slot: mr.ActiveCapabilitySlot, vs: str | None, orig: str | None) -> _B:
    px = _LSYS[slot]
    if (be_e := getattr(src, f"{px}_backend")) is None:
        return None
    be, u, m = be_e.value, getattr(src, f"{px}_base_url"), getattr(src, f"{px}_model")
    en = be != "none"
    dims = getattr(src, "embedding_dimensions", None) if slot == "embedding" else None
    pid, mode = infer_preset_and_mode(slot, be, u)
    default_t_ms = _DECISIONS_DEFAULT_TIMEOUT_MS if slot == "decisions" else 5000
    t_ms = getattr(src, f"{px}_timeout_ms", default_t_ms)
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
    px = _LSYS[slot]
    ov = getattr(src, f"{px}_vault_slot", None) if slot != "embedding" else None
    vs = ov if ov is not None else model_vault_slot_name(slot, src.vault_revision)
    orig: str | None = None
    if isinstance(src, cm.EffectiveCachePolicy) and ov:
        be = getattr(src, f"{px}_backend")
        if be is not None:
            orig = _orig(slot, be.value, getattr(src, f"{px}_base_url"), be.value != "none")
    res = _from_leg(src, slot, vs, orig)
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
    is_legacy_sys = b.vault_slot.startswith("cache.") and not b.vault_slot.startswith(
        "cache.project."
    )
    exp = (
        b.vault_origin or _orig(slot, b.backend, b.base_url, b.enabled)
        if is_legacy_sys
        else b.vault_origin
    )
    return await SecretSlotService(store).resolve_same_origin_secret(
        None,
        slot_name=b.vault_slot,
        target_origin=cm.cache_endpoint_origin(eff),
        saved_origin=exp,
        session=session,
    )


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
    if b is None or not b.enabled or b.backend not in ("systemone_http", "gemini"):
        return None
    return cc.build_query_classifier(
        backend=cm.ClassifierBackendKind(b.backend), **_akw(b, key, ok, http)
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


_bump = plan_needs_bump


async def _plan_slot(
    s: AsyncSession | None,
    store: AsyncSecretStore | None,
    sl: _S,
    prev: _B,
    u: mr.CapabilityBindingUpdate | None,
    rst: bool,
) -> tuple[tuple[str | None, bool], _B, str | None]:
    slots_svc = SecretSlotService(store)
    if rst:
        has = prev is not None and (
            prev.vault_origin is not None
            or (
                bool(prev.vault_slot)
                and await slots_svc.slot_configured(prev.vault_slot or "", session=s)
            )
        )
        return (None, has), None, None
    if u is None:
        return (None, False), prev, (prev.vault_origin if prev else None)
    nk, no = clean_secret(u.api_key), _orig(sl, u.backend, u.base_url, u.enabled)
    if nk is not None and no is None:
        raise ss.SettingsValidationError(f"{sl} api_key requires an active HTTP endpoint")
    ps = prev.vault_origin if prev is not None else None
    pc = _orig(sl, prev.backend, prev.base_url, prev.enabled) if prev is not None else None
    chg = (pc != no) or (ps is not None and ps != pc)
    has = ps is not None
    if not has and prev is not None and prev.vault_slot and nk is None and not u.clear_api_key:
        has = await slots_svc.slot_configured(prev.vault_slot, session=s)
    tomb = u.clear_api_key or (chg and nk is None and has)
    orig = None if tomb else (no if (nk is not None or has) else None)
    prev_dims = prev.dimensions if prev is not None and prev.dimensions is not None else 512
    dims = (u.dimensions if u.dimensions is not None else prev_dims) if sl == "embedding" else None
    ex = {"api_key", "clear_api_key"}
    d = u.model_dump(exclude=ex) | {"dimensions": dims, "vault_origin": orig}
    return (None if tomb else nk, tomb), mr.CapabilityBinding.model_validate(d), orig


async def _plan_all(
    s: AsyncSession | None,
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
            cm.validate_model_endpoint_url(url, allow_private=priv)
    return lp, ep, lo, nb


async def _prepare_plans(
    store: AsyncSecretStore | SessionSecretStore | None,
    lp: _Plan,
    ep: _Plan,
    *,
    prev_lrev: int,
    prev_erev: int,
    pid: UUID | None = None,
) -> tuple[PreparedVaultPlan | None, PreparedVaultPlan | None]:
    lb, eb = plan_needs_bump(lp), plan_needs_bump(ep)
    if not (lb or eb):
        return None, None
    svc = SecretSlotService(require_session_secret_store(store))
    pl: PreparedVaultPlan | None = None
    pe: PreparedVaultPlan | None = None
    if lb:
        sl = ca.VAULT_SLOTS if pid is None else ca.PROJECT_VAULT_SLOTS
        fn = ca.vault_slot_name if pid is None else partial(ca.project_vault_slot_name, pid)
        pl = await svc.prepare_plan(
            lp, prev_rev=prev_lrev, next_rev=prev_lrev + 1, slots=sl, slot_fn=fn
        )
    if eb:
        esl = ("llm",) if pid is None else ("embedding", "llm")
        efn = partial(model_vault_slot_name, project_id=pid)
        pe = await svc.prepare_plan(
            ep, prev_rev=prev_erev, next_rev=prev_erev + 1, slots=esl, slot_fn=efn
        )
    return pl, pe


async def _apply_legacy_plan(
    s: AsyncSession,
    tx: AsyncSecretStore | SessionSecretStore | None,
    lp: _Plan,
    *,
    prev_rev: int,
    next_rev: int,
    pid: UUID | None = None,
    prepared: PreparedVaultPlan | None = None,
) -> None:
    sl = ca.VAULT_SLOTS if pid is None else ca.PROJECT_VAULT_SLOTS
    fn = ca.vault_slot_name if pid is None else partial(ca.project_vault_slot_name, pid)
    await SecretSlotService(tx).apply_plan_in_session(
        s, lp, prev_rev=prev_rev, next_rev=next_rev, slots=sl, slot_fn=fn, prepared=prepared
    )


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
    tx: AsyncSecretStore | SessionSecretStore | None,
    plans: tuple[_Plan, _Plan, tuple[int, int]],
    nb: _SMap,
    doc: _SD | _PD,
    *,
    pid: UUID | None = None,
    npriv: bool | None = None,
    prepared: tuple[PreparedVaultPlan | None, PreparedVaultPlan | None] = (None, None),
    apply_legacy: bool = True,
    settings_svc: ss.SettingsService | None = None,
) -> ps.StoredSettings:
    lp, ep, lr = plans
    lb, eb = plan_needs_bump(lp), plan_needs_bump(ep)
    if lr[1] != lr[0] + int(lb):
        raise ValueError(f"legacy vault revision mismatch: {lr} for bump={lb}")
    tx_store = require_session_secret_store(tx) if (lb or eb) else None
    lmap, ek = (_LSYS, "llm_vault_revision") if pid is None else (_LPRJ, "models_vault_revision")
    mrw = await _get_ns(s, MODELS_NAMESPACE, pid)
    mrev, per = (0, 0) if mrw is None else (mrw.revision, int(mrw.document.get(ek, 0)))
    ner = per + int(eb)
    if tx_store is not None and apply_legacy and lb:
        await _apply_legacy_plan(
            s, tx_store, lp, prev_rev=lr[0], next_rev=lr[1], pid=pid, prepared=prepared[0]
        )
    if tx_store is not None and eb:
        esl = ("llm",) if pid is None else ("embedding", "llm")
        efn = partial(model_vault_slot_name, project_id=pid)
        await SecretSlotService(tx_store).apply_plan_in_session(
            s, ep, prev_rev=per, next_rev=ner, slots=esl, slot_fn=efn, prepared=prepared[1]
        )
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
    if pid is None:
        pay["allow_private_endpoints"] = True if npriv is None else npriv
    svc = settings_svc or ss.SettingsService(cast(Any, None))
    return await svc.cas_namespace_in_session(
        s,
        namespace=MODELS_NAMESPACE,
        schema_version=MODELS_SCHEMA_VERSION,
        document=pay,
        expected_revision=mrev,
        project_id=pid,
    )
