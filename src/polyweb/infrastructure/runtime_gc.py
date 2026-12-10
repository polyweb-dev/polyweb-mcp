"""CPython cyclic GC tuning for long-lived ASGI and MCP server processes.

Importing FastAPI, SQLAlchemy, Pydantic, OpenTelemetry, and Polyweb allocates
>300,000 long-lived module, type, and schema objects in CPython generation 2.
Without freezing those immutable startup graphs, every automatic gen-2 cyclic
GC traverses all >300k objects on the asyncio event loop thread, stalling all
in-flight requests for 240-380 ms.

Freezing static startup objects via :func:`gc.freeze` removes them from cyclic
GC scans (cutting gen-2 pauses to ~5 ms) while leaving reference counting and
normal cyclic collection of per-request objects untouched.
"""

from __future__ import annotations

import gc

_FROZEN_ONCE = False


def freeze_startup_gc(*, force: bool = False) -> bool:
    """Move static startup graphs out of gen-2 cyclic GC scans.

    By default this runs once per process (tracked via ``_FROZEN_ONCE``,
    because CPython itself starts with a non-zero ``gc.get_freeze_count()``)
    so multi-app test runners do not accumulate frozen per-test fixtures.
    Server entrypoints and owned-repository lifespans pass ``force=True`` once
    all routes and schemas are loaded.
    """

    global _FROZEN_ONCE
    if not gc.isenabled():
        return False
    if not force and _FROZEN_ONCE:
        return False
    gc.collect()
    gc.freeze()
    _FROZEN_ONCE = True
    return True


__all__ = ["freeze_startup_gc"]
