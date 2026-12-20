"""Unit tests for SecretSlotService: slot naming, pre-encryption, and origin-bound CAS."""

from __future__ import annotations

from typing import cast

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.encrypted_store import PreEncryptedSecretSlot, SecretSlotConflict
from polyweb.services import secret_slots as ss
from polyweb.services.settings import SettingsStorageUnavailable


class _PreEncVault:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.slots = dict(initial or {})
        self.tombstones: set[str] = set()
        self.encrypt_calls: list[str] = []
        self.pre_writes: list[str] = []
        self.inline_writes: list[str] = []

    async def get(self, name: str) -> str | None:
        return None if name in self.tombstones else self.slots.get(name)

    def encrypt_slot(self, name: str, value: str) -> PreEncryptedSecretSlot:
        self.encrypt_calls.append(name)
        return PreEncryptedSecretSlot(name=name, payload_json=f"ENC:{value}")

    async def has_active_slot_in_session(self, _s: AsyncSession, name: str) -> bool:
        return name not in self.tombstones and name in self.slots

    async def get_in_session(self, _s: AsyncSession, name: str) -> str | None:
        return await self.get(name)

    async def write_preencrypted_slot_in_session(
        self, _s: AsyncSession, slot: PreEncryptedSecretSlot
    ) -> None:
        if slot.name in self.slots or slot.name in self.tombstones:
            raise SecretSlotConflict(slot.name)
        self.pre_writes.append(slot.name)
        self.slots[slot.name] = slot.payload_json.removeprefix("ENC:")

    async def create_slot_in_session(self, _s: AsyncSession, name: str, value: str) -> None:
        if name in self.slots or name in self.tombstones:
            raise SecretSlotConflict(name)
        self.inline_writes.append(name)
        self.slots[name] = value

    async def tombstone_in_session(self, _s: AsyncSession, name: str) -> None:
        self.slots.pop(name, None)
        self.tombstones.add(name)


def _slot_fn(slot: str, rev: int) -> str:
    return ss.format_vault_slot_name(
        "storage", slot, rev, allowed_slots=("sql_password", "otel_api_key", "otel_auth_headers")
    )


def test_slot_naming_planning_and_safe_repr() -> None:
    assert _slot_fn("sql_password", 2) == "storage.sql_password.r2"
    with pytest.raises(TypeError):
        ss.format_vault_slot_name("storage", cast(str, 1), 0)
    with pytest.raises(ValueError, match="unknown storage"):
        _slot_fn("bad", 0)
    with pytest.raises(TypeError):
        _slot_fn("sql_password", cast(int, True))
    with pytest.raises(ValueError, match=">= 0"):
        _slot_fn("sql_password", -1)

    plan = ss.plan_origin_bound_slots(
        [
            ("sql_password", SecretStr(" pw-1 "), False, ("pg", "a"), ("pg", "b")),
            ("otel_api_key", None, False, ("https", "a", 443), ("https", "b", 443)),
            ("otel_auth_headers", None, True, ("https", "a", 443), ("https", "a", 443)),
        ]
    )
    assert plan == {
        "sql_password": ("pw-1", False),
        "otel_api_key": (None, True),
        "otel_auth_headers": (None, True),
    }
    assert ss.plan_needs_bump(plan) is True
    assert ss.plan_needs_bump({"a": (None, False)}) is False

    pre = PreEncryptedSecretSlot("storage.sql_password.r1", '{"ct":"super-secret-ct"}')
    assert "super-secret-ct" not in repr(pre)
    prep = ss.PreparedVaultPlan(0, 1, {pre.name: pre})
    assert "super-secret-ct" not in repr(prep)


