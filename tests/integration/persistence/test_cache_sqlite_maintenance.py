"""Real-SQLite integration tests for cache entry maintenance and tenant-scoped sweeping."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from polyweb.models import cache as cm
from polyweb.persistence import cache as pc

BASE_NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
IST_NOW = BASE_NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))
HT, VT = cm.CacheHitTier, cm.CacheVolatilityTier
_EX = {"operation": "search", "provider": "exa", "context_hash": "ctx-1", "cached_limit": 10}


class _Tenant:
    def __init__(self, *, acct: UUID | None = None, two_part: bool = False) -> None:
        self.acct, self.proj = acct or uuid4(), uuid4()
        self.scope = f"project:{self.proj}" if two_part else f"project:{self.acct}:{self.proj}"

    def entry(self, kind: str, key: str, label: str | None = None, **kw: Any) -> Any:
        ts, ttl = kw.pop("created", BASE_NOW - timedelta(seconds=60)), int(kw.pop("ttl", 600))
        body, acc = kw.pop("payload", '{"ok":true}'), kw.pop("accessed", ts)
        base: dict[str, Any] = {"cache_key": key, "project_id": self.proj, "account_id": self.acct}
        base |= {
            "scope": kw.pop("scope", self.scope),
            "payload_json": body,
            "payload_bytes": len(body),
        }
        base |= {
            "created_at": ts,
            "expires_at": ts + timedelta(seconds=ttl),
            "last_accessed_at": acc,
            **kw,
        }
        if kind == "doc":
            url = label or f"https://example.com/{key}"
            doc = {"provider": "firecrawl", "canonical_url": url, "extraction_profile_hash": "ep-1"}
            return cm.DocumentCacheEntry(**base, **doc)
        q = label or f"query {key}"
        return cm.ExactCacheEntry(**base, **_EX, normalized_query=q.lower(), raw_query=q)

    def ev(self, days_ago: int) -> cm.CacheEventRecord:
        at = BASE_NOW - timedelta(days=days_ago)
        kw = {"operation": "search", "provider": "exa", "tier": HT.EXACT, "hit": True}
        return cm.CacheEventRecord(project_id=self.proj, account_id=self.acct, observed_at=at, **kw)


@asynccontextmanager
async def _open_store(db_path: Path) -> AsyncIterator[pc.SQLiteCacheStore]:
    store = pc.SQLiteCacheStore(db_path)
    try:
        yield store
    finally:
        await store.aclose()


def _sql(db_path: Path, stmt: str, params: tuple[Any, ...] = ()) -> Any:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(stmt, params).fetchone()
        conn.commit()
        return row


def _cnt(db_path: Path, table: str, where: str = "") -> int:
    q = f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
    return int(_sql(db_path, q)[0])


def _vec(
    db_path: Path, key: str, scope: str, *, pinned: int = 0, entry_id: str | None = None
) -> None:
    ep = int(BASE_NOW.timestamp())
    mid = ("ctx-1", "fp-1", "q", "q", "semi_static", pinned, 1, ep - 60, ep + 600, 2, b"\x00" * 8)
    q = f"INSERT INTO semantic_vectors VALUES ({','.join('?' * 14)})"
    _sql(db_path, q, (entry_id or f"v-{key}", key, scope, *mid))


async def test_list_entries_filters_escaping_pagination_corrupt_and_lock_free(
    tmp_path: Path,
) -> None:
    db_path, t = tmp_path / "list.db", _Tenant()
    t1, t2 = BASE_NOW - timedelta(seconds=50), BASE_NOW - timedelta(seconds=20)
    async with _open_store(db_path) as store:
        assert isinstance(store, pc.CacheMaintenanceStore)
        assert isinstance(store.maintenance, pc.SQLiteCacheMaintenance)
        for e in (
            t.entry("exact", "k-pin", "100% legit_query\\path", pinned=True, accessed=t1),
            t.entry("exact", "k-b", "100abc Hello Café World", created=t1, accessed=t2),
            t.entry("exact", "k-a", "corrupt metrics", created=t1, accessed=t2),
            t.entry("exact", "k-exp", "expired row", ttl=10, accessed=t2),
        ):
            await store.put_exact(e)
        d1 = t.entry(
            "doc",
            "d-esc",
            "https://example.com/50%_off\\deal",
            created=t2,
            accessed=t2,
            max_chars=4000,
        )
        await store.put_document(d1)
        await store.put_document(t.entry("doc", "d-plain", "https://example.com/50abc/deal"))
        u1 = (
            "UPDATE exact_search_cache SET payload_bytes=-40, hit_count=-7, "
            "category='bogus', cached_limit=0"
        )
        u2 = "UPDATE document_fetch_cache SET payload_bytes='corrupt', hit_count='bad'"
        _sql(db_path, f"{u1} WHERE cache_key='k-a'")
        _sql(db_path, f"{u2} WHERE cache_key='d-plain'")
        ls = store.list_entries
        with closing(sqlite3.connect(db_path, isolation_level=None)) as ext:
            ext.execute("BEGIN IMMEDIATE")
            try:
                req = ls(scope=t.scope, query_filter="   ", now=IST_NOW)
                items, total = await asyncio.wait_for(req, 0.5)
                wall_items, wall_total = await asyncio.wait_for(ls(scope=t.scope), 0.5)
            finally:
                ext.execute("ROLLBACK")
        assert total == 5 and wall_total <= 5 and isinstance(wall_items, list)
        exp = [("k-pin", "search"), ("d-esc", "fetch"), ("k-a", "search"), ("k-b", "search")]
        assert [(i.entry_id, i.kind) for i in items] == [*exp, ("d-plain", "fetch")]
        by_id = {i.entry_id: i for i in items}
        assert (by_id["k-pin"].cached_limit, by_id["k-pin"].max_chars) == (10, None)
        assert (by_id["k-a"].payload_bytes, by_id["k-a"].hit_count, by_id["k-a"].cached_limit) == (
            0,
            0,
            None,
        )
        assert by_id["k-a"].category is VT.SEMI_STATIC
        assert (by_id["d-esc"].cached_limit, by_id["d-esc"].max_chars) == (None, 4000)
        assert (by_id["d-plain"].payload_bytes, by_id["d-plain"].hit_count) == (0, 0)
        assert (by_id["d-plain"].cached_limit, by_id["d-plain"].max_chars) == (None, None)
        cases: list[tuple[dict[str, Any], list[str], int]] = [
            ({"kind": "exact"}, ["k-pin", "k-a", "k-b"], 3),
            ({"kind": "search"}, ["k-pin", "k-a", "k-b"], 3),
            ({"kind": "document"}, ["d-esc", "d-plain"], 2),
            ({"kind": "fetch"}, ["d-esc", "d-plain"], 2),
            ({"pinned_only": True}, ["k-pin"], 1),
            *([({"query_filter": qf}, ["k-pin"], 1) for qf in ("100%", "legit_query", "\\path")]),
            ({"query_filter": "CAFÉ"}, ["k-b"], 1),
            ({"query_filter": "50%_off\\"}, ["d-esc"], 1),
            ({"limit": 2, "offset": 2}, ["k-a", "k-b"], 5),
            ({"limit": 2, "offset": 99}, [], 5),
        ]
        for kw, exp_ids, exp_tot in cases:
            got, cnt = await ls(now=BASE_NOW, **kw)
            assert cnt == exp_tot and [i.entry_id for i in got] == exp_ids
        assert (await ls(include_expired=True, now=BASE_NOW))[1] == 6
        _sql(db_path, "UPDATE exact_search_cache SET cached_limit='bad' WHERE cache_key='k-b'")
        _sql(db_path, "UPDATE document_fetch_cache SET max_chars=-5 WHERE cache_key='d-esc'")
        sanitized = {i.entry_id: i for i in (await ls(scope=t.scope, now=BASE_NOW))[0]}
        assert sanitized["k-b"].cached_limit is None and sanitized["d-esc"].max_chars is None


async def test_sec01_cross_scope_isolation_and_fail_closed_mutations(tmp_path: Path) -> None:
    db_path, t_a1, t_b = tmp_path / "sec01.db", _Tenant(), _Tenant()
    t_a2, acct_a = _Tenant(acct=t_a1.acct, two_part=True), f"account:{t_a1.acct}"
    async with _open_store(db_path) as store:
        ls, pin, rm = store.list_entries, store.set_entry_pinned, store.delete_entry
        sweep = store.cleanup_expired_and_enforce_limits
        for e in (
            t_a1.entry("exact", "k-a1"),
            t_a1.entry("exact", "k-a1-del"),
            t_a1.entry("exact", "k-a1-sh", scope=acct_a),
            t_a2.entry("exact", "k-a2"),
            t_a2.entry("exact", "k-a2-sh", scope=acct_a),
            t_b.entry("exact", "k-b", ttl=10),
            t_b.entry("exact", "k-bad", scope="custom:unknown"),
        ):
            await store.put_exact(e)
        await store.put_document(t_a1.entry("doc", "d-a1"))
        await store.put_document(t_a1.entry("doc", "d-a1-sh", scope=acct_a))
        for k, sc in (
            ("k-a1", t_a1.scope),
            ("k-a1-del", t_a1.scope),
            ("k-a1-sh", acct_a),
            ("k-a2", t_a2.scope),
        ):
            _vec(db_path, k, sc)
        _vec(db_path, "k-a1", t_b.scope, entry_id="v-k-a1-orphan")
        await store.record_events_batch([t_a1.ev(40), t_a2.ev(40), t_b.ev(40)])
        null_sc = (f"project:{t_a1.acct}:{t_a1.proj}\x00", f"account:{t_a1.acct}\x00")
        for bad in (f"project:{t_b.acct}:{t_a1.proj}", *null_sc, "custom:unknown", "project:a b:c"):
            assert pc.scope_predicate(bad) == ("1 = 0", ()) or bad.startswith(f"project:{t_b.acct}")
            assert await ls(scope=bad, now=BASE_NOW) == ([], 0)
            assert not await pin(scope=bad, kind="exact", cache_key="k-a1", pinned=True)
            assert not await rm(scope=bad, kind="exact", cache_key="k-a1")
            res = await sweep(scope=bad, max_entries=0, now=BASE_NOW)
            assert (res.expired_removed, res.evicted_removed, res.remaining_entries) == (0, 0, 0)
        counts = [(t_a1.scope, 3), (t_a2.scope, 1), (acct_a, 3), (f"  {t_b.scope}  ", 0)]
        for sc, exp_cnt in counts:
            assert (await ls(scope=sc, now=BASE_NOW))[1] == exp_cnt
        assert (await ls(scope=f"  {t_b.scope}  ", include_expired=True, now=BASE_NOW))[1] == 1
        denied = [
            (t_a1.scope, "exact", "k-a1-sh"),
            (t_a1.scope, "document", "d-a1-sh"),
            (t_a2.scope, "exact", "k-a2-sh"),
            (t_b.scope, "exact", "k-a1"),
            (t_b.scope, "document", "d-a1"),
        ]
        for sc, kd, ck in denied:
            assert not await pin(scope=sc, kind=kd, cache_key=ck, pinned=True)
            assert not await rm(scope=sc, kind=kd, cache_key=ck)
        assert await pin(scope=t_a1.scope, kind="search", cache_key="k-a1", pinned=True)
        vq = "SELECT pinned FROM semantic_vectors WHERE entry_id=?"
        assert (_sql(db_path, vq, ("v-k-a1",)), _sql(db_path, vq, ("v-k-a1-orphan",))) == (
            (1,),
            (0,),
        )
        assert await pin(scope=None, kind="fetch", cache_key="d-a1", pinned=True)
        assert await rm(scope=t_a1.scope, kind="fetch", cache_key="d-a1")
        assert not await rm(scope=t_a1.scope, kind="document", cache_key="d-a1")
        assert await rm(scope=t_a1.scope, kind="search", cache_key="k-a1-del")
        assert not await rm(scope=t_a1.scope, kind="exact", cache_key="k-a1-del")
        cols = [("exact_search_cache", "cache_key"), ("exact_search_fts", "cache_key")]
        for tbl, col in (*cols, ("semantic_vectors", "exact_key")):
            assert _cnt(db_path, tbl, f"{col}='k-a1-del'") == 0
            assert _cnt(db_path, tbl, f"{col}='k-a2'") == 1
        assert await pin(scope=t_a1.scope, kind="exact", cache_key="k-a1", pinned=False)
        sw = await sweep(scope=t_a1.scope, max_entries=0, event_retention_days=7, now=BASE_NOW)
        assert (sw.evicted_removed, sw.vector_removed, sw.remaining_entries) == (1, 2, 0)
        assert _cnt(db_path, "exact_search_cache", "cache_key='k-a1-sh'") == 1
        assert _cnt(db_path, "document_fetch_cache", "cache_key='d-a1-sh'") == 1
        assert await pin(scope=acct_a, kind="search", cache_key="k-a1-sh", pinned=True)
        assert _sql(db_path, vq, ("v-k-a1-sh",)) == (1,)
        assert await rm(scope=acct_a, kind="fetch", cache_key="d-a1-sh")
        sw_acct = await sweep(scope=acct_a, max_entries=0, event_retention_days=7, now=BASE_NOW)
        assert (sw_acct.evicted_removed, sw_acct.remaining_entries) == (1, 1)
        assert (_cnt(db_path, "exact_search_cache"), _cnt(db_path, "cache_events")) == (4, 1)


async def test_sweeper_expiry_pinned_survival_lru_byte_caps_and_events(tmp_path: Path) -> None:
    db_path, t = tmp_path / "sweep.db", _Tenant()
    t_old, t_mid, t_new = (BASE_NOW - timedelta(seconds=s) for s in (90, 40, 10))
    async with _open_store(db_path) as store:
        sweep = store.cleanup_expired_and_enforce_limits
        for e in (
            t.entry("exact", "k-exp", ttl=10),
            t.entry("exact", "k-exp-pin", ttl=10, pinned=True),
            t.entry("exact", "k-act-pin", pinned=True, payload="x" * 200),
            t.entry("exact", "k-lru-1", accessed=t_old, created=t_old, payload="a" * 80),
            t.entry("exact", "k-lru-3", accessed=t_new, created=t_new, payload="c" * 80),
        ):
            await store.put_exact(e)
        d_lru = t.entry("doc", "d-lru-2", accessed=t_mid, created=t_mid, payload="b" * 100)
        await store.put_document(t.entry("doc", "d-exp", ttl=10))
        await store.put_document(t.entry("doc", "d-exp-pin", ttl=10, pinned=True))
        await store.put_document(d_lru)
        for tbl, ck in (("document_fetch_cache", "d-exp"), ("exact_search_cache", "k-lru-3")):
            _sql(db_path, f"UPDATE {tbl} SET payload_bytes='corrupt' WHERE cache_key=?", (ck,))
        _vec(db_path, "k-exp", t.scope)
        _vec(db_path, "k-lru-1", t.scope)
        await store.record_events_batch([t.ev(31), t.ev(30), t.ev(1)])
        r1 = await sweep(scope=t.scope, event_retention_days=None, now=IST_NOW)
        assert (r1.expired_removed, r1.evicted_removed, r1.vector_removed) == (2, 0, 1)
        assert r1.remaining_entries == 6 and r1.freed_bytes > 0 and r1.ran_at == BASE_NOW
        assert r1.ran_at.tzinfo is UTC and _cnt(db_path, "cache_events") == 3
        r2 = await sweep(scope=t.scope, max_entries=5, event_retention_days=30, now=BASE_NOW)
        assert (r2.evicted_removed, r2.vector_removed, r2.remaining_entries) == (1, 1, 5)
        assert _cnt(db_path, "exact_search_cache", "cache_key='k-lru-1'") == 0
        assert _cnt(db_path, "cache_events") == 2
        r3 = await sweep(scope=t.scope, max_bytes=1, event_retention_days=None, now=BASE_NOW)
        assert r3.evicted_removed == 2 and r3.remaining_entries == 3 and r3.remaining_bytes > 1
        r4 = await sweep(event_retention_days=None)
        assert (r4.expired_removed, r4.evicted_removed, r4.remaining_entries) == (0, 0, 3)
        assert r4.ran_at.tzinfo is UTC


async def test_sweeper_chunks_over_500_exact_rows_and_sidecars(tmp_path: Path) -> None:
    db_path, t = tmp_path / "chunk.db", _Tenant()
    ep, p, a = int(BASE_NOW.timestamp()), str(t.proj), str(t.acct)
    async with _open_store(db_path) as store:
        await store.put_exact(t.entry("exact", "k-pinned", pinned=True))
        _vec(db_path, "k-pinned", t.scope, pinned=1)
        ex_pre, ex_mid = (t.scope, p, a, "search", "exa"), ("ctx", 5, b"{}", 12, "semi_static")
        ex_tail, v_mid = (
            (None, "local", 0, 1),
            (t.scope, "ctx", "fp", "q", "q", "semi_static", 0, 1),
        )
        ex_rows, fts_rows, vec_rows = [], [], []
        for i in range(1600):
            k, ts, exp = f"k-{i:04d}", ep - 2000 + i, ep - 10 if i < 1050 else ep + 600
            ex_rows.append((k, *ex_pre, k, k, *ex_mid, *ex_tail, ts, exp, ts, 0, "0"))
            fts_rows.append((k, t.scope, "ctx", k))
            vec_rows.append((f"v-{i:04d}", k, *v_mid, ts, exp, 2, b"\x00" * 8))
        with closing(sqlite3.connect(db_path)) as conn:
            ex_q = f"INSERT INTO exact_search_cache VALUES ({','.join('?' * 22)})"
            vec_q = f"INSERT INTO semantic_vectors VALUES ({','.join('?' * 14)})"
            conn.executemany(ex_q, ex_rows)
            conn.executemany("INSERT INTO exact_search_fts VALUES (?, ?, ?, ?)", fts_rows)
            conn.executemany(vec_q, vec_rows)
            conn.commit()
        sweep = store.cleanup_expired_and_enforce_limits
        res = await sweep(scope=t.scope, max_entries=10, event_retention_days=None, now=BASE_NOW)
        assert (res.expired_removed, res.evicted_removed, res.vector_removed) == (1050, 541, 1591)
        assert res.remaining_entries == 10
        assert (_cnt(db_path, "exact_search_fts"), _cnt(db_path, "semantic_vectors")) == (10, 10)
        assert _cnt(db_path, "exact_search_cache", "cache_key='k-pinned'") == 1


_NAIVE, _OVER = datetime(2026, 12, 10, 12, 0), 1 << 63
_PIN: dict[str, Any] = {"scope": None, "kind": "exact", "cache_key": "k", "pinned": True}
_DEL: dict[str, Any] = {"scope": None, "kind": "exact", "cache_key": "k"}
_LT1: dict[str, Any] = {"limit": True, "offset": False, "pinned_only": 1, "include_expired": "no"}
_LT2: dict[str, Any] = {"kind": 123, "query_filter": 99, "scope": 1, "now": "x"}
_LS_T = [{"limit": "5"}, *({k: v} for k, v in (*_LT1.items(), *_LT2.items()))]
_BAD_QF = ("\x00NEVER", "hi\x00x", "%" * 2_048, "a" * 4_095, "日" * 1_366, "🚀" * 1_024)
_LS_V = [
    *({"limit": v} for v in (0, -1, _OVER)),
    *({"offset": v} for v in (-1, _OVER)),
    *({"query_filter": qf} for qf in _BAD_QF),
    *({k: v} for k, v in (("kind", "bogus"), ("scope", ""), ("scope", " "), ("now", _NAIVE))),
]
_SWP_T = [{"max_entries": True}, {"max_bytes": False}, {"event_retention_days": True}, {"now": 123}]
_SWP_V = [
    *({k: v} for k in ("max_entries", "max_bytes") for v in (-1, _OVER)),
    *({"event_retention_days": v} for v in (0, -5, _OVER, 1 << 60)),
    {"now": _NAIVE},
]
_PIN_T = [{**_PIN, k: 1} for k in ("pinned", "kind", "cache_key")]
_PIN_V = [{**_PIN, "kind": "all"}, {**_PIN, "cache_key": "  "}, {**_PIN, "scope": " "}]
_DEL_V = [{**_DEL, "kind": "all"}, {**_DEL, "cache_key": ""}]


@pytest.mark.parametrize(
    ("method", "calls", "exc", "pat"),
    [
        ("list_entries", _LS_T, TypeError, "integer|bool|string|datetime"),
        ("list_entries", _LS_V, ValueError, "between|kind|non-empty|aware|NUL|limit"),
        ("set_entry_pinned", _PIN_T, TypeError, "bool|string"),
        ("set_entry_pinned", _PIN_V, ValueError, "kind|non-empty"),
        ("delete_entry", _DEL_V, ValueError, "kind|non-empty"),
        ("cleanup_expired_and_enforce_limits", _SWP_T, TypeError, "integer|datetime"),
        ("cleanup_expired_and_enforce_limits", _SWP_V, ValueError, "between|64-bit|aware"),
    ],
)
async def test_boundary_validation_rejects_invalid_inputs(
    tmp_path: Path, method: str, calls: list[dict[str, Any]], exc: type[Exception], pat: str
) -> None:
    async with _open_store(tmp_path / "bounds.db") as store:
        fn = getattr(store, method)
        for kwargs in calls:
            with pytest.raises(exc, match=pat):
                await fn(**kwargs)
