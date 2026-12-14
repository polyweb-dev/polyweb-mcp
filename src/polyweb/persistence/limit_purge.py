"""Active-window retention and indexed purge for ``provider_rate_attempts``.

Derives per-bucket cutoffs from live config tables (covering widened buckets),
retains rows belonging to still-``reserved`` admissions, clamps huge windows
without ``OverflowError``, and deletes via ``provider_rate_attempts_expires_at``
plus primary-key lookups without full-table scans.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models.provider_limits import RateBlock
from polyweb.persistence.limit_ledger import _WINDOW_SECONDS, _load, safe_window_cutoff
from polyweb.persistence.storage import _timestamp

_WINDOW_NAME_SECONDS = {window.value: secs for window, secs in _WINDOW_SECONDS.items()}
_CUTOFF_TBL = "temp._polyweb_purge_cutoffs"
_CREATE_CUTOFFS = text(
    "CREATE TEMP TABLE IF NOT EXISTS _polyweb_purge_cutoffs "
    "(kind TEXT NOT NULL, bucket_key TEXT NOT NULL, cutoff_at TEXT, "
    "PRIMARY KEY (kind, bucket_key)) WITHOUT ROWID"
)
_CLEAR_CUTOFFS = text(f"DELETE FROM {_CUTOFF_TBL}")
_INSERT_CUTOFF = text(
    f"INSERT INTO {_CUTOFF_TBL} (kind, bucket_key, cutoff_at) VALUES (:t, :k, :c)"
)
_ALLOC_SQL = text(
    "SELECT project_id, pool_id, operation_scope, rate_window_seconds, key_pool_id, limit_scope "
    "FROM project_pool_allocations"
)
_KEY_POOL_SQL = text("SELECT id, rate_window_seconds, operations, operation_limits FROM key_pools")
_UPSTREAM_SQL = text("SELECT id, constraints FROM upstream_quota_pools")
_CATALOG_SQL = text("SELECT rate_json FROM provider_limits WHERE rate_json IS NOT NULL")

#: Indexed purge statement; exposed so integration tests verify ``EXPLAIN QUERY PLAN``.
PURGE_EXPIRED_ATTEMPTS_SQL = f"""
DELETE FROM provider_rate_attempts
WHERE expires_at < :now_ts
  AND NOT EXISTS (
    SELECT 1 FROM {_CUTOFF_TBL} c
    WHERE c.kind = 'exact' AND c.bucket_key = provider_rate_attempts.bucket_id
      AND (c.cutoff_at IS NULL OR provider_rate_attempts.attempted_at >= c.cutoff_at))
  AND NOT EXISTS (
    SELECT 1 FROM {_CUTOFF_TBL} k
    WHERE k.kind = 'catalog' AND k.bucket_key = CASE
        WHEN instr(provider_rate_attempts.bucket_id, '#') > 0
        THEN substr(provider_rate_attempts.bucket_id, 1,
                    instr(provider_rate_attempts.bucket_id, '#') - 1)
        ELSE provider_rate_attempts.bucket_id END
      AND (k.cutoff_at IS NULL OR provider_rate_attempts.attempted_at >= k.cutoff_at))
  AND NOT EXISTS (
    SELECT 1 FROM provider_limit_admissions a
    WHERE a.state = 'reserved' AND a.attempt_id = provider_rate_attempts.attempt_id)
  AND NOT EXISTS (
    SELECT 1 FROM provider_limit_admissions a
    WHERE instr(provider_rate_attempts.attempt_id, '#d') > 0 AND a.state = 'reserved'
      AND a.attempt_id = substr(provider_rate_attempts.attempt_id, 1,
                                instr(provider_rate_attempts.attempt_id, '#d') - 1))
