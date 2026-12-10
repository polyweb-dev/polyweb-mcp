"""Unit tests for SQLiteFastExecutor: priority reads, serialized writes, rollback, teardown."""

from __future__ import annotations

import asyncio
import gc
import sqlite3
import threading
from pathlib import Path
from typing import ClassVar

import pytest

from polyweb.persistence.sqlite_fast import (
    SQLiteFastExecutor,
    active_fast_executor,
    is_unpatched_class_method,
    is_unpatched_method,
)


async def test_serialized_writer_and_concurrent_readers_converge(tmp_path: Path) -> None:
    db = tmp_path / "fast.db"
    executor = SQLiteFastExecutor(db, reader_count=3)
    try:
        assert active_fast_executor(db) is executor

        await executor.write_tx(
            lambda conn: (
                conn.execute(
                    "CREATE TABLE counter (id INTEGER PRIMARY KEY, value INTEGER NOT NULL)"
                )
                and conn.execute("INSERT INTO counter (id, value) VALUES (1, 0)")
            )
        )

        async def _inc() -> None:
            def _step(conn: sqlite3.Connection) -> None:
                row = conn.execute("SELECT value FROM counter WHERE id = 1").fetchone()
                conn.execute("UPDATE counter SET value = ? WHERE id = 1", (int(row[0]) + 1,))

            await executor.write_tx(_step)

        await asyncio.gather(*(_inc() for _ in range(40)))

        # Synchronous writer path shares the exact same serialized writer thread.
        def _sync_inc(conn: sqlite3.Connection) -> int:
            row = conn.execute("SELECT value FROM counter WHERE id = 1").fetchone()
            new_val = int(row[0]) + 1
            conn.execute("UPDATE counter SET value = ? WHERE id = 1", (new_val,))
            return new_val

        assert await asyncio.to_thread(executor.write_tx_sync, _sync_inc) == 41

        reads = await asyncio.gather(
            *(
                executor.read(
                    lambda conn: int(
                        conn.execute("SELECT value FROM counter WHERE id = 1").fetchone()[0]
                    ),
                    snapshot=True,
                )
                for _ in range(20)
            )
        )
        assert reads == [41] * 20
    finally:
        executor.close()


async def test_priority_reads_overtake_queued_normal_reads(tmp_path: Path) -> None:
    db = tmp_path / "priority.db"
    executor = SQLiteFastExecutor(db, reader_count=1)
    try:
        await executor.write_tx(lambda conn: conn.execute("CREATE TABLE t (x INTEGER)"))

        entered = threading.Event()
        release = threading.Event()
        order: list[str] = []

        def _blocker(conn: sqlite3.Connection) -> None:
            conn.execute("SELECT 1").fetchone()
            entered.set()
            assert release.wait(timeout=5.0)
            order.append("blocker")

        def _record(label: str) -> int:
            order.append(label)
            return 1

        blocker_task = asyncio.create_task(executor.read(_blocker))
        await asyncio.to_thread(entered.wait, 5.0)

        normal_1 = asyncio.create_task(executor.read(lambda _c: _record("normal-1")))
        normal_2 = asyncio.create_task(executor.read(lambda _c: _record("normal-2")))
        # Yield once so both normal reads are enqueued before the priority read.
        await asyncio.sleep(0)
        high = asyncio.create_task(executor.read(lambda _c: _record("priority"), priority=True))
        await asyncio.sleep(0)

        release.set()
        await asyncio.gather(blocker_task, normal_1, normal_2, high)
        assert order == ["blocker", "priority", "normal-1", "normal-2"]
    finally:
        executor.close()


async def test_write_tx_rolls_back_on_error_and_keeps_writer_healthy(tmp_path: Path) -> None:
    db = tmp_path / "rollback.db"
    executor = SQLiteFastExecutor(db, reader_count=1)
    try:
        await executor.write_tx(lambda conn: conn.execute("CREATE TABLE items (name TEXT UNIQUE)"))

        def _failing(conn: sqlite3.Connection) -> None:
            conn.execute("INSERT INTO items (name) VALUES ('should-rollback')")
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            await executor.write_tx(_failing)

        count = await executor.read(
            lambda conn: int(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0])
        )
        assert count == 0

        await executor.write_tx(lambda conn: conn.execute("INSERT INTO items (name) VALUES ('ok')"))
        names = await executor.read(
            lambda conn: [r[0] for r in conn.execute("SELECT name FROM items").fetchall()]
        )
        assert names == ["ok"]
    finally:
        executor.close()


