"""Single-writer async micro-batcher for cache events, usage rows, and hit touches.

Coalesces L1/L3 hit-count touches and micro-batches cache events and zero-unit
usage rows behind one serialized ``_flush_lock``. Shutdown and serialization
invariants are verified by ``formal/tla/cache/CacheTelemetryFlushLifecycle.tla``.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from types import TracebackType
from typing import Final, Literal, Protocol, Self, runtime_checkable

from polyweb.models.cache import CacheEventRecord
from polyweb.persistence.storage import UsageBatchEntry

_LOGGER = logging.getLogger(__name__)

DEFAULT_FLUSH_INTERVAL_SECONDS: Final[float] = 0.05
DEFAULT_BATCH_SIZE: Final[int] = 64
DEFAULT_MAX_BUFFER_SIZE: Final[int] = 4096

type TouchMap = Mapping[str, tuple[int, datetime]]
type _DropKind = Literal["events", "usage", "exact", "document"]
type _Snapshot = tuple[
    dict[str, tuple[int, datetime]],
    dict[str, tuple[int, datetime]],
    tuple[CacheEventRecord, ...],
    tuple[UsageBatchEntry, ...],
]


@runtime_checkable
class CacheEventSink(Protocol):
    """Typed sink for batched cache lookup, hit, miss, and bypass events."""

    async def record_events_batch(self, events: Sequence[CacheEventRecord]) -> int: ...


@runtime_checkable
class UsageBatchSink(Protocol):
    """Typed sink for batched zero-unit cache-hit usage ledger rows."""

    async def record_usage_batch(self, entries: Sequence[UsageBatchEntry]) -> int:
        """Persist ``entries`` and return the failed/rolled-back row count (``0`` on success)."""


@runtime_checkable
class CacheTouchSink(Protocol):
    """Typed sink for coalesced L1 exact and L3 document hit-count touches."""

    async def touch_exact_batch(self, touches: TouchMap) -> int: ...
    async def touch_document_batch(self, touches: TouchMap) -> int: ...


@dataclass(frozen=True, slots=True)
class TelemetryDropStats:
    """Cumulative counts of telemetry items dropped due to bounded-buffer overflow."""

    events: int = 0
    usage: int = 0
    exact_touches: int = 0
    document_touches: int = 0

    @property
    def total(self) -> int:
        """Total number of items dropped across all four telemetry buffers."""
        return self.events + self.usage + self.exact_touches + self.document_touches


def _validate_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a positive integer")
    if value < 1:
        raise ValueError(f"{name} must be >= 1")
    return value


def _validate_positive_seconds(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite positive number")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0.0:
        raise ValueError(f"{name} must be a finite positive number")
    return seconds


def _validate_cache_key(cache_key: object) -> str:
    if not isinstance(cache_key, str):
        raise TypeError("cache_key must be a non-empty string")
    if not cache_key.strip():
        raise ValueError("cache_key must be a non-empty string")
    return cache_key


def _validate_aware_utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def _validate_sinks(
    event_sink: CacheEventSink | None,
    usage_sink: UsageBatchSink | None,
    touch_sink: CacheTouchSink | None,
) -> None:
    if event_sink is not None and not isinstance(event_sink, CacheEventSink):
        raise TypeError("event_sink must implement CacheEventSink")
    if usage_sink is not None and not isinstance(usage_sink, UsageBatchSink):
        raise TypeError("usage_sink must implement UsageBatchSink")
    if touch_sink is not None and not isinstance(touch_sink, CacheTouchSink):
        raise TypeError("touch_sink must implement CacheTouchSink")


def _consume_task_result(task: asyncio.Task[None]) -> None:
    with suppress(asyncio.CancelledError):
        task.exception()


class CacheTelemetryBatcher:
    """Single-writer async batcher for cache events, hit usage, and coalesced touches."""

    def __init__(
        self,
        *,
        event_sink: CacheEventSink | None = None,
        usage_sink: UsageBatchSink | None = None,
        touch_sink: CacheTouchSink | None = None,
        flush_interval_seconds: float = DEFAULT_FLUSH_INTERVAL_SECONDS,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_buffer_size: int = DEFAULT_MAX_BUFFER_SIZE,
    ) -> None:
        _validate_sinks(event_sink, usage_sink, touch_sink)
        self._event_sink = event_sink
        self._usage_sink = usage_sink
        self._touch_sink = touch_sink
        self._flush_interval = _validate_positive_seconds(
            flush_interval_seconds, "flush_interval_seconds"
        )
        self._batch_size = _validate_positive_int(batch_size, "batch_size")
        self._max_buffer_size = _validate_positive_int(max_buffer_size, "max_buffer_size")
        self._exact_touches: dict[str, tuple[int, datetime]] = {}
        self._document_touches: dict[str, tuple[int, datetime]] = {}
        self._pending_events: list[CacheEventRecord] = []
        self._pending_usage: list[UsageBatchEntry] = []
        self._drops: dict[_DropKind, int] = {"events": 0, "usage": 0, "exact": 0, "document": 0}
        self._flush_lock = asyncio.Lock()
        self._flush_wakeup = asyncio.Event()
        self._flush_task: asyncio.Task[None] | None = None
        self._drain_task: asyncio.Task[None] | None = None
        self._enqueue_gen = 0
        self._flushed_gen = 0
        self._closed = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        await self.aclose()

    @property
    def closed(self) -> bool:
        """Return whether ``aclose()`` has been called on this batcher."""
        return self._closed

    @property
    def pending_count(self) -> int:
        """Total distinct items currently buffered across all four telemetry queues."""
        return (
            len(self._exact_touches)
            + len(self._document_touches)
            + len(self._pending_events)
            + len(self._pending_usage)
        )

    @property
    def drop_stats(self) -> TelemetryDropStats:
        """Snapshot of cumulative bounded-buffer overflow drop counters."""
        d = self._drops
        return TelemetryDropStats(d["events"], d["usage"], d["exact"], d["document"])

    def _append_bounded[ItemT](
        self, items: list[ItemT], item: ItemT, enabled: bool, kind: _DropKind, msg: str
    ) -> bool:
        if self._closed or not enabled:
            return False
        if len(items) >= self._max_buffer_size:
            self._drops[kind] += 1
            _LOGGER.warning(msg)
            return False
        items.append(item)
        self._enqueue_flush()
        return True

    def record_event(self, event: CacheEventRecord) -> bool:
        """Enqueue a cache telemetry event into the bounded event buffer."""
        if not isinstance(event, CacheEventRecord):
            raise TypeError("event must be a CacheEventRecord")
        _validate_aware_utc(event.observed_at, "event.observed_at")
        msg = "cache.event_buffer_full; dropping event"
        return self._append_bounded(
            self._pending_events, event, self._event_sink is not None, "events", msg
        )

    def record_usage(self, entry: UsageBatchEntry) -> bool:
        """Enqueue a zero-unit cache-hit usage ledger entry into the bounded usage buffer."""
        if not isinstance(entry, UsageBatchEntry):
            raise TypeError("entry must be a UsageBatchEntry")
        _validate_aware_utc(entry.event.observed_at, "entry.event.observed_at")
        msg = "cache.usage_buffer_full; dropping usage entry"
        return self._append_bounded(
            self._pending_usage, entry, self._usage_sink is not None, "usage", msg
        )

    def record_exact_touch(self, cache_key: str, touched_at: datetime) -> bool:
        """Coalesce an L1 exact-search hit touch into the bounded touch buffer."""
        msg = "cache.exact_touch_buffer_full; dropping touch"
        return self._record_touch(self._exact_touches, cache_key, touched_at, "exact", msg)

    def record_document_touch(self, cache_key: str, touched_at: datetime) -> bool:
        """Coalesce an L3 document-fetch hit touch into the bounded touch buffer."""
        msg = "cache.document_touch_buffer_full; dropping touch"
        return self._record_touch(self._document_touches, cache_key, touched_at, "document", msg)

    def _record_touch(
        self,
        bucket: dict[str, tuple[int, datetime]],
        cache_key: str,
        touched_at: datetime,
        kind: _DropKind,
        msg: str,
    ) -> bool:
        key = _validate_cache_key(cache_key)
        ts_utc = _validate_aware_utc(touched_at, "touched_at")
        if self._closed or self._touch_sink is None:
            return False
        prev = bucket.get(key)
        if prev is not None:
            prev_count, prev_ts = prev
            bucket[key] = (prev_count + 1, ts_utc if ts_utc > prev_ts else prev_ts)
        elif len(bucket) >= self._max_buffer_size:
            self._drops[kind] += 1
            _LOGGER.warning(msg)
            return False
        else:
            bucket[key] = (1, ts_utc)
        self._enqueue_flush()
        return True

    def _snapshot(self) -> _Snapshot:
        snap: _Snapshot = (
            self._exact_touches,
            self._document_touches,
            tuple(self._pending_events),
            tuple(self._pending_usage),
        )
        self._exact_touches, self._document_touches = {}, {}
        self._pending_events.clear()
        self._pending_usage.clear()
        return snap

    async def _run_sink(self, log_event: str, call: Callable[[], Awaitable[int]]) -> int | None:
        try:
            return await call()
        except Exception:
            _LOGGER.warning(log_event, exc_info=True)
            return None

    async def _persist_touches(self, exact: TouchMap, docs: TouchMap) -> None:
        sink = self._touch_sink
        if sink is None:
            return
        if exact:
            await self._run_sink(
                "cache.exact_touch_batch_failed", lambda: sink.touch_exact_batch(exact)
            )
        if docs:
            await self._run_sink(
                "cache.document_touch_batch_failed", lambda: sink.touch_document_batch(docs)
            )

    async def _persist_records(
        self, events: Sequence[CacheEventRecord], usage: Sequence[UsageBatchEntry]
    ) -> None:
        if (event_sink := self._event_sink) is not None and events:
            await self._run_sink(
                "cache.event_batch_write_failed", lambda: event_sink.record_events_batch(events)
            )
        if (usage_sink := self._usage_sink) is not None and usage:
            failed = await self._run_sink(
                "cache.usage_batch_write_failed", lambda: usage_sink.record_usage_batch(usage)
            )
            if failed is not None and failed > 0:
                _LOGGER.warning(
                    "cache.usage_batch_partial_failure failed=%d total=%d", failed, len(usage)
                )

    async def _drain_batch(self) -> None:
        try:
            async with self._flush_lock:
                snap_gen = self._enqueue_gen
                exact, docs, events, usage = self._snapshot()
                await self._persist_touches(exact, docs)
                await self._persist_records(events, usage)
                self._flushed_gen = snap_gen
        finally:
            self._drain_task = None

    def _ensure_drain_task(self) -> asyncio.Task[None] | None:
        if self._drain_task is not None:
            return self._drain_task
        if self.pending_count == 0:
            return None
        task = asyncio.create_task(self._drain_batch(), name="polyweb-cache-telemetry-drain")
        task.add_done_callback(_consume_task_result)
        self._drain_task = task
        return task

    async def flush(self) -> None:
        """Wait for any active flush and durably drain telemetry enqueued up to now."""
        target_gen = self._enqueue_gen
        while self._flushed_gen < target_gen and (task := self._ensure_drain_task()) is not None:
            await asyncio.shield(task)
        if self.pending_count == 0:
            self._flush_wakeup.set()

    async def _flush_loop(self) -> None:
        try:
            while True:
                self._flush_wakeup.clear()
                pending = self.pending_count
                if pending == 0:
                    return
                if pending < self._batch_size and not self._closed:
                    with suppress(TimeoutError):
                        async with asyncio.timeout(self._flush_interval):
                            await self._flush_wakeup.wait()
                if (task := self._ensure_drain_task()) is not None:
                    await asyncio.shield(task)
                if self._closed and self.pending_count == 0:
                    return
        finally:
            self._flush_task = None

    def _enqueue_flush(self) -> None:
        self._enqueue_gen += 1
        if self.pending_count >= self._batch_size:
            self._flush_wakeup.set()
        if self._flush_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._flush_loop(), name="polyweb-cache-telemetry-flush")
        task.add_done_callback(_consume_task_result)
        self._flush_task = task

    async def aclose(self) -> None:
        """Wake any active flush loop without cancelling it and drain all buffered items."""
        self._closed = True
        self._flush_wakeup.set()
        if (flush_task := self._flush_task) is not None:
            await asyncio.shield(flush_task)
        await self.flush()


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_FLUSH_INTERVAL_SECONDS",
    "DEFAULT_MAX_BUFFER_SIZE",
    "CacheEventSink",
    "CacheTelemetryBatcher",
    "CacheTouchSink",
    "TelemetryDropStats",
    "TouchMap",
    "UsageBatchSink",
]
