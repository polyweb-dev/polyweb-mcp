"""Unit tests for CacheTelemetryBatcher buffering, coalescing, serialization, and lifecycle."""

from __future__ import annotations

import asyncio
import logging
import warnings
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from polyweb.models.cache import CacheEventRecord, CacheHitTier
from polyweb.models.contracts import UnitKind, UsageEvent, UsageOperation
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.persistence.storage import UsageBatchEntry
from polyweb.services.cache_telemetry import CacheTelemetryBatcher, TelemetryDropStats

T0 = datetime(2026, 12, 12, 8, 0, 0, tzinfo=UTC)
_P, _A = uuid4(), uuid4()
_ATTR = ExecutionAttribution(project_id=_P, actor_type=ActorType.HUMAN, actor_id=_A)


def _ev(i: int) -> CacheEventRecord:
    return CacheEventRecord(
        project_id=_P,
        account_id=_A,
        operation="search",
        provider="exa",
        tier=CacheHitTier.EXACT,
        hit=True,
        query_preview=f"q-{i}",
        observed_at=T0,
    )


def _use(i: int) -> UsageBatchEntry:
    return UsageBatchEntry(
        event=UsageEvent(
            provider="exa",
            operation=UsageOperation.SEARCH,
            units=Decimal("0"),
            unit_kind=UnitKind.FREE,
            request_id=f"r-{i}",
            observed_at=T0,
        ),
        attribution=_ATTR,
    )


class _FakeSink:
    def __init__(
        self, *, usage_failed: int = 0, gated: bool = False, gate_on: str = "events"
    ) -> None:
        self.out: dict[str, list[Any]] = {"events": [], "usage": [], "exact": [], "docs": []}
        self.usage_failed, self.fail, self.gate_on = usage_failed, set[str](), gate_on
        self.started, self.cancelled = asyncio.Event(), False
        self.release = asyncio.Event() if gated else None

    async def _rec(self, name: str, item: Any, ret: int) -> int:
        if name in self.fail:
            raise RuntimeError(f"{name} boom")
        if self.release is not None and name == self.gate_on:
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        self.out[name].append(item)
        return ret

    async def record_events_batch(self, events: Sequence[CacheEventRecord]) -> int:
        return await self._rec("events", tuple(events), len(events))

    async def record_usage_batch(self, entries: Sequence[UsageBatchEntry]) -> int:
        return await self._rec("usage", tuple(entries), self.usage_failed)

    async def touch_exact_batch(self, touches: Mapping[str, tuple[int, datetime]]) -> int:
        return await self._rec("exact", dict(touches), len(touches))

    async def touch_document_batch(self, touches: Mapping[str, tuple[int, datetime]]) -> int:
        return await self._rec("docs", dict(touches), len(touches))


def _all(sink: _FakeSink, **kw: Any) -> CacheTelemetryBatcher:
    return CacheTelemetryBatcher(
        event_sink=sink, usage_sink=sink, touch_sink=sink, flush_interval_seconds=60.0, **kw
    )


async def _gated(ev_id: int) -> tuple[_FakeSink, CacheTelemetryBatcher]:
    sink = _FakeSink(gated=True)
    batcher = CacheTelemetryBatcher(event_sink=sink, flush_interval_seconds=60.0, batch_size=1)
    assert batcher.record_event(_ev(ev_id))
    await asyncio.wait_for(sink.started.wait(), timeout=1.0)
    return sink, batcher


async def test_overflow_coalescing_and_optional_sinks() -> None:
    sink = _FakeSink()
    b = _all(sink, batch_size=100, max_buffer_size=2)
    t_late = (T0 + timedelta(seconds=30)).astimezone(timezone(timedelta(hours=2)))
    assert b.record_exact_touch("k1", T0) and b.record_exact_touch("k2", T0)
    assert b.record_exact_touch("k1", t_late) and b.record_exact_touch(
        "k1", T0 - timedelta(seconds=5)
    )
    assert not b.record_exact_touch("k3", T0)
    assert b.record_document_touch("d1", T0) and b.record_document_touch("d2", T0)
    assert b.record_document_touch("d1", t_late) and not b.record_document_touch("d3", T0)
    assert b.record_event(_ev(1)) and b.record_event(_ev(2)) and not b.record_event(_ev(3))
    assert b.record_usage(_use(1)) and b.record_usage(_use(2)) and not b.record_usage(_use(3))
    want = TelemetryDropStats(events=1, usage=1, exact_touches=1, document_touches=1)
    assert b.pending_count == 8 and b.drop_stats == want and b.drop_stats.total == 4
    await b.aclose()
    assert b.pending_count == 0 and b.closed
    assert sink.out["exact"] == [{"k1": (3, t_late.astimezone(UTC)), "k2": (1, T0)}]
    assert sink.out["docs"] == [{"d1": (2, t_late.astimezone(UTC)), "d2": (1, T0)}]
    assert len(sink.out["events"][0]) == 2 and len(sink.out["usage"][0]) == 2
    async with CacheTelemetryBatcher(event_sink=sink, flush_interval_seconds=60.0) as ev_only:
        assert not ev_only.record_usage(_use(9)) and not ev_only.record_exact_touch("k9", T0)
        assert ev_only.record_event(_ev(9)) and ev_only.drop_stats.total == 0
    async with CacheTelemetryBatcher(touch_sink=sink, flush_interval_seconds=60.0) as touch_only:
        assert touch_only.record_exact_touch("k0", T0)
    assert not CacheTelemetryBatcher().record_event(_ev(9)) and len(sink.out["events"]) == 2


