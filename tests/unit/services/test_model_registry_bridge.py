"""Unit tests for Model Registry bridge helpers, adapter builders, and vault planning."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters import cache_reranker as cr
from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.models import cache as cm
from polyweb.models import model_registry as mr
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.persistence import settings as ps
from polyweb.services import cache_admin as ca
from polyweb.services import model_registry_bridge as br
from polyweb.services import settings as ss

_PID = UUID("11111111-1111-1111-1111-111111111111")


class _Vault:
    def __init__(self, data: dict[str, str] | None = None) -> None:
        self.data = dict(data or {})
        self.tombstones: set[str] = set()

    async def get(self, name: str) -> str | None:
        return self.data.get(name)

    async def set(self, name: str, value: str) -> None:
        self.data[name] = value

    async def delete(self, name: str) -> None:
        self.data.pop(name, None)

    async def get_in_session(self, _session: Any, name: str) -> str | None:
        return self.data.get(name)

    async def create_slot_in_session(self, _session: Any, name: str, value: str) -> None:
        if name in self.data or name in self.tombstones:
            raise SecretSlotConflict(name)
        self.data[name] = value

    async def tombstone_in_session(self, _session: Any, name: str) -> None:
        self.data.pop(name, None)
        self.tombstones.add(name)


class _NonSessionVault:
    def __init__(self, data: dict[str, str]) -> None:
        self.data = dict(data)

    async def get(self, name: str) -> str | None:
        return self.data.get(name)

    async def set(self, name: str, value: str) -> None:
        self.data[name] = value

    async def delete(self, name: str) -> None:
        self.data.pop(name, None)


def test_vault_slot_names_sanitization_and_preset_inference() -> None:
    assert br.model_vault_slot_name("embedding", 2) == "cache.embedding.r2"
    assert br.model_vault_slot_name("decisions", 1) == "cache.classifier.r1"
    assert br.model_vault_slot_name("llm", 3) == "models.system.llm.r3"
    assert (
        br.model_vault_slot_name("rerank", 1, project_id=_PID) == f"cache.project.{_PID}.rerank.r1"
    )
    assert (
        br.model_vault_slot_name("embedding", 2, project_id=_PID)
        == f"models.project.{_PID}.embedding.r2"
    )
    with pytest.raises(ValueError, match="invalid capability slot"):
        br.model_vault_slot_name("bogus", 0)
    with pytest.raises(ValueError, match="invalid capability slot"):
        br.model_vault_slot_name("llm", -1)

    secret = "sk-live-secret-99999999"
    cleaned = br.sanitize_model_error(f"upstream rejected {secret}", secrets=(secret,))
    assert secret not in cleaned
    assert br.infer_preset_and_mode("embedding", "fastembed", None) == ("fastembed", "local")
    assert br.infer_preset_and_mode("embedding", "tei", "http://127.0.0.1:8080") == (
        "tei",
        "self_hosted",
    )
    assert br.infer_preset_and_mode("decisions", "heuristic", None) == ("custom", "local")
    assert br.infer_preset_and_mode("embedding", "openai_compat", "https://api.openai.com/v1") == (
        "openai",
        "cloud",
    )
    assert br.infer_preset_and_mode("embedding", "openai_compat", "http://127.0.0.1:11434/v1") == (
        "ollama",
        "local",
    )
    assert br.infer_preset_and_mode("decisions", "systemone_http", "http://127.0.0.1:9000") == (
        "local_systemone",
        "self_hosted",
    )
    assert br.infer_preset_and_mode("decisions", "gemini", None) == ("google_gemini", "cloud")
    assert br.infer_preset_and_mode("llm", "openai_compat", "https://llm.example/v1") == (
        "custom",
        "custom",
    )
    # Malformed URLs/ports fall back safely without raising ValueError.
    for bad_url in ("http://[::1", "http://127.0.0.1:99999", "http://127.0.0.1:abc"):
        assert br.infer_preset_and_mode("embedding", "openai_compat", bad_url) == (
            "custom",
            "custom",
        )
    # Unsupported preset capabilities are never inferred.
    assert br.infer_preset_and_mode("decisions", "systemone_http", "http://127.0.0.1:11434") == (
        "local_systemone",
        "self_hosted",
    )
    assert br.infer_preset_and_mode("rerank", "openai_compat", "https://api.openai.com/v1") == (
        "custom",
        "custom",
    )
    # Heuristic sensitive-text detection catches unlisted OpenAI-style keys.
    assert "sk-proj-" not in br.sanitize_model_error(
        "upstream leaked sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    )


@pytest.mark.asyncio
async def test_legacy_binding_secret_resolution_and_adapter_builders() -> None:
    cache_defaults = sm.SystemCacheDefaults(
        embedding_backend=cm.EmbeddingBackendKind.OPENAI_COMPAT,
        embedding_base_url="https://api.openai.com/v1",
        embedding_model="text-embedding-3-small",
        embedding_dimensions=1536,
        rerank_backend=cm.RerankBackendKind.COHERE_V2,
        rerank_base_url="https://api.cohere.com/v2",
        rerank_model="rerank-v3.5",
        classifier_backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
        classifier_base_url="https://openrouter.ai",
        classifier_model="openrouter/auto",
        vault_revision=2,
    )
    emb_b = br.binding_from_cache_policy(cache_defaults, "embedding")
    rer_b = br.binding_from_cache_policy(cache_defaults, "rerank")
    dec_b = br.binding_from_cache_policy(cache_defaults, "decisions")
    assert emb_b.vault_slot == "cache.embedding.r2"
    assert rer_b.provider_preset == "cohere"
    assert dec_b.provider_preset == "openrouter"

    vault = _Vault({"cache.embedding.r2": "sk-emb-secret"})
    assert await br.resolve_binding_secret("embedding", emb_b, vault) == "sk-emb-secret"
    assert (
        await br.resolve_binding_secret(
            "embedding", emb_b, vault, target_url="https://evil.example/v1"
        )
        is None
    )
    assert await br.resolve_binding_secret("embedding", None, vault) is None
    # Project-scoped and models.* slots must fail closed when vault_origin is None.
    proj_unbound = mr.CapabilityBinding(
        enabled=True,
        deployment_mode="cloud",
        provider_preset="cohere",
        backend="cohere_v2",
        base_url="https://api.cohere.com/v2",
        vault_slot=f"cache.project.{_PID}.rerank.r1",
        vault_origin=None,
    )
    models_unbound = mr.CapabilityBinding(
        enabled=True,
        deployment_mode="cloud",
        provider_preset="openai",
        backend="openai_compat",
        base_url="https://api.openai.com/v1",
        vault_slot="models.system.llm.r1",
        vault_origin=None,
    )
    scoped_vault = _Vault(
        {
            f"cache.project.{_PID}.rerank.r1": "sk-proj-secret",
            "models.system.llm.r1": "sk-llm-secret",
        }
    )
    assert await br.resolve_binding_secret("rerank", proj_unbound, scoped_vault) is None
    assert await br.resolve_binding_secret("llm", models_unbound, scoped_vault) is None
    bound_llm = models_unbound.model_copy(update={"vault_origin": "https://api.openai.com:443"})
    assert await br.resolve_binding_secret("llm", bound_llm, scoped_vault) == "sk-llm-secret"

    # Empty rerank_vault_slot in EffectiveCachePolicy does not fall back to system slot.
    pol_empty = cm.EffectiveCachePolicy(
        rerank_backend=cm.RerankBackendKind.COHERE_V2,
        rerank_base_url="https://api.cohere.com/v2",
        rerank_vault_slot="",
        vault_revision=2,
    )
    empty_b = br.binding_from_cache_policy(pol_empty, "rerank")
    assert empty_b.vault_slot is None and empty_b.vault_origin is None

    # Valid project-overridden EffectiveCachePolicy preserves same-origin vault_origin.
    pol_proj = cm.EffectiveCachePolicy(
        rerank_backend=cm.RerankBackendKind.COHERE_V2,
        rerank_base_url="https://api.cohere.com/v2",
        rerank_vault_slot=f"cache.project.{_PID}.rerank.r1",
        vault_revision=2,
    )
    proj_eff_b = br.binding_from_cache_policy(pol_proj, "rerank")
    assert proj_eff_b.vault_origin == "https://api.cohere.com:443"
    assert await br.resolve_binding_secret("rerank", proj_eff_b, scoped_vault) == "sk-proj-secret"
    assert (
        await br.resolve_binding_secret(
            "rerank", proj_eff_b, scoped_vault, target_url="https://evil.example/v2"
        )
        is None
    )

    emb_ad = br.build_embedder_from_binding(emb_b, "sk-emb-secret")
    rer_ad = br.build_reranker_from_binding(rer_b, "sk-rer-secret")
    dec_ad = br.build_decisions_classifier_from_binding(dec_b, "sk-dec-secret")
    gem_b = mr.CapabilityBinding(
        enabled=True, deployment_mode="cloud", provider_preset="google_gemini", backend="gemini"
    )
    gem_ad = br.build_decisions_classifier_from_binding(gem_b, "AIza-test-key")
    assert isinstance(emb_ad, ce.EmbeddingAdapter)
    assert isinstance(rer_ad, cr.RerankerAdapter)
    assert isinstance(dec_ad, cc.QueryClassifierAdapter)
    assert isinstance(gem_ad, cc.GeminiDecisionsAdapter)
    for res in (emb_ad, rer_ad, dec_ad, gem_ad):
        await res.aclose()
    assert br.build_embedder_from_binding(None) is None
    assert br.build_reranker_from_binding(None) is None
    assert br.build_decisions_classifier_from_binding(None) is None


@pytest.mark.asyncio
async def test_merge_plan_sync_and_commit_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    sys_doc = sm.SystemSettingsDocument(
        revision=1,
        cache=sm.SystemCacheDefaults(
            embedding_backend=cm.EmbeddingBackendKind.OPENAI_COMPAT,
            embedding_base_url="https://api.openai.com/v1",
            embedding_model="text-embedding-3-small",
            embedding_dimensions=1536,
            vault_revision=1,
        ),
    )
    slots, priv, erev = br._merge(sys_doc, None)
    assert priv is True
    assert erev == 0
    assert slots["embedding"] is not None
    assert slots["embedding"].model == "text-embedding-3-small"

    vault = _Vault({"cache.embedding.r1": "sk-old"})
    upd = mr.SystemModelsConfigUpdate.model_validate(
        {
            "expected_revision": 1,
            "embedding": {
                "enabled": True,
                "provider_preset": "openai",
                "backend": "openai_compat",
                "base_url": "https://api.openai.com/v1",
                "model": "text-embedding-3-large",
                "dimensions": 3072,
                "api_key": "sk-new-secret-1234",
            },
            "llm": {
                "enabled": True,
                "provider_preset": "openai",
                "backend": "openai_compat",
                "base_url": "https://api.openai.com/v1",
                "model": "gpt-4o-mini",
                "api_key": "sk-llm-secret-5678",
            },
        }
    )
    fake_session = cast(AsyncSession, None)
    lp, ep, _lo, nb = await br._plan_all(fake_session, vault, slots, upd, br._LSYS, True, True)
    assert br._bump(lp) is True
    assert br._bump(ep) is True
    synced = br._sync_legacy(nb, br._LSYS, sys_doc.cache)
    assert synced.embedding_model == "text-embedding-3-large"
    assert synced.embedding_dimensions == 3072

    # Key on inactive/disabled endpoint must raise validation error.
    bad = mr.SystemModelsConfigUpdate.model_validate(
        {
            "expected_revision": 1,
            "llm": {"enabled": False, "backend": "none", "api_key": "sk-invalid"},
        }
    )
    with pytest.raises(ss.SettingsValidationError, match="requires an active HTTP endpoint"):
        await br._plan_all(fake_session, vault, slots, bad, br._LSYS, True, True)

    stored_rows: dict[str, ps.StoredSettings] = {}

    class _FakeSysRepo:
        def __init__(self, _s: Any) -> None:
            pass

        async def get(self, ns: str) -> ps.StoredSettings | None:
            return stored_rows.get(ns)

        async def compare_and_set(
            self,
            *,
            namespace: str,
            schema_version: int,
            document: dict[str, Any],
            expected_revision: int,
        ) -> bool:
            cur = stored_rows.get(namespace)
            if (0 if cur is None else cur.revision) != expected_revision:
                return False
            stored_rows[namespace] = ps.StoredSettings(
                namespace, schema_version, document, expected_revision + 1
            )
            return True

    monkeypatch.setattr(ps, "SystemSettingsRepository", _FakeSysRepo)
    monkeypatch.setattr(ss, "SystemSettingsRepository", _FakeSysRepo)
    next_doc = sys_doc.model_copy(
        update={"cache": synced.model_copy(update={"vault_revision": 2}), "revision": 2}
    )
    row = await br._commit_ns(
        fake_session,
        cast(ca.SessionSecretStore, vault),
        (lp, ep, (1, 2)),
        nb,
        next_doc,
        npriv=False,
    )
    assert row.revision == 1
    assert vault.data["cache.embedding.r2"] == "sk-new-secret-1234"
    assert vault.data["models.system.llm.r1"] == "sk-llm-secret-5678"

    # Re-reading merged state uses stored models row and preserves allow_private_endpoints=False.
    merged2, priv2, erev2 = br._merge(next_doc, row)
    assert priv2 is False
    assert erev2 == 1
    assert merged2["llm"] is not None
    assert merged2["llm"].model == "gpt-4o-mini"

    # Project legacy sync builds ProjectCacheModelOverrides cleanly.
    proj_sync = br._sync_legacy(nb, br._LPRJ)
    assert isinstance(proj_sync, pm.ProjectCacheModelOverrides)


@pytest.mark.asyncio
async def test_plan_slot_reset_tombstone_and_project_commit_cas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = cast(AsyncSession, None)
    slot_name = br.model_vault_slot_name("rerank", 1, project_id=_PID)
    vault = _Vault({slot_name: "sk-proj-rerank"})
    prev = mr.CapabilityBinding(
        enabled=True,
        deployment_mode="cloud",
        provider_preset="cohere",
        backend="cohere_v2",
        base_url="https://api.cohere.com/v2",
        model="rerank-v3.5",
        vault_slot=slot_name,
        vault_origin=None,
    )

    # Resetting a slot that still has a vault secret schedules a tombstone.
    act_rst, b_rst, orig_rst = await br._plan_slot(fake_session, vault, "rerank", prev, None, True)
    assert act_rst == (None, True)
    assert b_rst is None and orig_rst is None

    # Origin change without a new key tombstones the old secret.
    chg_upd = mr.CapabilityBindingUpdate(
        enabled=True,
        deployment_mode="self_hosted",
        provider_preset="custom",
        backend="cohere_v2",
        base_url="https://rerank.internal.example/v2",
        model="rerank-custom",
    )
    act_chg, b_chg, orig_chg = await br._plan_slot(
        fake_session, vault, "rerank", prev, chg_upd, False
    )
    assert act_chg == (None, True)
    assert b_chg is not None and orig_chg is None

    # Explicit clear_api_key tombstones while keeping the endpoint.
    clr_upd = mr.CapabilityBindingUpdate(
        enabled=True,
        deployment_mode="cloud",
        provider_preset="cohere",
        backend="cohere_v2",
        base_url="https://api.cohere.com/v2",
        model="rerank-v3.5",
        clear_api_key=True,
    )
    act_clr, _b_clr, orig_clr = await br._plan_slot(
        fake_session, vault, "rerank", prev, clr_upd, False
    )
    assert act_clr == (None, True) and orig_clr is None

    # Project namespace commit writes via ProjectSettingsRepository and raises on CAS conflict.
    proj_rows: dict[tuple[UUID, str], ps.StoredSettings] = {}
    fail_cas = False

    class _FakeProjRepo:
        def __init__(self, _s: Any) -> None:
            pass

        async def get(self, *, project_id: UUID, namespace: str) -> ps.StoredSettings | None:
            return proj_rows.get((project_id, namespace))

        async def compare_and_set(
            self,
            *,
            project_id: UUID,
            namespace: str,
            schema_version: int,
            overrides: dict[str, Any],
            expected_revision: int,
        ) -> bool:
            if fail_cas:
                return False
            proj_rows[(project_id, namespace)] = ps.StoredSettings(
                namespace, schema_version, overrides, expected_revision + 1
            )
            return True

    monkeypatch.setattr(ps, "ProjectSettingsRepository", _FakeProjRepo)
    monkeypatch.setattr(ss, "ProjectSettingsRepository", _FakeProjRepo)
    proj_doc = sm.ProjectSettingsDocument(revision=1, cache_models_vault_revision=2)
    proj_slots: dict[mr.CapabilitySlot, mr.CapabilityBinding | None] = {
        "embedding": b_chg,
        "rerank": None,
        "decisions": None,
        "llm": None,
    }
    lp: dict[str, tuple[str | None, bool]] = {"rerank": (None, True), "classifier": (None, False)}
    ep: dict[str, tuple[str | None, bool]] = {
        "embedding": ("sk-proj-emb-1", False),
        "llm": (None, False),
    }
    row = await br._commit_ns(
        fake_session,
        cast(ca.SessionSecretStore, vault),
        (lp, ep, (1, 2)),
        proj_slots,
        proj_doc,
        pid=_PID,
    )
    assert row.revision == 1
    assert vault.data[f"models.project.{_PID}.embedding.r1"] == "sk-proj-emb-1"
    assert slot_name in vault.tombstones
    assert f"cache.project.{_PID}.rerank.r2" in vault.tombstones

    # Non-session secret store must detect existing secrets and fail closed on commit.
    non_sess = _NonSessionVault({slot_name: "sk-non-session"})
    act_ns, _, _ = await br._plan_slot(fake_session, non_sess, "rerank", prev, chg_upd, False)
    assert act_ns == (None, True)
    with pytest.raises(ss.SettingsStorageUnavailable):
        await br._commit_ns(
            fake_session, non_sess, (lp, ep, (1, 2)), proj_slots, proj_doc, pid=_PID
        )
    with pytest.raises(ss.SettingsStorageUnavailable):
        await br._commit_ns(fake_session, None, (lp, ep, (1, 2)), proj_slots, proj_doc, pid=_PID)
    with pytest.raises(ValueError, match="legacy vault revision mismatch"):
        await br._commit_ns(
            fake_session,
            cast(ca.SessionSecretStore, vault),
            (lp, ep, (1, 1)),
            proj_slots,
            proj_doc,
            pid=_PID,
        )

    # _plan_all rejects private URLs when allow_private=False.
    priv_upd = mr.ProjectModelsOverrideUpdate.model_validate(
        {
            "expected_revision": 1,
            "rerank": {
                "enabled": True,
                "backend": "tei",
                "base_url": "http://127.0.0.1:8080",
            },
        }
    )
    empty_slots: dict[mr.CapabilitySlot, mr.CapabilityBinding | None] = {
        "embedding": None,
        "rerank": None,
        "decisions": None,
        "llm": None,
    }
    with pytest.raises(ValueError) as priv_exc:
        await br._plan_all(fake_session, vault, empty_slots, priv_upd, br._LPRJ, False, False)
    assert "cache endpoint" not in str(priv_exc.value).lower()

    noop_lp: dict[str, tuple[str | None, bool]] = {
        "rerank": (None, False),
        "classifier": (None, False),
    }
    noop_ep: dict[str, tuple[str | None, bool]] = {
        "embedding": (None, False),
        "llm": (None, False),
    }
    fail_cas = True
    with pytest.raises(ss.SettingsRevisionConflict):
        await br._commit_ns(
            fake_session,
            cast(ca.SessionSecretStore, vault),
            (noop_lp, noop_ep, (1, 1)),
            proj_slots,
            proj_doc,
            pid=_PID,
        )

    assert await br._prepare_plans(vault, noop_lp, noop_ep, prev_lrev=1, prev_erev=0, pid=_PID) == (
        None,
        None,
    )
    prep_l, prep_e = await br._prepare_plans(vault, lp, ep, prev_lrev=1, prev_erev=0, pid=_PID)
    assert prep_l is not None and (prep_l.prev_rev, prep_l.next_rev) == (1, 2)
    assert prep_e is not None and (prep_e.prev_rev, prep_e.next_rev) == (0, 1)
    sys_lp: dict[str, tuple[str | None, bool]] = {
        "qdrant": (None, False),
        "embedding": ("sk-e", False),
        "rerank": (None, False),
        "classifier": (None, False),
    }
    sys_ep: dict[str, tuple[str | None, bool]] = {"llm": ("sk-l", False)}
    s_l, s_e = await br._prepare_plans(vault, sys_lp, sys_ep, prev_lrev=0, prev_erev=0)
    assert s_l is not None and s_e is not None
