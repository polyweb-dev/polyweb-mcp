"""Single-hop SQLite read pool and serialized writer for latency-critical paths.

SQLAlchemy's async ``aiosqlite`` bridge performs one greenlet switch and one
cross-thread queue handoff per SQL statement. On hot request paths that run
several indexed queries inside one logical read snapshot or one atomic
``BEGIN IMMEDIATE`` transaction, those per-statement hops dominate latency and
hold SQLite's single writer lock for tens of milliseconds.

This module provides a small, domain-free executor bound to a file-backed
SQLite database:

* **Readers** run on a bounded pool of daemon threads, each owning one
  persistent ``query_only=ON`` WAL connection. An entire multi-query snapshot
  executes in a single thread handoff.
* **Writers** funnel through one dedicated daemon thread owning a persistent
  ``isolation_level=None`` WAL connection. Intra-process writers serialize in
  FIFO order with zero ``SQLITE_BUSY`` backoff jitter while keeping real
  ``BEGIN IMMEDIATE`` durability and cross-process contention safety.

Worker threads start lazily on first use and close their SQLite handles cleanly
when :meth:`SQLiteFastExecutor.close` runs.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import queue
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar, cast

T = TypeVar("T")

_SQLITE_TIMEOUT_SECONDS = 30.0
_DEFAULT_READERS = 0
_DEFAULT_WRITE_ATTEMPTS = 5
_LOCK_BACKOFF_BASE_SECONDS = 0.002
_PRIORITY_SHUTDOWN = -1
_PRIORITY_HIGH = 0
_PRIORITY_NORMAL = 1

_REGISTRY_LOCK = threading.Lock()
_ACTIVE_EXECUTORS: dict[Path, list[weakref.ref[SQLiteFastExecutor]]] = {}


def active_fast_executor(database_path: Path) -> SQLiteFastExecutor | None:
    """Return the active fast executor for ``database_path``, if one is open."""

    resolved = database_path.resolve()
    with _REGISTRY_LOCK:
        entries = _ACTIVE_EXECUTORS.get(resolved)
        if not entries:
            return None
        alive = [ref for ref in entries if ref() is not None]
        if len(alive) != len(entries):
            if alive:
                _ACTIVE_EXECUTORS[resolved] = alive
            else:
                _ACTIVE_EXECUTORS.pop(resolved, None)
        for ref in reversed(alive):
            executor = ref()
            if executor is not None and not executor._closed:
                return executor
        return None


def _unregister_executor(resolved: Path, target_id: int) -> None:
    with _REGISTRY_LOCK:
        entries = _ACTIVE_EXECUTORS.get(resolved)
        if not entries:
            return
        remaining = [ref for ref in entries if (obj := ref()) is not None and id(obj) != target_id]
        if remaining:
            _ACTIVE_EXECUTORS[resolved] = remaining
        else:
            _ACTIVE_EXECUTORS.pop(resolved, None)


@dataclass(slots=True)
class _Job:
    fn: Callable[[sqlite3.Connection], Any]
    loop: asyncio.AbstractEventLoop | None
    future: asyncio.Future[Any] | concurrent.futures.Future[Any]
    is_write: bool
    snapshot: bool
    max_attempts: int


_FALLBACK = object()


def _is_lock_error(error: sqlite3.OperationalError) -> bool:
    message = str(error).lower()
    return "database is locked" in message or "database table is locked" in message


def _open_connection(
    path: Path, *, read_only: bool, busy_timeout_ms: int = 30000
) -> sqlite3.Connection:
    conn = sqlite3.connect(
        path,
        timeout=0.0 if busy_timeout_ms == 0 else _SQLITE_TIMEOUT_SECONDS,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    conn.execute("PRAGMA cache_size = -64000")
    conn.execute("PRAGMA mmap_size = 268435456")
    conn.execute("PRAGMA temp_store = MEMORY")
    if read_only:
        conn.execute("PRAGMA query_only = ON")
    else:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint = 8000")
        conn.execute("PRAGMA journal_size_limit = 67108864")
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _run_read_job(conn: sqlite3.Connection, job: _Job) -> Any:
    if not job.snapshot:
        return job.fn(conn)
    conn.execute("BEGIN")
    try:
        return job.fn(conn)
    finally:
        with suppress(Exception):
            if conn.in_transaction:
                conn.execute("ROLLBACK")


def _begin_immediate(conn: sqlite3.Connection, max_attempts: int) -> None:
    attempts = max(1, max_attempts)
    for attempt in range(attempts):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as error:
            if _is_lock_error(error) and attempt + 1 < attempts:
                time.sleep(_LOCK_BACKOFF_BASE_SECONDS * (2**attempt))
                continue
            raise


def _run_write_job(conn: sqlite3.Connection, job: _Job) -> Any:
    _begin_immediate(conn, job.max_attempts)
    try:
        result = job.fn(conn)
        conn.execute("COMMIT")
        return result
    except BaseException:
        with suppress(Exception):
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        raise


def _resolve_future(
    loop: asyncio.AbstractEventLoop | None,
    future: asyncio.Future[Any] | concurrent.futures.Future[Any],
    *,
    result: Any = None,
    error: BaseException | None = None,
) -> None:
    if future.done():
        return
    if loop is None:
        assert isinstance(future, concurrent.futures.Future)
        with suppress(concurrent.futures.InvalidStateError):
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)
        return
    assert isinstance(future, asyncio.Future)
    with suppress(RuntimeError):
        if error is not None:
            loop.call_soon_threadsafe(_set_exception_safe, future, error)
        else:
            loop.call_soon_threadsafe(_set_result_safe, future, result)


def _set_result_safe(future: asyncio.Future[Any], result: Any) -> None:
    if not future.done():
        future.set_result(result)


def _set_exception_safe(future: asyncio.Future[Any], error: BaseException) -> None:
    if not future.done():
        future.set_exception(error)


def _worker_loop(
    path: Path,
    work_queue: queue.Queue[_Job | None] | queue.PriorityQueue[tuple[int, int, _Job | None]],
    *,
    read_only: bool,
    write_lock: threading.Lock | None = None,
) -> None:
    conn: sqlite3.Connection | None = None
    try:
        while True:
            item = work_queue.get()
            job = item[2] if isinstance(item, tuple) else item
            if job is None:
                break
            if job.future.cancelled():
                continue
            try:
                if conn is None:
                    conn = _open_connection(path, read_only=read_only)
                if job.is_write:
                    if write_lock is not None:
                        with write_lock:
                            result = _run_write_job(conn, job)
                    else:
                        result = _run_write_job(conn, job)
                else:
                    result = _run_read_job(conn, job)
            except BaseException as error:
                with suppress(Exception):
                    _resolve_future(job.loop, job.future, error=error)
            else:
                with suppress(Exception):
                    _resolve_future(job.loop, job.future, result=result)
    finally:
        if conn is not None:
            with suppress(Exception):
                conn.close()


def _shutdown_workers(
    read_queue: queue.PriorityQueue[tuple[int, int, _Job | None]],
    read_seq: itertools.count[int],
    write_queue: queue.Queue[_Job | None],
    readers: list[threading.Thread],
    writer: list[threading.Thread],
    inline_conns: dict[int, sqlite3.Connection],
    inline_write_conns: dict[int, sqlite3.Connection],
    write_lock: threading.Lock,
    resolved: Path | None = None,
    target_id: int | None = None,
) -> None:
    if resolved is not None and target_id is not None:
        _unregister_executor(resolved, target_id)
    for _ in readers:
        read_queue.put((_PRIORITY_SHUTDOWN, next(read_seq), None))
    for _ in writer:
        write_queue.put(None)
    for thread in (*readers, *writer):
        if thread.is_alive():
            thread.join(timeout=2.0)
    readers.clear()
    writer.clear()
    for conn in list(inline_conns.values()):
        with suppress(Exception):
            conn.close()
    inline_conns.clear()
    acquired = write_lock.acquire(timeout=2.0)
    try:
        for conn in list(inline_write_conns.values()):
            with suppress(Exception):
                conn.close()
        inline_write_conns.clear()
    finally:
        if acquired:
            write_lock.release()


class SQLiteFastExecutor:
    """Single-hop SQLite read pool and serialized writer for one database file."""

    def __init__(self, database_path: Path, *, reader_count: int = _DEFAULT_READERS) -> None:
        self._path = database_path
        self._resolved = database_path.resolve()
        self._reader_count = max(0, reader_count)
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._closed = False
        self._read_queue: queue.PriorityQueue[tuple[int, int, _Job | None]] = queue.PriorityQueue()
        self._read_seq: itertools.count[int] = itertools.count()
        self._write_queue: queue.Queue[_Job | None] = queue.Queue()
        self._readers: list[threading.Thread] = []
        self._writer: list[threading.Thread] = []
        self._inline_conns: dict[int, sqlite3.Connection] = {}
        self._inline_write_conns: dict[int, sqlite3.Connection] = {}
        with _REGISTRY_LOCK:
            _ACTIVE_EXECUTORS.setdefault(self._resolved, []).append(weakref.ref(self))
        self._finalizer: weakref.finalize[..., Any] = weakref.finalize(
            self,
            _shutdown_workers,
            self._read_queue,
            self._read_seq,
            self._write_queue,
            self._readers,
            self._writer,
            self._inline_conns,
            self._inline_write_conns,
            self._write_lock,
            self._resolved,
            id(self),
        )

    @property
    def database_path(self) -> Path:
        """Return the SQLite file this executor serves."""

        return self._path

    @property
    def is_closed(self) -> bool:
        """Return whether :meth:`close` has already released this executor."""

        return self._closed

    def _ensure_readers(self) -> None:
        if self._readers:
            return
        with self._lock:
            if self._closed:
                raise RuntimeError("SQLiteFastExecutor is closed")
            if self._readers:
                return
            for idx in range(self._reader_count):
                thread = threading.Thread(
                    target=_worker_loop,
                    args=(self._path, self._read_queue),
                    kwargs={"read_only": True},
                    name=f"polyweb-sqlite-reader-{idx}",
                    daemon=True,
                )
                thread.start()
                self._readers.append(thread)

    def _ensure_writer(self) -> None:
        if self._writer:
            return
        with self._lock:
            if self._closed:
                raise RuntimeError("SQLiteFastExecutor is closed")
            if self._writer:
                return
            thread = threading.Thread(
                target=_worker_loop,
                args=(self._path, self._write_queue),
                kwargs={"read_only": False, "write_lock": self._write_lock},
                name="polyweb-sqlite-writer",
                daemon=True,
            )
            thread.start()
            self._writer.append(thread)

    def _inline_read_conn(self) -> sqlite3.Connection:
        tid = threading.get_ident()
        conn = self._inline_conns.get(tid)
        if conn is not None and not self._closed:
            return conn
        with self._lock:
            if self._closed:
                raise RuntimeError("SQLiteFastExecutor is closed")
            conn = self._inline_conns.get(tid)
            if conn is None:
                conn = _open_connection(self._path, read_only=True)
                self._inline_conns[tid] = conn
            return conn

    def _inline_write_conn(self) -> sqlite3.Connection:
        tid = threading.get_ident()
        conn = self._inline_write_conns.get(tid)
        if conn is not None and not self._closed:
            return conn
        with self._lock:
            if self._closed:
                raise RuntimeError("SQLiteFastExecutor is closed")
            conn = self._inline_write_conns.get(tid)
            if conn is None:
                conn = _open_connection(self._path, read_only=False, busy_timeout_ms=0)
                self._inline_write_conns[tid] = conn
            return conn

    async def read(
        self,
        fn: Callable[[sqlite3.Connection], T],
        *,
        snapshot: bool = False,
        priority: bool = False,
    ) -> T:
        """Execute ``fn(conn)`` in one hop on a persistent read-only connection."""

        if self._reader_count == 0:
            conn = self._inline_read_conn()
            if not snapshot:
                return fn(conn)
            conn.execute("BEGIN")
            try:
                return fn(conn)
            finally:
                with suppress(Exception):
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
        self._ensure_readers()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[T] = loop.create_future()
        job = _Job(
            fn=fn,
            loop=loop,
            future=future,
            is_write=False,
            snapshot=snapshot,
            max_attempts=1,
        )
        rank = _PRIORITY_HIGH if priority else _PRIORITY_NORMAL
        self._read_queue.put((rank, next(self._read_seq), job))
        return await future

    def _try_inline_write(self, fn: Callable[[sqlite3.Connection], T]) -> T | object:
        """Run one uncontended write inline (``busy_timeout = 0``), else return ``_FALLBACK``."""

        if (
            self._reader_count != 0
            or not self._write_queue.empty()
            or not self._write_lock.acquire(blocking=False)
        ):
            return _FALLBACK
        try:
            if self._closed:
                raise RuntimeError("SQLiteFastExecutor is closed")
            if not self._write_queue.empty():
                return _FALLBACK
            conn = self._inline_write_conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except sqlite3.OperationalError as error:
                with suppress(Exception):
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                if _is_lock_error(error):
                    return _FALLBACK
                raise
            except BaseException:
                with suppress(Exception):
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                raise
        finally:
            self._write_lock.release()

    async def write_tx(
        self,
        fn: Callable[[sqlite3.Connection], T],
        *,
        max_attempts: int = _DEFAULT_WRITE_ATTEMPTS,
    ) -> T:
        """Execute ``fn(conn)`` inside one serialized ``BEGIN IMMEDIATE`` transaction.

        In inline mode (``reader_count == 0``), an uncontended write runs
        directly on a non-blocking (``busy_timeout = 0``) connection on the
        calling thread — avoiding GIL contention and thread wakeups while
        instantly falling back to the background writer thread whenever another
        process or thread holds the SQLite write lock.
        """

        if self._closed:
            raise RuntimeError("SQLiteFastExecutor is closed")
        inline_result = self._try_inline_write(fn)
        if inline_result is not _FALLBACK:
            return cast(T, inline_result)

        self._ensure_writer()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[T] = loop.create_future()
        self._write_queue.put(
            _Job(
                fn=fn,
                loop=loop,
                future=future,
                is_write=True,
                snapshot=False,
                max_attempts=max_attempts,
            )
        )
        return await future

    def write_tx_sync(
        self,
        fn: Callable[[sqlite3.Connection], T],
        *,
        max_attempts: int = _DEFAULT_WRITE_ATTEMPTS,
    ) -> T:
        """Execute ``fn(conn)`` synchronously on the serialized writer thread."""

        self._ensure_writer()
        future: concurrent.futures.Future[T] = concurrent.futures.Future()
        self._write_queue.put(
            _Job(
                fn=fn,
                loop=None,
                future=future,
                is_write=True,
                snapshot=False,
                max_attempts=max_attempts,
            )
        )
        return future.result()

    def close(self) -> None:
        """Stop all worker threads and close their SQLite connections; idempotent."""

        with self._lock:
            if self._closed:
                return
            self._closed = True
            readers = list(self._readers)
            writer = list(self._writer)
            self._readers.clear()
            self._writer.clear()
        self._finalizer.detach()
        _shutdown_workers(
            self._read_queue,
            self._read_seq,
            self._write_queue,
            readers,
            writer,
            self._inline_conns,
            self._inline_write_conns,
            self._write_lock,
            self._resolved,
            id(self),
        )


def _original_class_method(expected_cls: type[Any], attr: str) -> Any:
    originals = expected_cls.__dict__.get("_FAST_PATH_ORIGINALS")
    if isinstance(originals, dict) and attr in originals:
        return originals[attr]
    return expected_cls.__dict__.get(attr)


def is_unpatched_class_method(expected_cls: type[Any], attr: str) -> bool:
    """Return True when ``expected_cls.<attr>`` is still its original unpatched method."""

    expected = _original_class_method(expected_cls, attr)
    return expected is not None and getattr(expected_cls, attr, None) is expected


def is_unpatched_method(obj: Any, attr: str, expected_cls: type[Any]) -> bool:
    """Return True when ``obj.<attr>`` is still the unpatched method on ``expected_cls``."""

    expected = _original_class_method(expected_cls, attr)
    if expected is None or getattr(type(obj), attr, None) is not expected:
        return False
    inst_dict = getattr(obj, "__dict__", None)
    if isinstance(inst_dict, dict) and attr in inst_dict:
        inst_val = inst_dict[attr]
        return (
            getattr(inst_val, "__func__", None) is expected
            and getattr(inst_val, "__self__", None) is obj
        )
    return True


__all__ = [
    "SQLiteFastExecutor",
    "active_fast_executor",
    "is_unpatched_class_method",
    "is_unpatched_method",
]
