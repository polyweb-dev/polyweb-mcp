"""Unit tests for cache_admin atomic vault+settings CAS and same-origin secret resolution."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import cast
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters.cache_classifier import DEFAULT_OPENROUTER_BASE_URL
from polyweb.infrastructure.encrypted_store import (
    ENCRYPTED_SECRET_PREFIX,
    TOMBSTONE_PREFIX,
    SecretSlotConflict,
)
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import RuntimeSettingRow, SQLiteRepository
from polyweb.services import cache_admin as svc
from polyweb.services import settings as ss
from polyweb.services.authorization import AuthorizationDenied

type _Doc = sm.SystemSettingsDocument
type _Hook = Callable[[AsyncSession, _Doc, _Doc | None], Awaitable[None]]
type _Tx = tuple[dict[str, str], set[str]]
type _ProbeCase = tuple[str, SecretStr | None, bool, str | None, str | None, str | None]
_CFG, _DOC, _UPD = sm.SystemCacheDefaults, sm.SystemSettingsDocument, ca.CacheSystemConfigUpdate
_EB, _SLOTS, _S = cm.EmbeddingBackendKind, ca.CacheSecretSlotsStatus, SecretStr
_PW, _Q, _V6 = pm.PermissionAction.SYSTEM_SETTINGS_WRITE, "https://q.io", "http://[::1]:6333"
_E1, _UID = "https://e1.io", uuid4()
_ADMIN = UserPrincipal(id=_UID, email="a@x.io", session_id=_UID, is_active=True, is_verified=True)
_RO = _ADMIN.model_copy(update={"id": uuid4(), "email": "r@x.io"})
_DENIED = AuthorizationDenied(
    pm.AuthorizationDecision(allowed=False, required_permission=_PW, scope_type=pm.ScopeType.SYSTEM)
)


class _PlainVault:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.slots, self.tombstones, self.writes = dict(initial or {}), set[str](), 0
        self.fail_exc: tuple[str, Exception] | None = None

    async def get(self, name: str) -> str | None:
        return None if name in self.tombstones else self.slots.get(name)

    async def set(self, name: str, value: str) -> None:
        self.writes, self.slots[name] = self.writes + 1, value

    async def delete(self, name: str) -> None:
        self.writes += 1


class _SessionVault(_PlainVault):
    @staticmethod
    def _tx(s: AsyncSession) -> _Tx:
        return cast(_Tx, getattr(s, "tx", s))

    async def get_in_session(self, s: AsyncSession, name: str) -> str | None:
        w, t = self._tx(s)
        return None if name in t or name in self.tombstones else w.get(name, self.slots.get(name))

    async def create_slot_in_session(self, s: AsyncSession, name: str, val: str) -> None:
        if self.fail_exc is not None and name == self.fail_exc[0]:
            raise self.fail_exc[1]
        self._tx(s)[0][name] = val

    async def tombstone_in_session(self, s: AsyncSession, name: str) -> None:
        w, t = self._tx(s)
        w.pop(name, None)
        t.add(name)

    def commit(self, tx: _Tx) -> None:
        w, t = tx
        self.writes += len(w) + len(t)
        self.tombstones.update(t)
        self.slots = {k: v for k, v in self.slots.items() if k not in t} | w


class _Harness:
    def __init__(self, doc: _Doc, vault: _PlainVault | None = None) -> None:
        self.doc, self.vault, self.prev_none, self.race = doc, vault, False, False
        self.repo, self.seen, self.perms = cast(SQLiteRepository, self), list[int](), list[object]()
        self.actor, self.priv, self.cb = _ADMIN, True, cast(svc.ConfigUpdatedCallback | None, None)
        self.wcalls = 0

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, ({}, set()))

    async def get_system_settings(self, _a: UserPrincipal) -> _Doc:
        return self.doc

    async def read_system_settings_in_session(self, _s: AsyncSession) -> _Doc:
        return self.doc

    async def apply_system_settings_in_session(
        self,
        session: AsyncSession,
        actor: UserPrincipal,
        upd: sm.SystemSettingsUpdate,
        **kw: object,
    ) -> _Doc:
        _ = session
        return await self.update_system_settings(actor, upd, **kw)

    async def _perm(self, *args: object, account_id: object) -> None:
        self.perms.append((args[3], account_id))
        if cast(UserPrincipal, args[2]).id != _ADMIN.id:
            raise _DENIED

    async def update_system_settings(
        self, _a: UserPrincipal, upd: sm.SystemSettingsUpdate, **kw: object
    ) -> _Doc:
        self.wcalls += 1
        if self.race:
            self.doc = self.doc.model_copy(update={"revision": self.doc.revision + 1})
        if upd.expected_revision != self.doc.revision:
            raise ss.SettingsRevisionConflict()
        bump = bool(kw.get("bump_cache_vault_revision"))
        before_commit = cast(_Hook | None, kw.get("before_commit"))
        prev, nv = self.doc, self.doc.cache.vault_revision + int(bump)
        c = upd.cache.model_copy(update={"vault_revision": nv})
        nxt, tx = prev.model_copy(update={"revision": prev.revision + 1, "cache": c}), ({}, set())
        if before_commit is not None:
            await before_commit(cast(AsyncSession, tx), nxt, None if self.prev_none else prev)
        if isinstance(self.vault, _SessionVault):
            self.vault.commit(tx)
        self.doc = nxt
        return nxt

    def install(self, mp: pytest.MonkeyPatch) -> _Harness:
        mp.setattr("polyweb.services.cache_admin.SettingsService", lambda _r: self)
        mp.setattr("polyweb.services.cache_admin.require_system_permission", self._perm)
        return self

    def rec(self, saved: _Doc) -> None:
        self.seen.append(saved.revision)

    async def arec(self, saved: _Doc) -> None:
        self.seen.append(saved.revision)

    def boom(self, _s: _Doc) -> None:
        raise RuntimeError("boom")

    async def put(
        self, rev: int, cfg: sm.SystemCacheDefaults, key: str | None = None, clear: bool = False
    ) -> ca.CacheSystemConfigResponse:
        r, v, a = self.repo, self.vault, self.actor
        k, p, c = _S(key) if key else None, self.priv, self.cb
        u = _UPD(expected_revision=rev, config=cfg, qdrant_api_key=k, clear_qdrant_api_key=clear)
        return await svc.update_system_cache_config(
            r, v, a, u, allow_private_endpoints=p, on_config_updated=c
        )


def test_helpers_slot_url_fingerprint_and_sanitize() -> None:
    assert all(svc.vault_slot_name(s, 2) == f"cache.{s}.r2" for s in svc.VAULT_SLOTS)
    assert svc.vault_slot_name("qdrant") == "cache.qdrant.r0"
    for s, r, e in ((1, 0, TypeError), ("x", 0, ValueError)):
        with pytest.raises(e):
            svc.vault_slot_name(cast(str, s), r)
    for r, e in ((True, TypeError), (-1, ValueError)):
        with pytest.raises(e):
            svc.vault_slot_name("qdrant", r)
    assert svc.require_bool(True, "f") and not svc.require_bool(False, "f")
    with pytest.raises(TypeError):
        svc.require_bool(1, "f")
    cfg = _CFG(qdrant_url=_Q, classifier_base_url="https://p.io")
    assert svc.slot_url(cfg, "qdrant") == _Q and svc.slot_url(cfg, "classifier") == "https://p.io"
    assert svc.slot_url(_CFG(), "classifier") == DEFAULT_OPENROUTER_BASE_URL
    with pytest.raises(ValueError, match="unknown"):
        svc.slot_url(cfg, "bad")
    fp = svc._config_fingerprint
    specs = ((_EB.FASTEMBED, None), (_EB.TEI, None), (_EB.OPENAI_COMPAT, "m"))
    fps = {fp(_CFG(embedding_backend=b, embedding_model=m)) for b, m in specs}
    assert fp(_CFG()) is None and fp(_CFG(embedding_backend=_EB.OPENAI_COMPAT)) is None
    assert None not in fps and len(fps) == 3
    cs = svc.clean_secret
    assert (cs(None), cs(_S(" ")), cs(_S(" k "))) == (None, None, "k")
    raw = (
        "X\x00 https://h.io/p wss://u:p@h/w redis://:p@10.0.0.1:6379 rediss://u:p@r:6380 "
        "Authorization: Basic dTp4 Authorization: Token tok-9 Bearer t1 api_key=x "
        "{\"api_key\": \"sk-j\"} {'api_key': 'sk-s'} sk%2Ba%2Fb%3D1 sk%2ba%2fb%3d1 "
        "sk%2Ba%2fb%3D1 sk+a/b=1 sk-1234 sk-1 RED E red echo\n"
    )
    tb = "Traceback (most recent call last):\n x"
    sec = (None, " ", "sk-1", "sk-1234", "sk+a/b=1", "RED", "E")
    got = svc.sanitize_detail(f"{raw}{tb}", secrets=sec)
    exp = "X" + " [URL]" * 4 + " [REDACTED]" * 4 + " {[REDACTED]}" * 2 + " [REDACTED]" * 8
    assert got == f"{exp} red echo"
    assert svc.sanitize_detail("err sk%2bsecret sk%2Bsecret", secrets=("sk+", "sk+secret")) == (
        "err [REDACTED] [REDACTED]"
    )
    assert svc.sanitize_detail(f" \n{tb}", secrets=(None, " "), fallback="FB") == "FB"
    assert len(svc.sanitize_detail("a" * (ca.MAX_DETAIL_CHARS + 50))) == ca.MAX_DETAIL_CHARS


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("HTTPS://API.Example.COM/v1", ("https", "api.example.com", 443)),
        ("http://example.com./path", ("http", "example.com", 80)),
        ("https://example.com:8443/x", ("https", "example.com", 8443)),
        ("http://[0:0:0:0:0:0:0:1]:6333/a", ("http", "::1", 6333)),
        ("https://bücher.example/p", ("https", "xn--bcher-kva.example", 443)),
    ],
)
def test_normalized_origin_cases(raw_url: str, expected: tuple[str, str, int]) -> None:
    assert svc._normalized_origin(raw_url) == expected
    b1 = "https://a b.io|http://[bad|ftp://a.io|https://u:p@a.io|https://a.io%20/|https://g.io?a=1"
    b2 = "https://a.io:|https://a.io:99999|https://a.io:0|https://|https://...|https://g.io#f"
    bad = (None, "", " ", *f"{b1}|{b2}|https://g.io\\e".split("|"), f"https://{'é' * 70}.io")
    assert all(svc._normalized_origin(u) is None for u in bad)


@pytest.mark.asyncio
async def test_get_and_update_atomic_cas_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _CFG(qdrant_url=f"{_Q}/v1", embedding_backend=_EB.FASTEMBED, embedding_base_url=_E1)
    v = _SessionVault({"cache.qdrant.r0": "q0", "cache.embedding.r0": "e0", "cache.rerank.r0": " "})
    h = _Harness(_DOC(revision=0, cache=base), v).install(monkeypatch)
    g0 = await svc.get_system_cache_config(h.repo, v, _ADMIN)
    assert g0.secrets == _SLOTS(qdrant_configured=True, embedding_configured=True)
    assert "q0" not in g0.model_dump_json() and "q0" not in repr(g0)
    assert (await svc.get_system_cache_config(h.repo, None, _ADMIN)).secrets == _SLOTS()
    await svc.require_system_write(h.repo, _ADMIN)
    assert h.perms == [(_PW, pm.DEFAULT_INSTALLATION_ACCOUNT_ID)]
    with pytest.raises(AuthorizationDenied):
        await svc.require_system_write(h.repo, _RO)
    h.cb = h.rec
    c1 = base.model_copy(update={"qdrant_url": "HTTPS://Q.IO:443/v2", "vault_revision": 99})
    r1 = await h.put(0, c1)
    assert (r1.revision, r1.config.vault_revision, v.writes, h.seen) == (1, 0, 0, [1])
    h.cb = h.arec
    r2 = await h.put(1, r1.config.model_copy(update={"embedding_dimensions": 1536}), "q1")
    assert (r2.revision, r2.config.vault_revision, r2.namespace_reset_notice) == (2, 1, True)
    assert h.seen == [1, 2] and v.slots["cache.qdrant.r0"] == "q0"
    assert v.slots["cache.qdrant.r1"] == "q1" and v.slots["cache.embedding.r1"] == "e0"
    assert "cache.rerank.r1" not in v.slots
    h.cb = h.boom
    r3 = await h.put(2, r2.config, clear=True)
    assert (r3.revision, r3.config.vault_revision, r3.secrets.qdrant_configured) == (3, 2, False)
    assert {"cache.qdrant.r1", "cache.qdrant.r2"} <= v.tombstones
    g2 = await svc.get_system_cache_config(h.repo, v, _ADMIN)
    assert g2.config.vault_revision == 2 and g2.secrets == _SLOTS(embedding_configured=True)
    h.cb, h.prev_none = None, True
    e2 = base.model_copy(update={"embedding_base_url": "https://e2.io"})
    r4 = await h.put(3, r3.config.model_copy(update={"embedding_base_url": "https://e2.io"}))
    assert (r4.revision, r4.config.vault_revision, r4.secrets.embedding_configured) == (4, 3, False)
    assert {"cache.embedding.r2", "cache.embedding.r3"} <= v.tombstones
    muts = ((base, "k1", False), (base, None, True), (e2, None, False))
    stores = ((None, "encrypted secret store"), (_PlainVault(), "transactional secret store"))
    for store, msg in stores:
        h.vault, h.doc, h.prev_none = store, _DOC(revision=0, cache=base), False
        rn = await h.put(0, base)
        assert rn.revision == 1 and rn.config.vault_revision == 0
        for cm_i, km_i, cl_i in muts:
            with pytest.raises(ss.SettingsStorageUnavailable, match=msg):
                await h.put(1, cm_i, km_i, cl_i)
        assert h.doc.revision == 1 and (store is None or store.writes == 0)


@pytest.mark.asyncio
async def test_update_rejects_authz_conflict_ssrf_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, v = _CFG(qdrant_url=_Q), _SessionVault({"cache.qdrant.r0": "sk-q0"})
    h = _Harness(_DOC(revision=1, cache=cfg), v).install(monkeypatch)
    h.cb, h.actor, h.priv = h.rec, _RO, False
    for rev, target in ((1, _CFG(qdrant_url="http://127.0.0.1:6333")), (1, cfg), (0, cfg)):
        with pytest.raises(AuthorizationDenied):
            await h.put(rev, target, "sk-q1")
    assert h.wcalls == 0
    h.actor, h.priv = _ADMIN, True
    for rev, race in ((0, False), (2, False), (1, True)):
        h.race = race
        with pytest.raises(ss.SettingsRevisionConflict):
            await h.put(rev, cfg, "sk-q1")
    h.race, h.doc, h.priv = False, _DOC(revision=1, cache=_CFG()), False
    for attr in ("qdrant_url", "embedding_base_url", "rerank_base_url", "classifier_base_url"):
        with pytest.raises(ValueError, match="private"):
            await h.put(1, _CFG().model_copy(update={attr: "http://127.0.0.1:6333"}), "sk-s")
    assert (await h.put(1, _CFG())).revision == 2
    h.doc, h.priv = _DOC(revision=1, cache=cfg), cast(bool, 1)
    with pytest.raises(TypeError, match="allow_private_endpoints"):
        await h.put(1, cfg, "sk-q1")
    h.priv, h.seen, v.fail_exc = True, [], ("cache.qdrant.r1", RuntimeError("injected failure"))
    with pytest.raises(RuntimeError, match="injected failure"):
        await h.put(1, cfg, "sk-q1")
    v.fail_exc = ("cache.qdrant.r1", SecretSlotConflict("cache.qdrant.r1"))
    with pytest.raises(ss.SettingsConflict) as exc_info:
        await h.put(1, cfg, "sk-q1")
    assert exc_info.value.code == "SETTINGS_CONFLICT" and v.writes == 0
    assert "cache.qdrant.r1" not in v.slots and h.doc.revision == 1
    assert h.doc.cache.vault_revision == 0 and h.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        ("qdrant", _S(" sk-in "), True, "https://evil.io", _Q, "sk-in"),
        ("qdrant", _S("sk-in"), False, None, None, "sk-in"),
        ("qdrant", None, True, "HTTPS://Q.IO:443/v2", f"{_Q}/v1", "sk-stored"),
        ("qdrant", _S("  "), True, "http://[0:0:0:0:0:0:0:1]:6333/a", _V6, "sk-stored"),
        ("qdrant", None, False, _Q, _Q, None),
        ("rerank", None, True, "https://r.io", "https://r.io", None),
    ],
)
async def test_resolve_probe_secret_same_origin_guard(case: _ProbeCase) -> None:
    slot, inline, has_store, t_url, s_url, expected = case
    v = _SessionVault({"cache.qdrant.r2": " sk-stored ", "cache.rerank.r2": "  "})
    fn, st = svc._resolve_probe_secret, v if has_store else None
    assert fn is svc.resolve_probe_secret
    got = await fn(inline, st, slot=slot, vault_revision=2, target_url=t_url, saved_url=s_url)
    assert got == expected and v.writes == 0
    for u in ("https://evil.io", "http://q.io", f"{_Q}:8443", "http://[invalid", None):
        assert not await fn(None, v, slot="qdrant", vault_revision=2, target_url=u, saved_url=_Q)


class _RowSession:
    def __init__(self, rows: dict[str, RuntimeSettingRow] | None = None) -> None:
        self.rows = dict(rows or {})
        self.tx: _Tx = ({}, set())

    async def get(self, model: type[RuntimeSettingRow], key: str) -> RuntimeSettingRow | None:
        _ = model
        return self.rows.get(key)


@pytest.mark.asyncio
async def test_resolve_vault_plan_fail_closed_and_in_session_vector_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enc_key = f"{ENCRYPTED_SECRET_PREFIX}cache.qdrant.r0"
    tomb_key = f"{TOMBSTONE_PREFIX}cache.qdrant.r0"

    empty_ses = cast(AsyncSession, _RowSession())
    plan_empty, bump_empty = await svc.resolve_vault_plan_in_session(
        empty_ses, None, (("qdrant", None, True), ("rerank", "   ", False)), prev_rev=0
    )
    assert plan_empty == {"qdrant": (None, False), "rerank": (None, False)} and not bump_empty

    tomb_ses = cast(
        AsyncSession,
        _RowSession(
            {
                enc_key: RuntimeSettingRow(key=enc_key, value_json='"enc"'),
                tomb_key: RuntimeSettingRow(key=tomb_key, value_json='"1"'),
            }
        ),
    )
    plan_tomb, bump_tomb = await svc.resolve_vault_plan_in_session(
        tomb_ses, None, (("qdrant", None, True),), prev_rev=0
    )
    assert plan_tomb == {"qdrant": (None, False)} and bump_tomb is False

    # Active ciphertext, whitespace-padded " null " tombstone, and corrupt JSON all fail closed.
    for rows in (
        {enc_key: RuntimeSettingRow(key=enc_key, value_json='"enc"')},
        {
            enc_key: RuntimeSettingRow(key=enc_key, value_json='"enc"'),
            tomb_key: RuntimeSettingRow(key=tomb_key, value_json=" null "),
        },
        {
            enc_key: RuntimeSettingRow(key=enc_key, value_json="{corrupt"),
            tomb_key: RuntimeSettingRow(key=tomb_key, value_json="{corrupt"),
        },
    ):
        with pytest.raises(ss.SettingsStorageUnavailable):
            await svc.resolve_vault_plan_in_session(
                cast(AsyncSession, _RowSession(rows)),
                None,
                (("qdrant", None, True),),
                prev_rev=0,
            )

    # Missing session.get fails closed instead of silently skipping the check.
    with pytest.raises(AttributeError):
        await svc.resolve_vault_plan_in_session(
            cast(AsyncSession, ({}, set())), None, (("qdrant", None, True),), prev_rev=0
        )

    # Undecryptable ciphertext row still bumps & tombstones when secret_store is configured.
    undecryptable_ses = cast(
        AsyncSession,
        _RowSession({enc_key: RuntimeSettingRow(key=enc_key, value_json='"enc"')}),
    )
    plan_undec, bump_undec = await svc.resolve_vault_plan_in_session(
        undecryptable_ses, _SessionVault(), (("qdrant", None, True),), prev_rev=0
    )
    assert plan_undec == {"qdrant": (None, True)} and bump_undec is True

    v = _SessionVault()
    h = _Harness(_DOC(revision=0, cache=_CFG()), v).install(monkeypatch)
    tx_ses = cast(AsyncSession, _RowSession())
    assert (await svc.read_system_cache_in_session(h.repo, tx_ses)) == _CFG()

    # Unauthorized principal fails before any settings read or vault lookup.
    read_called = False
    orig_read = h.read_system_settings_in_session

    async def _spy_read(s: AsyncSession) -> _Doc:
        nonlocal read_called
        read_called = True
        return await orig_read(s)

    monkeypatch.setattr(h, "read_system_settings_in_session", _spy_read)
    with pytest.raises(AuthorizationDenied):
        await svc.sync_system_cache_vector_in_session(
            h.repo,
            tx_ses,
            None,
            _RO,
            backend=cm.CacheBackendKind.QDRANT,
            qdrant_url=_Q,
            qdrant_collection="col_a",
        )
    assert read_called is False
    monkeypatch.setattr(h, "read_system_settings_in_session", orig_read)

    # Trailing slash in qdrant_url is normalized via SystemCacheDefaults.model_validate.
    saved = await svc.sync_system_cache_vector_in_session(
        h.repo,
        tx_ses,
        v,
        _ADMIN,
        backend=cm.CacheBackendKind.QDRANT,
        qdrant_url=f"{_Q}/",
        qdrant_collection="col_a",
        qdrant_api_key=_S("sk-vec-1"),
    )
    assert saved.cache.backend is cm.CacheBackendKind.QDRANT and saved.cache.vault_revision == 1
    assert saved.cache.qdrant_url == _Q
    assert await v.get("cache.qdrant.r1") == "sk-vec-1"

    saved2 = await svc.sync_system_cache_vector_in_session(
        h.repo,
        tx_ses,
        v,
        _ADMIN,
        backend=cm.CacheBackendKind.QDRANT,
        qdrant_url=_Q,
        qdrant_collection="col_b",
    )
    assert saved2.cache.qdrant_collection == "col_b" and saved2.cache.vault_revision == 1

    h.prev_none = True
    saved3 = await svc.sync_system_cache_vector_in_session(
        h.repo,
        tx_ses,
        v,
        _ADMIN,
        backend=cm.CacheBackendKind.QDRANT,
        qdrant_url="https://q2.io",
        qdrant_collection="col_b",
    )
    assert saved3.cache.vault_revision == 2 and await v.get("cache.qdrant.r2") is None

    # Private endpoint error translates raw ValueError -> SettingsValidationError.
    with pytest.raises(ss.SettingsValidationError):
        await svc.sync_system_cache_vector_in_session(
            h.repo,
            tx_ses,
            v,
            _ADMIN,
            backend=cm.CacheBackendKind.QDRANT,
            qdrant_url="http://127.0.0.1:6333",
            qdrant_collection="col_b",
            allow_private_endpoints=False,
        )

    with pytest.raises(ss.SettingsValidationError):
        await svc.sync_system_cache_vector_in_session(
            h.repo,
            tx_ses,
            v,
            _ADMIN,
            backend=cm.CacheBackendKind.QDRANT,
            qdrant_url="https://q2.io",
            qdrant_collection="col_b",
            qdrant_api_key=_S("sk-conflict"),
            clear_qdrant_api_key=True,
        )

    # SecretSlotConflict translates to SettingsConflict.
    v.fail_exc = ("cache.qdrant.r3", SecretSlotConflict("exists"))
    with pytest.raises(ss.SettingsConflict):
        await svc.sync_system_cache_vector_in_session(
            h.repo,
            tx_ses,
            v,
            _ADMIN,
            backend=cm.CacheBackendKind.QDRANT,
            qdrant_url="https://q2.io",
            qdrant_collection="col_b",
            qdrant_api_key=_S("sk-race"),
        )