async def test_threshold_interval_concurrent_flush_and_unlock_guard() -> None:
    sink = _FakeSink()
    b = CacheTelemetryBatcher(event_sink=sink, flush_interval_seconds=60.0, batch_size=2)
    assert b.record_event(_ev(1))
    t1 = b._flush_task
    assert t1 is not None
    await asyncio.sleep(0)
    assert not sink.out["events"] and b.record_event(_ev(2)) and b._flush_task is t1
    await asyncio.wait_for(t1, timeout=1.0)
    assert len(sink.out["events"][0]) == 2 and b._flush_task is None and b.record_event(_ev(5))
    t_sleep = b._flush_task
    assert t_sleep is not None
    await asyncio.sleep(0)
    await b.flush()
    await asyncio.wait_for(t_sleep, timeout=1.0)
    assert b._flush_task is None

    b2 = CacheTelemetryBatcher(event_sink=sink, flush_interval_seconds=0.015, batch_size=10)
    assert b2.record_event(_ev(3)) and b2._flush_task is not None
    await asyncio.wait_for(b2._flush_task, timeout=1.0)
    assert sink.out["events"][2][0].query_preview == "q-3"

    s3, b3 = await _gated(1)
    w = asyncio.create_task(b3.flush())
    await asyncio.sleep(0)
    assert not w.done() and b3.record_event(_ev(2)) and s3.release is not None
    s3.release.set()
    await asyncio.wait_for(w, timeout=1.0)
    s3.started.clear()
    s3.release = asyncio.Event()
    assert b3.record_event(_ev(3))
    f1 = asyncio.create_task(b3.flush())
    await asyncio.wait_for(s3.started.wait(), timeout=1.0)
    f2 = asyncio.create_task(b3.flush())
    assert b3.record_event(_ev(4))
    s3.release.set()
    await asyncio.wait_for(asyncio.gather(f1, f2), timeout=1.0)
    assert [e.query_preview for xs in s3.out["events"] for e in xs] == ["q-1", "q-2", "q-3", "q-4"]
    s4 = _FakeSink(gated=True)
    b4 = CacheTelemetryBatcher(event_sink=s4, flush_interval_seconds=60.0, batch_size=100)
    assert b4.record_event(_ev(20))
    fw = asyncio.create_task(b4.flush())
    await asyncio.wait_for(s4.started.wait(), timeout=1.0)
    assert b4.record_event(_ev(21)) and s4.release is not None
    old_rel, s4.release = s4.release, asyncio.Event()
    old_rel.set()
    await asyncio.wait_for(fw, timeout=1.0)
    assert b4.pending_count == 1 and [e.query_preview for e in s4.out["events"][0]] == ["q-20"]
    s4.release.set()
    await asyncio.gather(b.aclose(), b2.aclose(), b3.aclose(), b4.aclose())
    assert [e.query_preview for xs in s4.out["events"] for e in xs] == ["q-20", "q-21"]


