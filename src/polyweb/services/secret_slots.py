"""Shared transactional secret-slot service with pre-encryption outside SQLite locks."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.encrypted_store import (
    PreEncryptedSecretSlot,
    has_active_secret_slot_row,
)
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.services.settings import SettingsStorageUnavailable

type SlotPlan = Mapping[str, tuple[str | None, bool]]
type RawSlotIntent = tuple[str, str | None, bool]
type SlotNameFn = Callable[[str, int], str]
type _Store = AsyncSecretStore | SessionSecretStore | None
type _Sess = AsyncSession
type _Prep = PreparedVaultPlan | None


@runtime_checkable
class _ReadableStore(Protocol):
    async def get(self, name: str) -> str | None: ...


@runtime_checkable
class SessionSecretStore(Protocol):
    """Session-scoped encrypted secret store matching ``EncryptedDbSecretStore``."""

    async def get_in_session(self, session: _Sess, name: str) -> str | None: ...
    async def create_slot_in_session(self, session: _Sess, name: str, value: str) -> None: ...
    async def tombstone_in_session(self, session: _Sess, name: str) -> None: ...


@runtime_checkable
class PreEncryptingSecretStore(SessionSecretStore, Protocol):
    """Transactional secret store supporting pre-encryption before ``BEGIN IMMEDIATE``."""

    async def get(self, name: str) -> str | None: ...
    def encrypt_slot(self, name: str, value: str) -> PreEncryptedSecretSlot: ...
    async def has_active_slot_in_session(self, session: _Sess, name: str) -> bool: ...
    async def write_preencrypted_slot_in_session(
        self, session: _Sess, slot: PreEncryptedSecretSlot
    ) -> None: ...


@dataclass(frozen=True, repr=False)
class PreparedVaultPlan:
    """Ciphertext envelopes pre-encrypted outside ``BEGIN IMMEDIATE`` for one revision bump."""

    prev_rev: int
    next_rev: int
    encrypted_writes: Mapping[str, PreEncryptedSecretSlot]
    explicit_write_slots: frozenset[str] = frozenset()
    copy_forward_slots: frozenset[str] = frozenset()
    known_empty_slots: frozenset[str] = frozenset()

    def __repr__(self) -> str:
        n = len(self.encrypted_writes)
        return f"PreparedVaultPlan(prev={self.prev_rev}, next={self.next_rev}, n={n})"


def clean_secret(secret: SecretStr | str | None) -> str | None:
    raw = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
    return raw.strip() or None if raw is not None else None


def format_vault_slot_name(
    prefix: str, slot: str, rev: int = 0, *, allowed_slots: Collection[str] | None = None
) -> str:
    if not isinstance(slot, str) or not slot:
        raise TypeError("slot must be a string")
    if allowed_slots is not None and slot not in allowed_slots:
        raise ValueError(f"unknown {prefix} vault slot: {slot!r}")
    if isinstance(rev, bool) or not isinstance(rev, int):
        raise TypeError("vault_revision must be an integer")
    if rev < 0:
        raise ValueError("vault_revision must be >= 0")
    return f"{prefix}.{slot}.r{rev}"


def require_session_secret_store(secret_store: _Store) -> SessionSecretStore:
    if secret_store is None:
        raise SettingsStorageUnavailable("encrypted secret store is not configured")
    if not isinstance(secret_store, SessionSecretStore):
        raise SettingsStorageUnavailable(
            "transactional secret store is required for atomic updates"
        )
    return secret_store


def plan_needs_bump(plan: SlotPlan) -> bool:
    return any(val is not None or tomb for val, tomb in plan.values())


def plan_origin_bound_slots(
    specs: Sequence[tuple[str, SecretStr | str | None, bool, object, object]],
) -> dict[str, tuple[str | None, bool]]:
    plan: dict[str, tuple[str | None, bool]] = {}
    for slot, raw, clear, prev_o, next_o in specs:
        val = clean_secret(raw)
        tomb = bool(clear) or (prev_o != next_o and val is None)
        plan[slot] = (None if tomb else val, tomb)
    return plan


async def _copy_forward(
    s: _Sess, st: SessionSecretStore, sl: str, old: str, new: str, p: _Prep
) -> None:
    if p is not None and isinstance(st, PreEncryptingSecretStore):
        if sl in p.copy_forward_slots and (pre := p.encrypted_writes.get(new)):
            if await st.has_active_slot_in_session(s, old):
                await st.write_preencrypted_slot_in_session(s, pre)
            return
        if sl in p.known_empty_slots and not await st.has_active_slot_in_session(s, old):
            return
    if (existing := clean_secret(await st.get_in_session(s, old))) is not None:
        await st.create_slot_in_session(s, new, existing)


class SecretSlotService:
    """Unified revisioned vault slot planner, pre-encryptor, and transactional writer."""

    def __init__(self, secret_store: _Store) -> None:
        self._store = secret_store

    def require_transactional(self) -> SessionSecretStore:
        return require_session_secret_store(self._store)

    async def read_slot(self, name: str, *, session: _Sess | None = None) -> str | None:
        if session is not None and isinstance(self._store, SessionSecretStore):
            return clean_secret(await self._store.get_in_session(session, name))
        if isinstance(self._store, _ReadableStore):
            return clean_secret(await self._store.get(name))
        return None

    async def slot_configured(self, name: str, *, session: _Sess | None = None) -> bool:
        return await self.read_slot(name, session=session) is not None

    async def resolve_same_origin_secret(
        self,
        inline: SecretStr | str | None,
        *,
        slot_name: str,
        target_origin: object,
        saved_origin: object,
        session: _Sess | None = None,
    ) -> str | None:
        if (val := clean_secret(inline)) is not None:
            return val
        if target_origin is None or target_origin != saved_origin:
            return None
        return await self.read_slot(slot_name, session=session)

    async def resolve_plan_in_session(
        self, s: _Sess, raw_plan: Sequence[RawSlotIntent], *, prev_rev: int, slot_fn: SlotNameFn
    ) -> tuple[dict[str, tuple[str | None, bool]], bool]:
        plan: dict[str, tuple[str | None, bool]] = {}
        bump = False
        for slot, raw_val, wants_tomb in raw_plan:
            if wants_tomb:
                old = slot_fn(slot, prev_rev)
                if self._store is None:
                    if await has_active_secret_slot_row(s, old):
                        require_session_secret_store(None)
                    has = False
                else:
                    tx = require_session_secret_store(self._store)
                    has = (
                        await tx.has_active_slot_in_session(s, old)
                        if isinstance(tx, PreEncryptingSecretStore)
                        else clean_secret(await tx.get_in_session(s, old)) is not None
                    )
                plan[slot], bump = (None, has), bump or has
            elif (val := clean_secret(raw_val)) is not None:
                plan[slot], bump = (val, False), True
            else:
                plan[slot] = (None, False)
        return plan, bump

    async def prepare_plan(
        self,
        plan: SlotPlan,
        *,
        prev_rev: int,
        next_rev: int,
        slots: Sequence[str],
        slot_fn: SlotNameFn,
    ) -> PreparedVaultPlan:
        """Pre-encrypt new and copy-forward payloads BEFORE opening ``BEGIN IMMEDIATE``."""
        if not isinstance(self._store, PreEncryptingSecretStore):
            return PreparedVaultPlan(prev_rev, next_rev, {})
        enc, explicit = dict[str, PreEncryptedSecretSlot](), set[str]()
        copied, empty = set[str](), set[str]()
        for slot in slots:
            val, tomb = plan[slot]
            if tomb:
                continue
            new_slot = slot_fn(slot, next_rev)
            if val is not None:
                enc[new_slot] = self._store.encrypt_slot(new_slot, val)
                explicit.add(slot)
            elif (old := clean_secret(await self._store.get(slot_fn(slot, prev_rev)))) is not None:
                enc[new_slot] = self._store.encrypt_slot(new_slot, old)
                copied.add(slot)
            else:
                empty.add(slot)
        return PreparedVaultPlan(
            prev_rev, next_rev, enc, frozenset(explicit), frozenset(copied), frozenset(empty)
        )

    async def apply_plan_in_session(
        self,
        s: _Sess,
        plan: SlotPlan,
        *,
        prev_rev: int,
        next_rev: int,
        slots: Sequence[str],
        slot_fn: SlotNameFn,
        prepared: _Prep = None,
    ) -> None:
        st = self.require_transactional()
        use_p = (
            prepared
            if prepared
            and (prepared.prev_rev, prepared.next_rev) == (prev_rev, next_rev)
            and isinstance(st, PreEncryptingSecretStore)
            else None
        )
        for slot in slots:
            old, new = slot_fn(slot, prev_rev), slot_fn(slot, next_rev)
            val, tomb = plan[slot]
            if tomb:
                await st.tombstone_in_session(s, old)
                await st.tombstone_in_session(s, new)
            elif val is not None:
                if (
                    use_p
                    and slot in use_p.explicit_write_slots
                    and isinstance(st, PreEncryptingSecretStore)
                    and (pre := use_p.encrypted_writes.get(new))
                ):
                    await st.write_preencrypted_slot_in_session(s, pre)
                else:
                    await st.create_slot_in_session(s, new, val)
            else:
                await _copy_forward(s, st, slot, old, new, use_p)


async def apply_vault_plan(
    s: _Sess,
    st: SessionSecretStore,
    plan: SlotPlan,
    *,
    prev_rev: int,
    next_rev: int,
    slots: Sequence[str],
    slot_fn: SlotNameFn,
    prepared: _Prep = None,
) -> None:
    await SecretSlotService(st).apply_plan_in_session(
        s,
        plan,
        prev_rev=prev_rev,
        next_rev=next_rev,
        slots=slots,
        slot_fn=slot_fn,
        prepared=prepared,
    )