"""


def _pos_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _record_max(target: dict[str, int], key: str, seconds: int | None) -> None:
    if seconds is not None and seconds > target.get(key, 0):
        target[key] = seconds


def _parse_json(raw: str | None) -> object:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def extract_allocation_windows(
    rows: Iterable[tuple[str, str, str, int, str | None, str | None]],
) -> dict[str, int]:
    """Map active allocation rows to their exact strict bucket retention windows."""
    windows: dict[str, int] = {}
    for project_id, pool_id, op, rate_window, key_pool_id, limit_scope in rows:
        if key_pool_id is not None:
            suffix = f":{op}:ceiling" if limit_scope == "operation" else ":ceiling"
            bucket = f"key-pool:{key_pool_id}{suffix}"
        else:
            bucket = f"project:{project_id}:{pool_id}:{op}:ceiling"
        _record_max(windows, bucket, _pos_int(rate_window))
    return windows


def extract_key_pool_windows(
    rows: Iterable[tuple[str, int, str | None, str | None]],
) -> dict[str, int]:
    """Map stored vault key pools (including per-operation overrides) to bucket windows."""
    windows: dict[str, int] = {}
    for pool_id, rate_window, ops_json, limits_json in rows:
        base = _pos_int(rate_window)
        _record_max(windows, f"key-pool:{pool_id}:ceiling", base)
        parsed_ops, parsed_limits = _parse_json(ops_json), _parse_json(limits_json)
        ops = (
            [x for x in parsed_ops if isinstance(x, str) and x]
            if isinstance(parsed_ops, list)
            else []
        )
        op_limits = parsed_limits if isinstance(parsed_limits, dict) else {}
        for op in dict.fromkeys((*ops, *(k for k in op_limits if isinstance(k, str) and k))):
            ov = op_limits.get(op)
            ov_win = _pos_int(ov.get("rate_window_seconds")) if isinstance(ov, dict) else None
            _record_max(windows, f"key-pool:{pool_id}:{op}:ceiling", ov_win or base)
    return windows


def extract_upstream_pool_windows(rows: Iterable[tuple[str, str | None]]) -> dict[str, int]:
    """Map upstream pool rate constraints to their declared strict bucket windows."""
    windows: dict[str, int] = {}
    for pool_id, constraints_json in rows:
        parsed = _parse_json(constraints_json)
        for entry in parsed if isinstance(parsed, list) else ():
            if not isinstance(entry, dict):
                continue
            raw = entry.get("window_seconds") if "window_seconds" in entry else entry.get("window")
            secs = _WINDOW_NAME_SECONDS.get(raw) if isinstance(raw, str) else _pos_int(raw)
            if secs is None:
                continue
            ops = entry.get("operations")
            op_list = (
                [op for op in ops if isinstance(op, str) and op] if isinstance(ops, list) else []
            )
            for bucket in (
                [f"pool:{pool_id}:{op}:{secs}" for op in op_list]
                if op_list
                else [f"pool:{pool_id}:{secs}"]
            ):
                _record_max(windows, bucket, secs)
    return windows


def extract_catalog_windows(rate_jsons: Iterable[str | None]) -> dict[str, int]:
    """Map catalog rate blocks to their unscoped bucket prefixes and max windows."""
    windows: dict[str, int] = {}
    for raw in rate_jsons:
        if (block := _load(RateBlock, raw)) is not None:
            for window in block.windows:
                _record_max(windows, window.bucket_id, _WINDOW_SECONDS.get(window.window))
    return windows


def build_cutoff_map(windows: Mapping[str, int], now: datetime) -> dict[str, str | None]:
    """Convert ``bucket -> window_seconds`` into overflow-safe UTC cutoff stamps."""
    return {
        bucket: (None if (cutoff := safe_window_cutoff(now, secs)) is None else _timestamp(cutoff))
        for bucket, secs in windows.items()
    }


async def active_rate_window_cutoffs(
    session: AsyncSession, now: datetime
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """Load exact-bucket and catalog-prefix retention cutoffs from live config tables."""
    exact: dict[str, int] = {}
    sources = (
        extract_allocation_windows(
            (str(r[0]), str(r[1]), str(r[2]), int(r[3]), None if r[4] is None else str(r[4]), r[5])
            for r in (await session.execute(_ALLOC_SQL)).all()
        ),
        extract_key_pool_windows(
            (str(r[0]), int(r[1]), r[2], r[3]) for r in (await session.execute(_KEY_POOL_SQL)).all()
        ),
        extract_upstream_pool_windows(
            (str(r[0]), r[1]) for r in (await session.execute(_UPSTREAM_SQL)).all()
        ),
    )
    for extracted in sources:
        for bucket, secs in extracted.items():
            _record_max(exact, bucket, secs)
    catalog_jsons = (await session.scalars(_CATALOG_SQL)).all()
    return build_cutoff_map(exact, now), build_cutoff_map(
        extract_catalog_windows(catalog_jsons), now
    )


async def _prepare_cutoff_tables(
    session: AsyncSession,
    *,
    exact_cutoffs: Mapping[str, str | None],
    catalog_cutoffs: Mapping[str, str | None],
) -> None:
    await session.execute(_CREATE_CUTOFFS)
    await session.execute(_CLEAR_CUTOFFS)
    rows = [
        *({"t": "exact", "k": b, "c": c} for b, c in exact_cutoffs.items()),
        *({"t": "catalog", "k": p, "c": c} for p, c in catalog_cutoffs.items()),
    ]
    if rows:
        await session.execute(_INSERT_CUTOFF, rows)


async def purge_expired_rate_attempts(session: AsyncSession, now: datetime) -> int:
    """Delete expired rate attempts inside the caller's serialized transaction."""
    now_ts = _timestamp(now)
    exact_cutoffs, catalog_cutoffs = await active_rate_window_cutoffs(session, now)
    await _prepare_cutoff_tables(
        session, exact_cutoffs=exact_cutoffs, catalog_cutoffs=catalog_cutoffs
    )
    result = await session.execute(text(PURGE_EXPIRED_ATTEMPTS_SQL), {"now_ts": now_ts})
    deleted = int(getattr(result, "rowcount", 0) or 0)
    await session.execute(_CLEAR_CUTOFFS)
    return deleted