async def test_failure_isolation_and_aclose_wake_not_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = _FakeSink(usage_failed=1)
    sink.fail = {"exact", "events"}
    b = _all(sink)
    assert b.record_exact_touch("k1", T0) and b.record_document_touch("d1", T0)
    assert b.record_event(_ev(1)) and b.record_usage(_use(1))
    with caplog.at_level(logging.WARNING, logger="polyweb.services.cache_telemetry"):
        await b.flush()
    assert sink.out["docs"] == [{"d1": (1, T0)}] and len(sink.out["usage"]) == 1
    assert "exact_touch_batch_failed" in caplog.text and "event_batch_write_failed" in caplog.text
    assert "usage_batch_partial_failure" in caplog.text
    sink.fail = {"docs", "usage"}
    assert b.record_document_touch("d2", T0) and b.record_usage(_use(2))
    await b.aclose()

    s2, b2 = await _gated(10)
    assert b2.record_event(_ev(11)) and s2.release is not None
    c1, c2 = asyncio.create_task(b2.aclose()), asyncio.create_task(b2.aclose())
    await asyncio.sleep(0)
    assert not s2.cancelled and not c1.done()
    c1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await c1
    await asyncio.sleep(0)
    assert not s2.cancelled and not c2.done()
    s2.release.set()
    await asyncio.wait_for(c2, timeout=1.0)
    assert [e.query_preview for xs in s2.out["events"] for e in xs] == ["q-10", "q-11"]
    assert not s2.cancelled and not b2.record_event(_ev(12)) and not b2.record_usage(_use(12))
    assert (
        not b2.record_exact_touch("k12", T0) and b2._flush_task is None and b2._drain_task is None
    )
    await b2.aclose()
    await b2.flush()

    s3 = _FakeSink(gated=True, gate_on="exact")
    b3 = _all(s3, batch_size=100)
    assert b3.record_exact_touch("kx", T0) and b3.record_document_touch("dx", T0)
    assert b3.record_event(_ev(20)) and b3.record_usage(_use(20))
    f_cancel = asyncio.create_task(b3.flush())
    await asyncio.wait_for(s3.started.wait(), timeout=1.0)
    f_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await f_cancel
    assert not s3.cancelled and b3._drain_task is not None
    close_t = asyncio.create_task(b3.aclose())
    await asyncio.sleep(0)
    assert not close_t.done() and s3.release is not None
    s3.release.set()
    await asyncio.wait_for(close_t, timeout=1.0)
    assert not s3.cancelled and b3._drain_task is None and b3._flush_task is None
    assert s3.out["exact"] == [{"kx": (1, T0)}] and s3.out["docs"] == [{"dx": (1, T0)}]
    assert len(s3.out["events"][0]) == 1 and len(s3.out["usage"][0]) == 1


@pytest.mark.parametrize(
    ("field", "bad_t", "bad_v"),
    [
        ("flush_interval_seconds", (True, "0.1"), (0.0, -1.0, float("nan"), float("inf"))),
        ("batch_size", (True, "2"), (0, -1)),
        ("max_buffer_size", (False, 1.5), (0, -1)),
        ("event_sink", (object(),), ()),
        ("usage_sink", (object(),), ()),
        ("touch_sink", (object(),), ()),
    ],
)
def test_validation_rejects_bad_config_and_inputs(
    field: str, bad_t: tuple[Any, ...], bad_v: tuple[Any, ...]
) -> None:
    for exc, vals in ((TypeError, bad_t), (ValueError, bad_v)):
        for value in vals:
            with pytest.raises(exc):
                CacheTelemetryBatcher(**{field: value})
    if field == "touch_sink":
        naive, bv = datetime(2026, 12, 12, 8, 0, 0), _all(_FakeSink())
        bad_ev = _ev(0).model_copy(update={"observed_at": naive})
        bad_u = UsageBatchEntry(_use(0).event.model_copy(update={"observed_at": naive}), _ATTR)
        for fn, t_args, v_args in (
            (bv.record_event, ("x",), (bad_ev,)),
            (bv.record_usage, ("x",), (bad_u,)),
            (bv.record_exact_touch, (123, T0), ("  ", T0)),
            (bv.record_document_touch, ("d1", "now"), ("d1", naive)),
        ):
            with pytest.raises(TypeError):
                fn(*t_args)
            with pytest.raises(ValueError):
                fn(*v_args)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            sync_sink = _FakeSink()
            bs = _all(sync_sink, batch_size=1)
            assert bs.record_event(_ev(1)) and bs.record_usage(_use(1))
            assert bs.record_exact_touch("k1", T0) and bs.record_document_touch("d1", T0)
            assert bs.pending_count == 4 and bs._flush_task is None
        assert not caught
        asyncio.run(bs.aclose())
        assert bs.pending_count == 0 and len(sync_sink.out["events"][0]) == 1
        assert len(sync_sink.out["usage"][0]) == 1 and sync_sink.out["exact"] == [{"k1": (1, T0)}]
        assert sync_sink.out["docs"] == [{"d1": (1, T0)}]
