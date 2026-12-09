"""Unit tests for non-stalling coalesced trace flushing and snapshot span export."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from polyweb.infrastructure.observability import _SnapshotBatchSpanProcessor
from polyweb.infrastructure.observability_asgi import flush_traces


class _GatedRuntime:
    """Fake runtime whose synchronous ``force_flush`` pauses on per-call gates."""

    def __init__(self) -> None:
        self.calls = 0
        self.call_started = [threading.Event(), threading.Event()]
        self.call_release = [threading.Event(), threading.Event()]

    def force_flush(self, timeout_millis: int = 500) -> bool:
        del timeout_millis
        idx = self.calls
        self.calls += 1
        if idx < len(self.call_started):
            self.call_started[idx].set()
            assert self.call_release[idx].wait(timeout=5.0)
        return True


async def test_coalesced_flusher_unblocks_first_caller_before_followup_wave() -> None:
    runtime = _GatedRuntime()

    first_task = asyncio.create_task(flush_traces(runtime))  # type: ignore[arg-type]
    await asyncio.to_thread(runtime.call_started[0].wait, 5.0)

    # Concurrent callers arriving mid-flush coalesce onto a single follow-up wave.
    second_task = asyncio.create_task(flush_traces(runtime))  # type: ignore[arg-type]
    third_task = asyncio.create_task(flush_traces(runtime))  # type: ignore[arg-type]
    await asyncio.sleep(0)

    # Release wave 1 while keeping wave 2 blocked: first_task must finish immediately!
    runtime.call_release[0].set()
    await asyncio.wait_for(first_task, timeout=2.0)

    await asyncio.to_thread(runtime.call_started[1].wait, 5.0)
    assert not second_task.done()
    assert not third_task.done()

    runtime.call_release[1].set()
    await asyncio.wait_for(asyncio.gather(second_task, third_task), timeout=2.0)
    assert runtime.calls == 2


def _fake_span(name: str, *, sampled: bool = True) -> ReadableSpan:
    return SimpleNamespace(
        name=name,
        context=SimpleNamespace(trace_flags=SimpleNamespace(sampled=sampled)),
    )  # type: ignore[return-value]


class _CapturingExporter(SpanExporter):
    def __init__(self, on_export: Any = None) -> None:
        self.batches: list[list[str]] = []
        self.async_batches: list[list[str]] = []
        self._on_export = on_export

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        names = [span.name for span in spans]
        self.batches.append(names)
        if self._on_export is not None:
            self._on_export(names)
        return SpanExportResult.SUCCESS

    async def aexport(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        names = [span.name for span in spans]
        self.async_batches.append(names)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


def test_snapshot_processor_drains_one_snapshot_without_looping_on_new_arrivals() -> None:
    processor_holder: list[_SnapshotBatchSpanProcessor] = []

    def _append_concurrent_span(exported: list[str]) -> None:
        if exported == ["req-1"]:
            processor_holder[0].on_end(_fake_span("req-2"))

    exporter = _CapturingExporter(on_export=_append_concurrent_span)
    processor = _SnapshotBatchSpanProcessor(exporter)
    processor_holder.append(processor)

    processor.on_end(_fake_span("req-1"))
    processor.on_end(_fake_span("unsampled", sampled=False))

    # First flush exports ONLY the snapshot taken at entry ("req-1"), not "req-2".
    assert processor.force_flush() is True
    assert exporter.batches == [["req-1"]]

    # Second flush exports the newly arrived "req-2".
    assert processor.force_flush() is True
    assert exporter.batches == [["req-1"], ["req-2"]]

    # Empty flush is a no-op.
    assert processor.force_flush() is True
    assert len(exporter.batches) == 2


async def test_snapshot_processor_aforce_flush_uses_async_exporter_and_skips_empty() -> None:
    exporter = _CapturingExporter()
    processor = _SnapshotBatchSpanProcessor(exporter)

    assert await processor.aforce_flush() is True
    assert exporter.async_batches == []

    processor.on_end(_fake_span("a"))
    processor.on_end(_fake_span("b"))
    assert await processor.aforce_flush() is True
    assert exporter.async_batches == [["a", "b"]]
    assert exporter.batches == []