async def test_close_unregisters_stops_threads_and_is_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "close.db"
    executor = SQLiteFastExecutor(db, reader_count=2)
    await executor.write_tx(lambda conn: conn.execute("CREATE TABLE ping (v INTEGER)"))
    await executor.read(lambda conn: conn.execute("SELECT 1").fetchone())

    assert active_fast_executor(db) is executor
    worker_threads = [*executor._readers, *executor._writer]
    assert len(worker_threads) == 3

    executor.close()
    executor.close()  # idempotent

    assert active_fast_executor(db) is None
    assert all(not thread.is_alive() for thread in worker_threads)
    with pytest.raises(RuntimeError, match="closed"):
        await executor.read(lambda conn: conn.execute("SELECT 1").fetchone())
    with pytest.raises(RuntimeError, match="closed"):
        await executor.write_tx(lambda conn: conn.execute("SELECT 1").fetchone())


async def test_default_inline_reads_run_without_reader_threads_and_close_cleanly(
    tmp_path: Path,
) -> None:
    db = tmp_path / "inline.db"
    executor = SQLiteFastExecutor(db)
    assert executor._readers == []
    assert executor._writer == []
    await executor.write_tx(
        lambda conn: (
            conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v INTEGER NOT NULL)")
            and conn.execute("INSERT INTO kv (k, v) VALUES ('a', 7)")
        )
    )
    # Uncontended inline writes run directly on the calling thread without spawning a writer thread.
    assert executor._writer == []
    assert len(executor._inline_write_conns) == 1
    value = await executor.read(
        lambda conn: int(conn.execute("SELECT v FROM kv WHERE k = 'a'").fetchone()[0]),
        snapshot=True,
    )
    assert value == 7
    assert len(executor._inline_conns) == 1

    # Synchronous writes start the background writer thread and stay serialized with inline writes.
    assert (
        await asyncio.to_thread(
            executor.write_tx_sync,
            lambda conn: (
                conn.execute("UPDATE kv SET v = 9 WHERE k = 'a'")
                and int(conn.execute("SELECT v FROM kv WHERE k = 'a'").fetchone()[0])
            ),
        )
        == 9
    )
    assert len(executor._writer) == 1
    writer = executor._writer[0]

    executor.close()
    assert executor._inline_conns == {}
    assert executor._inline_write_conns == {}
    assert not writer.is_alive()
    with pytest.raises(RuntimeError, match="closed"):
        await executor.read(lambda conn: conn.execute("SELECT 1").fetchone())
    with pytest.raises(RuntimeError, match="closed"):
        await executor.write_tx(lambda conn: conn.execute("SELECT 1").fetchone())


async def test_inline_write_falls_back_to_writer_thread_when_externally_locked(
    tmp_path: Path,
) -> None:
    db = tmp_path / "contended.db"
    executor = SQLiteFastExecutor(db)
    ext = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    try:
        await executor.write_tx(
            lambda conn: conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
        )
        # Hold an external SQLite write lock to simulate another process writing concurrently.
        ext.execute("BEGIN IMMEDIATE")
        write_task = asyncio.create_task(
            executor.write_tx(
                lambda conn: conn.execute("INSERT INTO items (label) VALUES ('from-fallback')")
            )
        )
        # Yield briefly: inline non-blocking BEGIN IMMEDIATE sees SQLITE_BUSY and offloads to the
        # background writer thread instead of blocking the event loop.
        await asyncio.sleep(0.05)
        assert not write_task.done()
        assert len(executor._writer) == 1
        ext.execute("COMMIT")
        await asyncio.wait_for(write_task, timeout=5.0)

        rows = await executor.read(
            lambda conn: [r[0] for r in conn.execute("SELECT label FROM items").fetchall()]
        )
        assert rows == ["from-fallback"]
    finally:
        with pytest.MonkeyPatch.context():
            ext.close()
        executor.close()


