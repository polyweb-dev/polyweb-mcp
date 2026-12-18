"""Shared Model & Intelligence Registry: vault CAS, legacy bridging, capability resolution."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters import cache_reranker as cr
from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import model_registry as mr
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models.users import UserPrincipal
from polyweb.persistence import settings as ps
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services import cache_admin as ca
from polyweb.services import model_registry_bridge as br
from polyweb.services import settings as ss
from polyweb.services.model_registry_bridge import (
    MODELS_NAMESPACE,
    MODELS_SCHEMA_VERSION,
    binding_from_cache_policy,
    build_decisions_classifier_from_binding,
    build_embedder_from_binding,
    build_reranker_from_binding,
    infer_preset_and_mode,
    model_vault_slot_name,
    resolve_binding_secret,
    sanitize_model_error,
)
from polyweb.services.secret_slots import PreEncryptingSecretStore, clean_secret

__all__ = [
    "MODELS_NAMESPACE",
    "MODELS_SCHEMA_VERSION",
    "ModelRegistryService",
    "binding_from_cache_policy",
    "build_decisions_classifier_from_binding",
    "build_embedder_from_binding",
    "build_reranker_from_binding",
    "infer_preset_and_mode",
    "model_vault_slot_name",
    "resolve_binding_secret",
    "sanitize_model_error",
]

_CONFLICT: Final = "the settings operation conflicts with existing data"

type _S = mr.CapabilitySlot
type _B = mr.CapabilityBinding | None
type _SMap = dict[_S, _B]
type _Http = httpx.AsyncClient | None
type _SD = sm.SystemSettingsDocument
type _PD = pm.ProjectSettingsDocument
type _ST = ps.StoredSettings | None
type _ReqP = Callable[[Sequence[pm.PermissionAction]], Awaitable[None]]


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
            sec = await br._resolve_secret(s, b, self._store, session=session)
            vo = b.vault_origin
            if sec is None and self._store is not None:
                vo = None
            elif vo is None and sec is not None:
                vo = br._orig(s, b.backend, b.base_url, b.enabled)
            u = {
                "api_key_configured": sec is not None,
                "api_key_hint": mr.make_api_key_hint(sec),
                "vault_origin": vo,
            }
            out[s] = b.model_copy(update=u)
        return out

    async def _sys_resp(
        self,
        doc: _SD,
        st: _ST,
        *,
        session: AsyncSession | None = None,
        runtime_priv: bool | None = None,
    ) -> mr.SystemModelsConfig:
        b, priv, _ = br._merge(doc, st)
        h = await self._hyd(b, session=session)
        eff_priv = (self._priv if runtime_priv is None else runtime_priv) and priv
        d: dict[str, object] = {
            "revision": doc.revision,
            "vault_revision": doc.cache.vault_revision,
            "allow_private_endpoints": eff_priv,
            "embedding_fingerprint": br._fp(h["embedding"]),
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
        runtime_priv: bool | None = None,
    ) -> mr.ProjectModelsOverrideConfig:
        b, _, _ = br._merge(pd, pmr, pid)
        d: dict[str, object] = {
            "project_id": pid,
            "revision": rev,
            "vault_revision": pd.cache_models_vault_revision,
            "system_defaults": await self._sys_resp(
                sd, smr, session=session, runtime_priv=runtime_priv
            ),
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
                st = await br._get_ns(s, MODELS_NAMESPACE)
                return await self._sys_resp(sdoc, st, session=s)
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error

    async def _prepare_system_plans(
        self,
        svc: ss.SettingsService,
        principal: UserPrincipal,
        update: mr.SystemModelsConfigUpdate,
        epriv: bool,
    ) -> tuple[br.PreparedVaultPlan | None, br.PreparedVaultPlan | None]:
        if not isinstance(self._store, PreEncryptingSecretStore):
            return None, None
        try:
            async with self._repo.session() as s:
                await begin_read_snapshot(s)
                cur = await svc.read_system_settings_in_session(
                    s, principal, permission=pm.PermissionAction.SYSTEM_SETTINGS_WRITE
                )
                if cur.revision != update.expected_revision:
                    raise ss.SettingsRevisionConflict()
                cur_m = await br._get_ns(s, MODELS_NAMESPACE)
                cb, cpriv, per = br._merge(cur, cur_m)
                ap = update.allow_private_endpoints
                npriv = cpriv if ap is None else ap
                lp, ep, _, _ = await br._plan_all(
                    s, self._store, cb, update, br._LSYS, True, epriv and npriv
                )
                prev_lrev = cur.cache.vault_revision
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error
        return await br._prepare_plans(self._store, lp, ep, prev_lrev=prev_lrev, prev_erev=per)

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
        prep_lp, prep_ep = await self._prepare_system_plans(svc, principal, update, epriv)

        async def _tx(s: AsyncSession) -> tuple[_SD, mr.SystemModelsConfig]:
            cur, _ = ss.system_document(await br._get_ns(s, sm.SETTINGS_NAMESPACE))
            if cur.revision != update.expected_revision:
                raise ss.SettingsRevisionConflict()
            cur_m = await br._get_ns(s, MODELS_NAMESPACE)
            cb, cpriv, _ = br._merge(cur, cur_m)
            ap = update.allow_private_endpoints
            npriv = cpriv if ap is None else ap
            lp, ep, _, nb = await br._plan_all(
                s, self._store, cb, update, br._LSYS, True, epriv and npriv
            )
            lb, eb = br.plan_needs_bump(lp), br.plan_needs_bump(ep)
            pv = cur.cache.vault_revision
            nv = pv + int(lb)
            tx = br.require_session_secret_store(self._store) if (lb or eb) else None
            nc = br._sync_legacy(nb, br._LSYS, cur.cache).model_copy(update={"vault_revision": pv})
            fset = update.model_fields_set
            changed = [f"models.{sl}" for sl in mr.CAPABILITY_SLOTS if sl in fset]
            if "allow_private_endpoints" in fset:
                changed.append("models.allow_private_endpoints")

            async def _before_commit(
                session: AsyncSession, saved_doc: _SD, prev_doc: _SD | None
            ) -> None:
                prev_rev = prev_doc.cache.vault_revision if prev_doc is not None else pv
                await br._apply_legacy_plan(
                    session,
                    tx,
                    lp,
                    prev_rev=prev_rev,
                    next_rev=saved_doc.cache.vault_revision,
                    prepared=prep_lp,
                )

            saved = await svc.apply_system_settings_in_session(
                s,
                principal,
                sm.SystemSettingsUpdate(
                    expected_revision=update.expected_revision,
                    routing=cur.routing,
                    execution=cur.execution,
                    trace=cur.trace,
                    safety_limits=cur.safety_limits,
                    cache=nc,
                ),
                bump_cache_vault_revision=lb,
                before_commit=_before_commit if lb else None,
                extra_audit_fields=changed,
            )
            row = await br._commit_ns(
                s,
                tx,
                (lp, ep, (pv, nv)),
                nb,
                saved,
                npriv=npriv,
                prepared=(prep_lp, prep_ep),
                apply_legacy=False,
                settings_svc=svc,
            )
            return saved, await self._sys_resp(saved, row, session=s, runtime_priv=epriv)

        try:
            saved, resp = await svc.run_system_transaction(principal, _tx)
        except SecretSlotConflict as exc:
            raise ss.SettingsConflict("SETTINGS_CONFLICT", _CONFLICT) from exc
        await ca.notify_config_updated(on_config_updated, saved)
        return resp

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
                smr = await br._get_ns(s, MODELS_NAMESPACE)
                pmr = await br._get_ns(s, MODELS_NAMESPACE, project_id)
                return await self._prj_resp(project_id, rev, pd, pmr, sd, smr, session=s)
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error

    async def _prepare_project_plans(
        self,
        svc: ss.SettingsService,
        principal: UserPrincipal,
        project_id: UUID,
        update: mr.ProjectModelsOverrideUpdate,
        extra: Sequence[pm.PermissionAction],
        epriv: bool,
    ) -> tuple[br.PreparedVaultPlan | None, br.PreparedVaultPlan | None]:
        if not isinstance(self._store, PreEncryptingSecretStore):
            return None, None
        perms = (pm.PermissionAction.SETTINGS_WRITE, *extra)
        try:
            async with self._repo.session() as s:
                await begin_read_snapshot(s)
                cp, rev, _ = await svc.read_project_settings_document_in_session(
                    s, principal, project_id, permissions=perms
                )
                if rev != update.expected_revision:
                    raise ss.SettingsRevisionConflict()
                smr = await br._get_ns(s, MODELS_NAMESPACE)
                spriv = bool(smr.document.get("allow_private_endpoints", True)) if smr else True
                prow = await br._get_ns(s, MODELS_NAMESPACE, project_id)
                cb, _, per = br._merge(cp, prow, project_id)
                lp, ep, _, _ = await br._plan_all(
                    s, self._store, cb, update, br._LPRJ, False, epriv and spriv
                )
                prev_lrev = cp.cache_models_vault_revision
                if (br.plan_needs_bump(lp) or br.plan_needs_bump(ep)) and not extra:
                    await svc.read_project_settings_document_in_session(
                        s,
                        principal,
                        project_id,
                        permissions=(pm.PermissionAction.CREDENTIALS_MANAGE_PRIVATE,),
                    )
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error
        return await br._prepare_plans(
            self._store, lp, ep, prev_lrev=prev_lrev, prev_erev=per, pid=project_id
        )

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
        svc = ss.SettingsService(self._repo)
        prep_lp, prep_ep = await self._prepare_project_plans(
            svc, principal, project_id, update, extra, epriv
        )
        holder: list[mr.ProjectModelsOverrideConfig] = []

        async def _tx(s: AsyncSession, cp: _PD, req: _ReqP) -> tuple[_PD, list[str]]:
            holder.clear()
            smr = await br._get_ns(s, MODELS_NAMESPACE)
            spriv = bool(smr.document.get("allow_private_endpoints", True)) if smr else True
            prow = await br._get_ns(s, MODELS_NAMESPACE, project_id)
            cb, _, _ = br._merge(cp, prow, project_id)
            lp, ep, lo, nb = await br._plan_all(
                s, self._store, cb, update, br._LPRJ, False, epriv and spriv
            )
            lb, eb = br.plan_needs_bump(lp), br.plan_needs_bump(ep)
            if (lb or eb) and not sec_op:
                await req((pm.PermissionAction.CREDENTIALS_MANAGE_PRIVATE,))
            pv = cp.cache_models_vault_revision
            nv = pv + int(lb)
            tx = br.require_session_secret_store(self._store) if (lb or eb) else None
            up: dict[str, Any] = {
                "cache_models": br._sync_legacy(nb, br._LPRJ),
                "cache_models_vault_revision": nv,
                "cache_models_rerank_vault_origin": lo["rerank"],
                "cache_models_classifier_vault_origin": lo["classifier"],
            }
            np = cp.model_copy(update=up)
            row = await br._commit_ns(
                s,
                tx,
                (lp, ep, (pv, nv)),
                nb,
                np,
                pid=project_id,
                prepared=(prep_lp, prep_ep),
                settings_svc=svc,
            )
            sd, _ = ss.system_document(await br._get_ns(s, sm.SETTINGS_NAMESPACE))
            nr = update.expected_revision + 1
            holder.append(
                await self._prj_resp(
                    project_id, nr, np, row, sd, smr, session=s, runtime_priv=epriv
                )
            )
            fset = update.model_fields_set
            changed = [f"models.{sl}" for sl in mr.CAPABILITY_SLOTS if sl in fset]
            if lb:
                changed.append("cache_models.vault_revision")
            return np, changed

        try:
            await svc.mutate_project_settings_document(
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
        p_row = await br._get_ns(s, sm.SETTINGS_NAMESPACE, project_id)
        pm_row = await br._get_ns(s, MODELS_NAMESPACE, project_id)
        pb, _, _ = br._merge(ss.project_document(p_row), pm_row, project_id)
        return pb[slot]

    async def _effective_in_session(
        self, s: AsyncSession, slot: _S, *, project_id: UUID | None = None
    ) -> tuple[_B, bool]:
        sdoc, _ = ss.system_document(await br._get_ns(s, sm.SETTINGS_NAMESPACE))
        sb, spriv, _ = br._merge(sdoc, await br._get_ns(s, MODELS_NAMESPACE))
        win = sb[slot]
        if project_id is not None:
            proj_slot = await self._project_slot_in_session(s, slot, project_id)
            if proj_slot is not None:
                win = proj_slot
        return win, self._priv and spriv

    async def resolve_probe_context(
        self, slot: _S, *, project_id: UUID | None = None
    ) -> tuple[_B, bool]:
        """Resolve effective binding and SSRF policy without decrypting any vault secret."""
        try:
            async with self._repo.session() as s:
                await begin_read_snapshot(s)
                return await self._effective_in_session(s, slot, project_id=project_id)
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error

    async def resolve_effective_binding(
        self, slot: _S, *, project_id: UUID | None = None
    ) -> tuple[_B, str | None, bool]:
        """Resolve effective (binding, api_key, allow_private) for a slot and optional project."""
        try:
            async with self._repo.session() as s:
                await begin_read_snapshot(s)
                win, priv = await self._effective_in_session(s, slot, project_id=project_id)
                sec = await br._resolve_secret(slot, win, self._store, session=s)
            return win, sec, priv
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error

    async def resolve_probe_secret(
        self,
        slot: _S,
        *,
        inline_key: SecretStr | None = None,
        target_url: str | None = None,
        project_id: UUID | None = None,
    ) -> str | None:
        """Resolve an inline or origin-matched vault secret for model discovery/health probes.

        Fails closed when ``target_url`` is omitted, and never falls back to system vault
        secrets when ``project_id`` is provided.
        """
        if (inline := clean_secret(inline_key)) is not None:
            return inline
        if target_url is None:
            return None
        try:
            async with self._repo.session() as s:
                await begin_read_snapshot(s)
                if project_id is not None:
                    win = await self._project_slot_in_session(s, slot, project_id)
                else:
                    win, _ = await self._effective_in_session(s, slot, project_id=None)
                return await br._resolve_secret(
                    slot, win, self._store, target_url=target_url, session=s
                )
        except OperationalError as error:
            raise ss.SettingsStorageUnavailable("the settings store is unavailable") from error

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
