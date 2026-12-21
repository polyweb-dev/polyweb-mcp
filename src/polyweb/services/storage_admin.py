"""Enterprise storage admin service, dual-rev CAS, SecretSlotService integration, and probes."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models import storage_admin as sa
from polyweb.models.users import UserPrincipal
from polyweb.persistence import database_migrations as dm
from polyweb.persistence.settings import SystemSettingsRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as cs
from polyweb.services import secret_slots as sl
from polyweb.services import settings as ss
from polyweb.services import storage_admin_merge as sam
from polyweb.services import storage_admin_probes as sap
from polyweb.services.audit_events import record_system_event
from polyweb.services.authorization import AuthorizationDenied
from polyweb.services.storage_admin_merge import OtelRuntimeConfig
from polyweb.services.storage_admin_probes import DefaultSqlProbeDriver, SqlProbeDriver

STORAGE_VAULT_SLOTS = sam.STORAGE_VAULT_SLOTS
active_sql_engine, extract_inline_secrets = sam.active_sql_engine, sam.extract_inline_secrets
merge_sql_update, sql_origin, sql_restart_required = (
    sam.merge_sql_update,
    sam.sql_origin,
    sam.sql_restart_required,
)
storage_vault_slot_name, scrub_storage_error, SqlProbeOutcome = (
    sam.storage_vault_slot_name,
    sap.scrub_storage_error,
    sap.SqlProbeOutcome,
)
_SLOTS, _SLOT_FN = STORAGE_VAULT_SLOTS, storage_vault_slot_name
type _ProbeResult = tuple[bool, dict[str, Any], str | None]
type _Secrets = tuple[str | None, str | None, str | None]
type _Prep = sl.PreparedVaultPlan | None


def _vec_sync_kw(fv: sa.VectorStorageConfig, vec: sa.VectorStorageUpdate) -> dict[str, Any]:
    return dict(
        backend=cm.CacheBackendKind(fv.engine),
        qdrant_url=fv.endpoint_url,
        qdrant_collection=fv.collection_name,
        qdrant_api_key=vec.api_key,
        clear_qdrant_api_key=vec.clear_api_key,
    )


def _slot_intents(
    cur: sa.StorageDocument, nxt: sa.StorageDocument, upd: sa.StorageConfigUpdate, sec: _Secrets
) -> tuple[sl.RawSlotIntent, ...]:
    pw, o_key, o_hdr = sec
    s_chg = sql_origin(cur.sql) != sql_origin(nxt.sql)
    o_chg = cm.cache_endpoint_origin(cur.otel.endpoint_url) != cm.cache_endpoint_origin(
        nxt.otel.endpoint_url
    )
    clr_pw = bool(upd.sql and upd.sql.clear_password)
    clr_k = bool(upd.otel and upd.otel.clear_api_key)
    clr_h = bool(upd.otel and upd.otel.clear_auth_headers)
    return (
        ("sql_password", pw, clr_pw or (s_chg and pw is None)),
        ("otel_api_key", o_key, clr_k or (o_chg and o_key is None)),
        ("otel_auth_headers", o_hdr, clr_h or (o_chg and o_hdr is None)),
    )


class StorageAdminService:
    """Enterprise storage configuration, dual-revision CAS, vault slots, and live probes."""

    def __init__(self, repo: SQLiteRepository, store: AsyncSecretStore | None = None) -> None:
        self._repo, self._store, self._slots = repo, store, sl.SecretSlotService(store)

    async def _load_doc(self, ses: AsyncSession | None = None) -> tuple[sa.StorageDocument, int]:
        if ses is None:
            try:
                async with self._repo.session() as s:
                    return await self._load_doc(s)
            except OperationalError as exc:
                raise ss.SettingsStorageUnavailable(
                    "storage settings store is unavailable"
                ) from exc
        stored = await SystemSettingsRepository(ses).get(sa.STORAGE_SETTINGS_NAMESPACE)
        if stored is None:
            return sa.StorageDocument(sql=sam.default_sql_config_from_repo(self._repo)), 0
        if stored.schema_version != sa.STORAGE_SCHEMA_VERSION:
            raise ss.SettingsCorrupt("stored storage settings use an unsupported schema")
        try:
            return sa.StorageDocument.model_validate(stored.document), stored.revision
        except (ValueError, TypeError) as exc:
            raise ss.SettingsCorrupt("stored storage settings are invalid") from exc

    async def _build_response(
        self, doc: sa.StorageDocument, rev: int, cr: ca.CacheSystemConfigResponse, *, priv: bool
    ) -> sa.StorageConfigResponse:
        vr = doc.vault_revision
        pw_ok = await self._slots.read_slot(_SLOT_FN("sql_password", vr)) is not None
        ok_k = await self._slots.read_slot(_SLOT_FN("otel_api_key", vr)) is not None
        ok_h = await self._slots.read_slot(_SLOT_FN("otel_auth_headers", vr)) is not None
        sql_ex: dict[str, Any] = {
            "password_configured": pw_ok,
            "active_engine": active_sql_engine(self._repo),
            "configured_engine": doc.sql.engine,
            "restart_required": sql_restart_required(self._repo, doc.sql),
            "redacted_dsn": sa.format_redacted_dsn(doc.sql, has_password=pw_ok),
        }
        vec_ex: dict[str, Any] = {
            "engine": cr.config.backend.value,
            "endpoint_url": cr.config.qdrant_url,
            "collection_name": cr.config.qdrant_collection,
            "api_key_configured": cr.secrets.qdrant_configured,
            "embedding_fingerprint": cr.embedding_fingerprint,
            "effective_collection_name": cr.effective_qdrant_collection,
        }
        sql_v = sa.SqlStorageView.model_validate(doc.sql.model_dump() | sql_ex)
        vec_v = sa.VectorStorageView.model_validate(doc.vector.model_dump() | vec_ex)
        otel_v = sa.OtelStorageView(
            **doc.otel.model_dump(), api_key_configured=ok_k, auth_headers_configured=ok_h
        )
        return sa.StorageConfigResponse(
            revision=rev,
            cache_revision=cr.revision,
            allow_private_endpoints=priv,
            sql=sql_v,
            vector=vec_v,
            otel=otel_v,
        )

    async def _prepare_vault_plans(
        self, actor: UserPrincipal, upd: sa.StorageConfigUpdate, *, priv: bool
    ) -> tuple[_Prep, _Prep]:
        if not isinstance(self._store, sl.PreEncryptingSecretStore):
            return None, None
        cur, _ = await self._load_doc()
        lc = (
            (await ss.SettingsService(self._repo).get_system_settings(actor)).cache
            if upd.vector
            else None
        )
        draft, pw = self._merge_pillars(cur, upd, allow_private=priv, live_cache=lc)
        o_k, o_h = sam.validate_merged_update(draft, upd, allow_private=priv)
        intents = _slot_intents(cur, draft, upd, (pw, o_k, o_h))
        pmap = {s: (None if t else v, t) for s, v, t in intents}
        vr, p_st, p_vec = cur.vault_revision, None, None
        if sl.plan_needs_bump(pmap):
            p_st = await self._slots.prepare_plan(
                pmap, prev_rev=vr, next_rev=vr + 1, slots=_SLOTS, slot_fn=_SLOT_FN
            )
        if upd.vector is not None and lc is not None:
            p_vec = await cs.prepare_system_cache_vector_vault_plan(
                self._store, lc, **_vec_sync_kw(draft.vector, upd.vector)
            )
        return p_st, p_vec

    async def _sync_vault(
        self,
        ses: AsyncSession,
        cur: sa.StorageDocument,
        nxt: sa.StorageDocument,
        upd: sa.StorageConfigUpdate,
        sec: _Secrets,
        prepared: _Prep = None,
    ) -> int:
        vr = cur.vault_revision
        eff, bump = await self._slots.resolve_plan_in_session(
            ses, _slot_intents(cur, nxt, upd, sec), prev_rev=vr, slot_fn=_SLOT_FN
        )
        if not bump:
            return vr
        await self._slots.apply_plan_in_session(
            ses,
            eff,
            prev_rev=vr,
            next_rev=vr + 1,
            slots=_SLOTS,
            slot_fn=_SLOT_FN,
            prepared=prepared,
        )
        return vr + 1

    async def get_config(
        self, principal: UserPrincipal, *, allow_private: bool = False
    ) -> sa.StorageConfigResponse:
        priv = cs.require_bool(allow_private, "allow_private_endpoints")
        cr = await cs.get_system_cache_config(
            self._repo, self._store, principal, allow_private_endpoints=priv
        )
        doc, rev = await self._load_doc()
        return await self._build_response(doc, rev, cr, priv=priv)

    @staticmethod
    def _merge_pillars(
        cur: sa.StorageDocument,
        upd: sa.StorageConfigUpdate,
        *,
        allow_private: bool,
        live_cache: sm.SystemCacheDefaults | None = None,
    ) -> tuple[sa.StorageDocument, str | None]:
        n_sql, pw = (
            merge_sql_update(cur.sql, upd.sql, allow_private=allow_private)
            if upd.sql
            else (cur.sql, None)
        )
        n_vec = (
            sam.merge_vector_update(cur.vector, upd.vector, live_cache)
            if upd.vector
            else cur.vector
        )
        n_otel = sam.merge_otel_update(cur.otel, upd.otel) if upd.otel else cur.otel
        return sa.StorageDocument(
            sql=n_sql, vector=n_vec, otel=n_otel, vault_revision=cur.vault_revision
        ), pw

    async def update_config(
        self,
        principal: UserPrincipal,
        update: sa.StorageConfigUpdate,
        *,
        allow_private: bool = False,
        on_cache_updated: cs.ConfigUpdatedCallback | None = None,
    ) -> sa.StorageConfigResponse:
        priv = cs.require_bool(allow_private, "allow_private_endpoints")
        if update.vector is not None and update.expected_cache_revision is None:
            raise ss.SettingsValidationError("vector updates require expected_cache_revision")
        await cs.require_system_write(self._repo, principal)
        p_st, p_vec = await self._prepare_vault_plans(principal, update, priv=priv)
        svc, ns = ss.SettingsService(self._repo), sa.STORAGE_SETTINGS_NAMESPACE
        exp_revs = {ns: update.expected_revision}
        if update.expected_cache_revision is not None:
            exp_revs[sm.SETTINGS_NAMESPACE] = update.expected_cache_revision
        pillars = [p for p in ("sql", "vector", "otel") if getattr(update, p) is not None]

        async def _tx(
            ses: AsyncSession,
        ) -> tuple[sa.StorageDocument, int, sm.SystemSettingsDocument | None]:
            cur, rev = await self._load_doc(ses)
            if rev != update.expected_revision:
                raise ss.SettingsRevisionConflict()
            w_p = pm.PermissionAction.SYSTEM_SETTINGS_WRITE
            lc = (
                await cs.read_system_cache_in_session(self._repo, ses, principal, permission=w_p)
                if update.vector
                else None
            )
            draft, pw = self._merge_pillars(cur, update, allow_private=priv, live_cache=lc)
            o_k, o_h = sam.validate_merged_update(draft, update, allow_private=priv)
            vrev = await self._sync_vault(ses, cur, draft, update, (pw, o_k, o_h), p_st)
            final = draft.model_copy(update={"vault_revision": vrev})
            st = await svc.cas_namespace_in_session(
                ses,
                namespace=ns,
                schema_version=sa.STORAGE_SCHEMA_VERSION,
                document=final.model_dump(mode="json"),
                expected_revision=rev,
            )
            await record_system_event(
                ses,
                account_id=pm.DEFAULT_INSTALLATION_ACCOUNT_ID,
                actor=principal,
                action="storage.edit",
                target_type="system_settings",
                target_id=ns,
                detail={"revision": st.revision, "pillars": pillars},
            )
            saved_sys: sm.SystemSettingsDocument | None = None
            if (vec := update.vector) is not None:
                assert update.expected_cache_revision is not None
                saved_sys = await cs.sync_system_cache_vector_in_session(
                    self._repo,
                    ses,
                    self._store,
                    principal,
                    expected_revision=update.expected_cache_revision,
                    allow_private_endpoints=priv,
                    prepared=p_vec,
                    **_vec_sync_kw(final.vector, vec),
                )
            return final, st.revision, saved_sys

        doc, new_rev, saved_sys = await svc.run_system_transaction(
            principal,
            _tx,
            expected_revisions=exp_revs,
            invalidate_resolution_cache=bool(update.vector),
        )
        if saved_sys is not None:
            await cs.notify_config_updated(on_cache_updated, saved_sys)
            cr = await cs.build_cache_config_response(
                saved_sys, self._store, allow_private_endpoints=priv
            )
        else:
            cr = await cs.get_system_cache_config(
                self._repo, self._store, principal, allow_private_endpoints=priv
            )
        return await self._build_response(doc, new_rev, cr, priv=priv)

    async def load_otel_runtime(self) -> OtelRuntimeConfig:
        doc, _ = await self._load_doc()
        vr = doc.vault_revision
        key = await self._slots.read_slot(_SLOT_FN("otel_api_key", vr))
        raw = await self._slots.read_slot(_SLOT_FN("otel_auth_headers", vr))
        return OtelRuntimeConfig(doc.otel, key, sam.parse_stored_otel_headers(raw))

    @staticmethod
    def _resolve_sql_target(
        saved: sa.SqlStorageConfig, draft: sa.SqlStorageUpdate | None, *, priv: bool
    ) -> tuple[sa.SqlStorageConfig, str | None]:
        if draft is not None:
            return merge_sql_update(saved, draft, allow_private=priv)
        if saved.engine != "sqlite":
            if not saved.host:
                raise ss.SettingsValidationError(f"{saved.engine} configuration requires host")
            port = saved.port or sa.DEFAULT_SQL_PORTS.get(saved.engine) or 5432
            sam.validate_sql_endpoint(sam.normalize_sql_host(saved.host), port, allow_private=priv)
        return saved, None

    async def _probe_sql(
        self,
        saved: sa.StorageDocument,
        draft: sa.SqlStorageUpdate | None,
        *,
        priv: bool,
        sql_driver: SqlProbeDriver | None,
        secrets: list[str | None],
    ) -> _ProbeResult:
        target, in_pw = self._resolve_sql_target(saved.sql, draft, priv=priv)
        skip = in_pw is not None or bool(draft and draft.clear_password)
        same_o = sql_origin(target) == sql_origin(saved.sql)
        st_pw = (
            await self._slots.read_slot(_SLOT_FN("sql_password", saved.vault_revision))
            if target.engine != "sqlite" and same_o and not skip
            else None
        )
        secrets.extend((in_pw, st_pw))
        head = await asyncio.to_thread(dm.migration_head)
        use_act = draft is None or "database" not in draft.model_fields_set
        drv = sql_driver or DefaultSqlProbeDriver(
            sam.active_sqlite_path(self._repo) if use_act else None, allow_private=priv
        )
        out = await drv.probe(target, password=in_pw if skip else st_pw, expected_head=head)
        s_ok, err = out.alembic_revision == head, out.error
        if out.reachable and not err and not out.permissions_ok:
            err = "Database account lacks required schema permissions"
        elif out.reachable and not err and not s_ok:
            err = f"Alembic schema mismatch: {out.alembic_revision or 'unversioned'} != {head}"
        det: dict[str, Any] = {
            "engine": target.engine,
            "active_engine": active_sql_engine(self._repo),
        }
        det |= {"reachable": out.reachable, "permissions_ok": out.permissions_ok}
        det |= {"alembic_revision": out.alembic_revision, "alembic_head": head}
        det |= {"schema_compatible": s_ok, "server_version": out.server_version}
        det |= {"ssl_mode": target.ssl_mode}
        det |= {"restart_required": sql_restart_required(self._repo, target)}
        return out.reachable and out.permissions_ok and s_ok, det, err

    async def _resolve_otel_headers(
        self,
        saved: sa.StorageDocument,
        draft: sa.OtelStorageUpdate | None,
        url: str,
        sec: list[str | None],
    ) -> dict[str, str]:
        s_o, t_o = cm.cache_endpoint_origin(saved.otel.endpoint_url), cm.cache_endpoint_origin(url)
        vr, get = saved.vault_revision, self._slots.resolve_same_origin_secret
        clr_k, clr_h = bool(draft and draft.clear_api_key), bool(draft and draft.clear_auth_headers)
        in_k, in_h = (
            (None if not draft or clr_k else draft.api_key),
            (None if not draft or clr_h else draft.auth_headers),
        )
        key = (
            None
            if clr_k
            else await get(
                in_k, slot_name=_SLOT_FN("otel_api_key", vr), target_origin=t_o, saved_origin=s_o
            )
        )
        raw_h = (
            None
            if clr_h
            else await get(
                in_h,
                slot_name=_SLOT_FN("otel_auth_headers", vr),
                target_origin=t_o,
                saved_origin=s_o,
            )
        )
        sec.extend((key, raw_h))
        hdrs = (
            sa.parse_auth_headers(raw_h) if in_h and raw_h else sam.parse_stored_otel_headers(raw_h)
        )
        sec.extend(hdrs.values())
        if key and not any(k.lower() == "authorization" for k in hdrs):
            hdrs["Authorization"] = f"Bearer {key}"
        return hdrs

    async def _probe_otel(
        self,
        saved: sa.StorageDocument,
        draft: sa.OtelStorageUpdate | None,
        *,
        priv: bool,
        http_client: httpx.AsyncClient | None,
        secrets: list[str | None],
    ) -> _ProbeResult:
        target = sam.merge_otel_update(saved.otel, draft) if draft is not None else saved.otel
        if target.mode == "none":
            return True, {"mode": "none", "detail": "OTel trace export is disabled"}, None
        db_p = sam.active_sqlite_path(self._repo)
        loc_ok = (
            (await asyncio.to_thread(sap.probe_sqlite_file, db_p)).reachable
            if target.mode in ("local", "dual") and db_p
            else True
        )
        if target.mode == "local":
            return (
                loc_ok,
                {"mode": "local", "local_store_ok": loc_ok},
                None if loc_ok else "Local trace store unreachable",
            )
        req = "OTLP endpoint_url is required"
        if not (
            url := sam.validate_endpoint(target.endpoint_url, allow_private=priv, required_msg=req)
        ):
            return False, {"mode": target.mode}, req
        hdrs = await self._resolve_otel_headers(saved, draft, url, secrets)
        o_ok, code, err, p_mode = await sap.probe_otlp(
            url, target.protocol, hdrs, http_client, allow_private=priv
        )
        if o_ok and not loc_ok:
            err = "Local SQLite trace store is unreachable in dual mode"
        det: dict[str, Any] = {"mode": target.mode, "protocol": target.protocol}
        det |= {"local_store_ok": loc_ok, "otlp_reachable": o_ok, "http_status": code}
        if p_mode is not None:
            det["probe_mode"] = p_mode
        return o_ok and loc_ok, det, err

    async def test_connection(
        self,
        principal: UserPrincipal,
        request: sa.StorageTestConnectionRequest,
        *,
        allow_private: bool = False,
        cache_db_path: Path | str | None = None,
        http_client: httpx.AsyncClient | None = None,
        sql_driver: SqlProbeDriver | None = None,
    ) -> sa.StorageTestConnectionResponse:
        priv = cs.require_bool(allow_private, "allow_private_endpoints")
        await cs.require_system_write(self._repo, principal)
        saved, _ = await self._load_doc()
        started, collected, details = time.perf_counter(), extract_inline_secrets(request), {}
        try:
            if request.pillar == "sql":
                ok, details, err = await self._probe_sql(
                    saved, request.sql, priv=priv, sql_driver=sql_driver, secrets=collected
                )
            elif request.pillar == "vector":
                ok, details, err = await sap.probe_vector_store(
                    self._repo,
                    self._store,
                    principal,
                    saved.vector,
                    request.vector,
                    allow_private=priv,
                    cache_db_path=cache_db_path,
                    http_client=http_client,
                )
            else:
                ok, details, err = await self._probe_otel(
                    saved, request.otel, priv=priv, http_client=http_client, secrets=collected
                )
        except (AuthorizationDenied, ss.SettingsCorrupt, ss.SettingsStorageUnavailable):
            raise
        except (ss.SettingsValidationError, ValueError) as exc:
            ok, err = False, str(exc)
        except Exception as exc:
            ok, err = False, f"Storage probe failed ({type(exc).__name__})"
        return sa.StorageTestConnectionResponse(
            ok=ok,
            pillar=request.pillar,
            latency_ms=round(max(0.0, (time.perf_counter() - started) * 1000.0), 2),
            details=details,
            error=scrub_storage_error(err, secrets=collected) if err else None,
            tested_at=datetime.now(UTC),
        )
