"""Unit tests for startup CPython cyclic GC freezing."""

from __future__ import annotations

import gc

import pytest

from polyweb.infrastructure.runtime_gc import freeze_startup_gc


def test_freeze_startup_gc_freezes_once_unless_forced(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    frozen = [0]
    enabled = [True]

    monkeypatch.setattr(gc, "isenabled", lambda: enabled[0])
    monkeypatch.setattr(gc, "get_freeze_count", lambda: frozen[0])
    monkeypatch.setattr(gc, "collect", lambda: calls.append("collect") or 0)

    def _freeze() -> None:
        calls.append("freeze")
        frozen[0] += 100

    monkeypatch.setattr(gc, "freeze", _freeze)

    assert freeze_startup_gc() is True
    assert calls == ["collect", "freeze"]

    # Second call without force is a no-op so multi-app tests do not accumulate frozen state.
    assert freeze_startup_gc() is False
    assert calls == ["collect", "freeze"]

    # Explicit force freezes newly loaded server routes/schemas.
    assert freeze_startup_gc(force=True) is True
    assert calls == ["collect", "freeze", "collect", "freeze"]

    # When GC is disabled, freeze_startup_gc respects it and does nothing.
    enabled[0] = False
    assert freeze_startup_gc(force=True) is False
    assert calls == ["collect", "freeze", "collect", "freeze"]