@pytest.mark.asyncio
async def test_prepare_apply_resolve_and_same_origin_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _PreEncVault({"storage.otel_api_key.r0": "otel-k0"})
    svc = ss.SecretSlotService(vault)
    fake_s = cast(AsyncSession, object())
    slots = ("sql_password", "otel_api_key", "otel_auth_headers")

    # Empty slot clear does not trigger a spurious vault_revision bump; delete wins over write.
    eff, bump = await svc.resolve_plan_in_session(
        fake_s,
        [("sql_password", None, True), ("otel_api_key", "ignored", True)],
        prev_rev=0,
        slot_fn=_slot_fn,
    )
    assert eff == {"sql_password": (None, False), "otel_api_key": (None, True)} and bump
    eff0, bump0 = await svc.resolve_plan_in_session(
        fake_s,
        [("sql_password", None, True), ("otel_api_key", None, False)],
        prev_rev=0,
        slot_fn=_slot_fn,
    )
    assert eff0 == {"sql_password": (None, False), "otel_api_key": (None, False)} and not bump0

    # Rotate sql_password, copy-forward otel_api_key, leave otel_auth_headers empty.
    plan = {
        "sql_password": ("pw-new", False),
        "otel_api_key": (None, False),
        "otel_auth_headers": (None, False),
    }
    prepared = await svc.prepare_plan(plan, prev_rev=0, next_rev=1, slots=slots, slot_fn=_slot_fn)
    assert vault.encrypt_calls == ["storage.sql_password.r1", "storage.otel_api_key.r1"]
    assert prepared.copy_forward_slots == frozenset({"otel_api_key"})
    assert prepared.known_empty_slots == frozenset({"otel_auth_headers"})

    # Applying with matching revisions uses pre-encrypted envelopes with ZERO inline crypto.
    await svc.apply_plan_in_session(
        fake_s, plan, prev_rev=0, next_rev=1, slots=slots, slot_fn=_slot_fn, prepared=prepared
    )
    assert vault.pre_writes == ["storage.sql_password.r1", "storage.otel_api_key.r1"]
    assert vault.inline_writes == []
    assert await svc.read_slot("storage.sql_password.r1") == "pw-new"
    assert await svc.read_slot("storage.otel_api_key.r1") == "otel-k0"
    assert await svc.slot_configured("storage.otel_auth_headers.r1") is False

    # Divergent explicit write never consumes a copy-forward pre-encrypted envelope.
    div_vault = _PreEncVault({"storage.otel_api_key.r0": "otel-k0"})
    div_svc = ss.SecretSlotService(div_vault)
    div_prep = await div_svc.prepare_plan(
        {"otel_api_key": (None, False)},
        prev_rev=0,
        next_rev=1,
        slots=("otel_api_key",),
        slot_fn=_slot_fn,
    )
    await div_svc.apply_plan_in_session(
        fake_s,
        {"otel_api_key": ("otel-explicit", False)},
        prev_rev=0,
        next_rev=1,
        slots=("otel_api_key",),
        slot_fn=_slot_fn,
        prepared=div_prep,
    )
    assert div_vault.pre_writes == [] and div_vault.inline_writes == ["storage.otel_api_key.r1"]
    assert await div_svc.read_slot("storage.otel_api_key.r1") == "otel-explicit"

    # Same-origin probe secret guard: inline wins, same origin loads, cross-origin/None fail closed.
    assert (
        await svc.resolve_same_origin_secret(
            SecretStr(" in "),
            slot_name="storage.otel_api_key.r1",
            target_origin="https://evil.example",
            saved_origin="https://good.example",
        )
        == "in"
    )
    assert (
        await svc.resolve_same_origin_secret(
            None,
            slot_name="storage.otel_api_key.r1",
            target_origin="https://good.example",
            saved_origin="https://good.example",
        )
        == "otel-k0"
    )
    for tgt in ("https://evil.example", None):
        assert (
            await svc.resolve_same_origin_secret(
                None,
                slot_name="storage.otel_api_key.r1",
                target_origin=tgt,
                saved_origin="https://good.example",
            )
            is None
        )

    # Fail-closed when secret_store is None and DB has an active encrypted row.
    async def _active(_s: AsyncSession, _name: str) -> bool:
        return True

    monkeypatch.setattr(ss, "has_active_secret_slot_row", _active)
    with pytest.raises(SettingsStorageUnavailable, match="encrypted secret store"):
        await ss.SecretSlotService(None).resolve_plan_in_session(
            fake_s, [("sql_password", None, True)], prev_rev=0, slot_fn=_slot_fn
        )
