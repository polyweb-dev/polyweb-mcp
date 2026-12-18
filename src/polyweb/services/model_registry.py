"""Shared Model & Intelligence Registry: vault CAS, legacy bridging, capability resolution."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import partial
from typing import Any, Final, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr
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


def _from_leg(
    src: object, slot: mr.ActiveCapabilitySlot, vs: str | None, orig: str | None, prj: bool = False
) -> _B:
    px = _LSYS[slot]
    if (be_e := getattr(src, f"{px}_backend")) is None:
        return None
    be, u, m = be_e.value, getattr(src, f"{px}_base_url"), getattr(src, f"{px}_model")
    en = be != ("systemone_mock" if slot == "decisions" else "none")
    dims = getattr(src, "embedding_dimensions", None) if slot == "embedding" else None
    pid, mode = infer_preset_and_mode(slot, be, u)
    o = orig if prj else _orig(slot, be, u, en)
    a = {"enabled": en, "deployment_mode": mode, "provider_preset": pid, "backend": be}
    b = {"base_url": u, "model": m, "dimensions": dims, "vault_slot": vs or None, "vault_origin": o}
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


async def resolve_binding_secret(
    slot: _S, b: _B, store: AsyncSecretStore | None, *, target_url: str | None = None
) -> str | None:
    """Load the scoped vault secret iff target_url matches the binding's vault_origin."""
    if b is None or store is None or not b.vault_slot:
        return None
    eff = target_url if target_url is not None else _eff_url(slot, b.backend, b.base_url, b.enabled)
    exp = b.vault_origin or _orig(slot, b.backend, b.base_url, b.enabled)
    if (to := cm.cache_endpoint_origin(eff)) is None or exp is None or to != exp:
        return None
    raw = await store.get(b.vault_slot)
    return raw.strip() or None if raw is not None else None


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
    return _from_leg(src, cast(mr.ActiveCapabilitySlot, s), vs, orig, not is_sys)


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
        v = slots.get(s)
        sb = (
            mr.CapabilityBinding.model_validate(v).model_copy(update={"vault_slot": vs})
            if isinstance(v, Mapping)
            else None
        )
        if s in lmap:
            leg = _leg_slot(doc, s, lrev, pid)
            stale = st is None or snap.get(s) != _lkey(leg) or (is_sys and sb is None)
            out[s] = leg if stale else sb
        else:
            out[s] = sb
    return out, bool(raw.get("allow_private_endpoints", True)), erev


def _bump(p: _Plan) -> bool:
    return any(v is not None or t for v, t in p.values())


def _plan_slot(
    sl: _S, prev: _B, u: mr.CapabilityBindingUpdate | None, rst: bool
) -> tuple[tuple[str | None, bool], _B, str | None]:
    if rst:
        return (None, prev is not None and prev.vault_origin is not None), None, None
    if u is None:
        return (None, False), prev, (prev.vault_origin if prev else None)
    nk, no = ca.clean_secret(u.api_key), _orig(sl, u.backend, u.base_url, u.enabled)
    if nk is not None and no is None:
        raise ss.SettingsValidationError(f"{sl} api_key requires an active HTTP endpoint")
    po = None
    if prev is not None:
        po = prev.vault_origin or _orig(sl, prev.backend, prev.base_url, prev.enabled)
    tomb = u.clear_api_key or (po is not None and po != no and nk is None)
    orig = None if tomb else (no if nk is not None else po)
    dims = (u.dimensions if u.dimensions is not None else 512) if sl == "embedding" else None
    ex = {"api_key", "clear_api_key"}
    d = u.model_dump(exclude=ex) | {"dimensions": dims, "vault_origin": orig}
    return (None if tomb else nk, tomb), mr.CapabilityBinding.model_validate(d), orig