def test_is_unpatched_method_detects_class_and_instance_patches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Target:
        def op(self) -> str:
            return "orig"

        _FAST_PATH_ORIGINALS: ClassVar[dict[str, object]] = {"op": op}

    inst = _Target()
    assert is_unpatched_method(inst, "op", _Target)
    assert is_unpatched_class_method(_Target, "op")

    monkeypatch.setattr(inst, "op", lambda: "instance-patch")
    assert not is_unpatched_method(inst, "op", _Target)
    assert is_unpatched_class_method(_Target, "op")

    monkeypatch.undo()
    assert is_unpatched_method(inst, "op", _Target)

    monkeypatch.setattr(_Target, "op", lambda self: "class-patch")
    assert not is_unpatched_method(inst, "op", _Target)
    assert not is_unpatched_class_method(_Target, "op")


def test_active_fast_executor_releases_unclosed_executor_on_gc(tmp_path: Path) -> None:
    db = tmp_path / "gc.db"
    executor: SQLiteFastExecutor | None = SQLiteFastExecutor(db)
    assert active_fast_executor(db) is executor
    executor = None
    gc.collect()
    assert active_fast_executor(db) is None


def test_writer_thread_survives_closed_event_loop_on_fallback_write(tmp_path: Path) -> None:
    """Closing a caller's event loop before a fallback write completes must not kill the writer."""

    import time

    db = tmp_path / "closed-loop.db"
    executor = SQLiteFastExecutor(db)
    ext = sqlite3.connect(db, isolation_level=None)
    try:
        loop_setup = asyncio.new_event_loop()
        try:
            loop_setup.run_until_complete(
                executor.write_tx(
                    lambda conn: conn.execute("CREATE TABLE log (entry TEXT NOT NULL)")
                )
            )
        finally:
            loop_setup.close()

        # Hold SQLite's write lock externally so write_tx falls back to the writer thread.
        ext.execute("BEGIN IMMEDIATE")

        loop_closed = asyncio.new_event_loop()

        async def _enqueue_and_wait_for_dequeue() -> None:
            task = asyncio.create_task(
                executor.write_tx(
                    lambda conn: conn.execute("INSERT INTO log (entry) VALUES ('from-closed-loop')")
                )
            )
            deadline = time.monotonic() + 5.0
            while not (
                executor._writer and executor._write_queue.empty() and executor._write_lock.locked()
            ):
                assert time.monotonic() < deadline, "writer thread never dequeued fallback job"
                await asyncio.sleep(0.005)
            # Leave the job running on the writer thread without cancelling its future,
            # then close the event loop before the writer calls call_soon_threadsafe.
            del task

        loop_closed.run_until_complete(_enqueue_and_wait_for_dequeue())
        loop_closed.close()

        # Release the external lock so the writer commits and resolves against the closed loop.
        ext.execute("ROLLBACK")
        deadline = time.monotonic() + 5.0
        while executor._write_lock.locked():
            assert time.monotonic() < deadline, "writer never finished blocked commit"
            time.sleep(0.005)
        time.sleep(0.05)

        assert executor._writer and executor._writer[0].is_alive(), "writer thread died"

        # A subsequent fallback write on a new loop must complete instead of hanging forever.
        ext.execute("BEGIN IMMEDIATE")
        loop_next = asyncio.new_event_loop()
        try:

            async def _second_fallback() -> str:
                task = asyncio.create_task(
                    executor.write_tx(
                        lambda conn: (
                            conn.execute("INSERT INTO log (entry) VALUES ('after-survival')")
                            and "ok"
                        )
                    )
                )
                wait_until = time.monotonic() + 5.0
                while not (executor._write_queue.empty() and executor._write_lock.locked()):
                    assert time.monotonic() < wait_until, "second fallback never dequeued"
                    await asyncio.sleep(0.005)
                ext.execute("ROLLBACK")
                return await asyncio.wait_for(task, timeout=2.0)

            assert loop_next.run_until_complete(_second_fallback()) == "ok"
        finally:
            loop_next.close()
    finally:
        if ext.in_transaction:
            ext.execute("ROLLBACK")
        ext.close()
        executor.close()
