"""Active-window retention and indexed purge for ``provider_rate_attempts``."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models.provider_limits import RateBlock
from polyweb.persistence.limit_ledger import _WINDOW_SECONDS, _load, safe_window_cutoff
from polyweb.persistence.storage import _timestamp

_WINDOW_NAMES = {w.value: s for w, s in _WINDOW_SECONDS.items()}
_TBL = "temp._polyweb_purge_cutoffs"
_DDL = text(
    "CREATE TEMP TABLE IF NOT EXISTS _polyweb_purge_cutoffs "
    "(kind TEXT NOT NULL, bucket_key TEXT NOT NULL, cutoff_at TEXT, "
    "PRIMARY KEY (kind, bucket_key)) WITHOUT ROWID"
)
_CLEAR = text(f"DELETE FROM {_TBL}")
_INS = text(f"INSERT INTO {_TBL} (kind, bucket_key, cutoff_at) VALUES (:t, :k, :c)")
type _Cutoffs = Mapping[str, str | None]

#: Indexed purge statement; exposed so integration tests verify ``EXPLAIN QUERY PLAN``.
PURGE_EXPIRED_ATTEMPTS_SQL = f"""DELETE FROM provider_rate_attempts WHERE expires_at < :now_ts
AND NOT EXISTS (SELECT 1 FROM {_TBL} c WHERE c.kind = 'exact'
  AND c.bucket_key = provider_rate_attempts.bucket_id
  AND (c.cutoff_at IS NULL OR provider_rate_attempts.attempted_at >= c.cutoff_at))
AND NOT EXISTS (SELECT 1 FROM {_TBL} k WHERE k.kind = 'catalog'
  AND k.bucket_key = CASE WHEN instr(bucket_id, '#') > 0
    THEN substr(bucket_id, 1, instr(bucket_id, '#') - 1) ELSE bucket_id END
  AND (k.cutoff_at IS NULL OR provider_rate_attempts.attempted_at >= k.cutoff_at))
AND NOT EXISTS (SELECT 1 FROM provider_limit_admissions a
  WHERE a.state = 'reserved' AND a.attempt_id = provider_rate_attempts.attempt_id)
AND NOT EXISTS (SELECT 1 FROM provider_limit_admissions a
  WHERE instr(provider_rate_attempts.attempt_id, '#d') > 0 AND a.state = 'reserved'
    AND a.attempt_id = substr(provider_rate_attempts.attempt_id, 1,
                              instr(provider_rate_attempts.attempt_id, '#d') - 1))"""


def _pos_int(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _keep_max(dst: dict[str, int], key: str, secs: int | None) -> None:
    if secs is not None and secs > dst.get(key, 0):
        dst[key] = secs


def _parse_json(raw: str | None) -> object:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def extract_allocation_windows(rows: Iterable[tuple[Any, ...]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for pid, upid, op, win, kpid, scope in rows:
        sfx = f":{op}:ceiling" if scope == "operation" else ":ceiling"
        b = f"key-pool:{kpid}{sfx}" if kpid is not None else f"project:{pid}:{upid}:{op}:ceiling"
        _keep_max(out, b, _pos_int(win))
    return out


def extract_key_pool_windows(rows: Iterable[tuple[Any, ...]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for pid, win, ops_json, limits_json in rows:
        base = _pos_int(win)
        _keep_max(out, f"key-pool:{pid}:ceiling", base)
        raw_ops, raw_lim = _parse_json(ops_json), _parse_json(limits_json)
        ops = [x for x in raw_ops if isinstance(x, str) and x] if isinstance(raw_ops, list) else []
        lims = raw_lim if isinstance(raw_lim, dict) else {}
        for op in dict.fromkeys((*ops, *(k for k in lims if isinstance(k, str) and k))):
            ov = lims.get(op)
            ov_win = _pos_int(ov.get("rate_window_seconds")) if isinstance(ov, dict) else None
            _keep_max(out, f"key-pool:{pid}:{op}:ceiling", ov_win or base)
    return out


def extract_upstream_pool_windows(rows: Iterable[tuple[Any, ...]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for pid, raw_json in rows:
        parsed = _parse_json(raw_json)
        for e in (x for x in parsed if isinstance(x, dict)) if isinstance(parsed, list) else ():
            raw = e.get("window_seconds", e.get("window"))
            secs = _WINDOW_NAMES.get(raw) if isinstance(raw, str) else _pos_int(raw)
            if secs is None:
                continue
            r = e.get("operations")
            ops = [o for o in r if isinstance(o, str) and o] if isinstance(r, list) else []
            for b in [f"pool:{pid}:{o}:{secs}" for o in ops] or [f"pool:{pid}:{secs}"]:
                _keep_max(out, b, secs)
    return out


def extract_catalog_windows(rate_jsons: Iterable[str | None]) -> dict[str, int]:
    out: dict[str, int] = {}
    for raw in rate_jsons:
        if (block := _load(RateBlock, raw)) is not None:
            for w in block.windows:
                _keep_max(out, w.bucket_id, _WINDOW_SECONDS.get(w.window))
    return out


def build_cutoff_map(windows: Mapping[str, int], now: datetime) -> dict[str, str | None]:
    return {
        b: _timestamp(c) if (c := safe_window_cutoff(now, s)) else None for b, s in windows.items()
    }


async def active_rate_window_cutoffs(
    session: AsyncSession, now: datetime
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """Load exact-bucket and catalog-prefix retention cutoffs from live config tables."""
    exact: dict[str, int] = {}
    q1 = (
        "SELECT project_id,pool_id,operation_scope,rate_window_seconds,"
        "key_pool_id,limit_scope FROM project_pool_allocations"
    )
    q2 = "SELECT id,rate_window_seconds,operations,operation_limits FROM key_pools"
    q3 = "SELECT id,constraints FROM upstream_quota_pools"
    q4 = "SELECT rate_json FROM provider_limits WHERE rate_json IS NOT NULL"
    for fn, sql in (
        (extract_allocation_windows, q1),
        (extract_key_pool_windows, q2),
        (extract_upstream_pool_windows, q3),
    ):
        for b, s in fn(tuple(r) for r in (await session.execute(text(sql))).all()).items():
            _keep_max(exact, b, s)
    cat = (await session.scalars(text(q4))).all()
    return build_cutoff_map(exact, now), build_cutoff_map(extract_catalog_windows(cat), now)


async def _prepare_cutoff_tables(
    session: AsyncSession, *, exact_cutoffs: _Cutoffs, catalog_cutoffs: _Cutoffs
) -> None:
    await session.execute(_DDL)
    await session.execute(_CLEAR)
    rows = [{"t": "exact", "k": b, "c": c} for b, c in exact_cutoffs.items()]
    rows += [{"t": "catalog", "k": p, "c": c} for p, c in catalog_cutoffs.items()]
    if rows:
        await session.execute(_INS, rows)


async def purge_expired_rate_attempts(session: AsyncSession, now: datetime) -> int:
    """Delete expired rate attempts inside the caller's serialized transaction."""
    exact, catalog = await active_rate_window_cutoffs(session, now)
    await _prepare_cutoff_tables(session, exact_cutoffs=exact, catalog_cutoffs=catalog)
    res = await session.execute(text(PURGE_EXPIRED_ATTEMPTS_SQL), {"now_ts": _timestamp(now)})
    await session.execute(_CLEAR)
    return int(getattr(res, "rowcount", 0) or 0)