def _plan_all(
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
        act, nb[sl], orig = _plan_slot(sl, cur_b[sl], u, rst)
        if sl in lmap:
            lp[lmap[sl]], lo[lmap[sl]] = act, orig
        else:
            ep[sl] = act
    for s, b in nb.items():
        if b is not None and (url := _eff_url(s, b.backend, b.base_url, b.enabled) or b.base_url):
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
    tx: ca._SessionSecretStore | None,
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
        await ca._apply_vault_plan(s, tx, lp, prev_rev=lr[0], next_rev=lr[1], slots=sl, slot_fn=fn)
    if tx is not None and _bump(ep):
        esl = ("llm",) if pid is None else ("embedding", "llm")
        efn = partial(model_vault_slot_name, project_id=pid)
        await ca._apply_vault_plan(s, tx, ep, prev_rev=per, next_rev=ner, slots=esl, slot_fn=efn)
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

    async def _hyd(self, bmap: _SMap) -> _SMap:
        out: _SMap = {}
        for s, b in bmap.items():
            sec = await resolve_binding_secret(s, b, self._store) if b else None
            u = {"api_key_configured": sec is not None, "api_key_hint": mr.make_api_key_hint(sec)}
            out[s] = b.model_copy(update=u) if b else None
        return out

    async def _sys_resp(self, doc: _SD, st: _ST) -> mr.SystemModelsConfig:
        b, priv, _ = _merge(doc, st)
        h = await self._hyd(b)
        d: dict[str, object] = {
            "revision": doc.revision,
            "vault_revision": doc.cache.vault_revision,
            "allow_private_endpoints": priv,
            "embedding_fingerprint": _fp(h["embedding"]),
        }
        return mr.SystemModelsConfig.model_validate(d | h)

    async def _prj_resp(
        self, pid: UUID, rev: int, pd: _PD, pmr: _ST, sd: _SD, smr: _ST
    ) -> mr.ProjectModelsOverrideConfig:
        b, _, _ = _merge(pd, pmr, pid)
        d: dict[str, object] = {
            "project_id": pid,
            "revision": rev,
            "vault_revision": pd.cache_models_vault_revision,
            "system_defaults": await self._sys_resp(sd, smr),
        }
        return mr.ProjectModelsOverrideConfig.model_validate(d | await self._hyd(b))

    async def get_system_models(self, principal: UserPrincipal) -> mr.SystemModelsConfig:
        """Read system-wide capability bindings with transparent legacy cache fallback."""
        sdoc = await ss.SettingsService(self._repo).get_system_settings(principal)
        async with self._repo.session() as s:
            await begin_read_snapshot(s)
            st = await _get_ns(s, MODELS_NAMESPACE)
        return await self._sys_resp(sdoc, st)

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
        await ca.require_system_write(self._repo, principal)
        svc = ss.SettingsService(self._repo)
        cur = await svc.get_system_settings(principal)
        if cur.revision != update.expected_revision:
            raise ss.SettingsRevisionConflict()
        async with self._repo.session() as s:
            await begin_read_snapshot(s)
            cur_m = await _get_ns(s, MODELS_NAMESPACE)
        cb, cpriv, _ = _merge(cur, cur_m)
        npriv = cpriv if update.allow_private_endpoints is None else update.allow_private_endpoints
        lp, ep, _, nb = _plan_all(cb, update, _LSYS, True, epriv and npriv)
        lb, eb = _bump(lp), _bump(ep)
        tx = ca._require_session_secret_store(self._store) if (lb or eb) else None
        saved_m: list[ps.StoredSettings] = []

        async def _hook(s: AsyncSession, sv: _SD, pv: _SD | None) -> None:
            lr = ((pv or cur).cache.vault_revision, sv.cache.vault_revision)
            saved_m.append(await _commit_ns(s, tx, (lp, ep, lr), nb, sv, npriv=npriv))

        upd_d: dict[str, Any] = cur.model_dump(exclude={"revision"}) | {
            "expected_revision": update.expected_revision,
            "cache": _sync_legacy(nb, _LSYS, cur.cache),
        }
        try:
            saved = await svc.update_system_settings(
                principal,
                sm.SystemSettingsUpdate.model_validate(upd_d),
                bump_cache_vault_revision=lb,
                before_commit=_hook,
            )
        except SecretSlotConflict as exc:
            raise ss.SettingsConflict("SETTINGS_CONFLICT", _CONFLICT) from exc
        await ca._notify_config_updated(on_config_updated, saved)
        return await self._sys_resp(saved, saved_m[0] if saved_m else None)

    async def get_project_models(
        self, principal: UserPrincipal, project_id: UUID
    ) -> mr.ProjectModelsOverrideConfig:
        """Read project-level capability overrides with legacy cache_models fallback."""
        pd, rev, sd = await ss.SettingsService(self._repo).get_project_settings_document(
            principal, project_id
        )
        async with self._repo.session() as s:
            await begin_read_snapshot(s)
            smr = await _get_ns(s, MODELS_NAMESPACE)
            pmr = await _get_ns(s, MODELS_NAMESPACE, project_id)
        return await self._prj_resp(project_id, rev, pd, pmr, sd, smr)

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
        holder: list[tuple[ps.StoredSettings, _ST]] = []

        async def _tx(s: AsyncSession, cp: _PD, req: _ReqP) -> tuple[_PD, list[str]]:
            smr = await _get_ns(s, MODELS_NAMESPACE)
            spriv = bool(smr.document.get("allow_private_endpoints", True)) if smr else True
            prow = await _get_ns(s, MODELS_NAMESPACE, project_id)
            cb, _, _ = _merge(cp, prow, project_id)
            lp, ep, lo, nb = _plan_all(cb, update, _LPRJ, False, epriv and spriv)
            lb, eb = _bump(lp), _bump(ep)
            if (lb or eb) and not sec_op:
                await req((pm.PermissionAction.CREDENTIALS_MANAGE_PRIVATE,))
            pv = cp.cache_models_vault_revision
            nv = pv + int(lb)
            tx = ca._require_session_secret_store(self._store) if (lb or eb) else None
            up: dict[str, Any] = {
                "cache_models": _sync_legacy(nb, _LPRJ),
                "cache_models_vault_revision": nv,
                "cache_models_rerank_vault_origin": lo["rerank"],
                "cache_models_classifier_vault_origin": lo["classifier"],
            }
            np = cp.model_copy(update=up)
            row = await _commit_ns(s, tx, (lp, ep, (pv, nv)), nb, np, pid=project_id)
            holder.append((row, smr))
            fset = update.model_fields_set
            changed = [f"models.{sl}" for sl in mr.CAPABILITY_SLOTS if sl in fset]
            return np, changed

        try:
            sp, rev, sd = await ss.SettingsService(self._repo).mutate_project_settings_document(
                principal,
                project_id,
                expected_revision=update.expected_revision,
                extra_permissions=extra,
                transform=_tx,
            )
        except SecretSlotConflict as exc:
            raise ss.SettingsConflict("SETTINGS_CONFLICT", _CONFLICT) from exc
        return await self._prj_resp(project_id, rev, sp, holder[0][0], sd, holder[0][1])

    async def resolve_effective_binding(
        self, slot: _S, *, project_id: UUID | None = None
    ) -> tuple[_B, str | None, bool]:
        """Resolve effective (binding, api_key, allow_private) for a slot and optional project."""
        async with self._repo.session() as s:
            await begin_read_snapshot(s)
            sdoc, _ = ss._system_document(await _get_ns(s, sm.SETTINGS_NAMESPACE))
            sb, spriv, _ = _merge(sdoc, await _get_ns(s, MODELS_NAMESPACE))
            win = sb[slot]
            if project_id is not None:
                p_row = await _get_ns(s, sm.SETTINGS_NAMESPACE, project_id)
                pm_row = await _get_ns(s, MODELS_NAMESPACE, project_id)
                pb, _, _ = _merge(ss._project_document(p_row), pm_row, project_id)
                if pb[slot] is not None:
                    win = pb[slot]
        return win, await resolve_binding_secret(slot, win, self._store), self._priv and spriv

    async def resolve_probe_secret(
        self,
        slot: _S,
        *,
        inline_key: SecretStr | None = None,
        target_url: str | None = None,
        project_id: UUID | None = None,
    ) -> str | None:
        """Resolve an inline or origin-matched vault secret for model discovery/health probes."""
        if (inline := ca.clean_secret(inline_key)) is not None:
            return inline
        b, _, _ = await self.resolve_effective_binding(slot, project_id=project_id)
        return await resolve_binding_secret(slot, b, self._store, target_url=target_url)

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
