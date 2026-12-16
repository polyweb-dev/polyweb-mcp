"""Integration tests for project-level reranker/SystemOne overrides, CAS vault, and probes."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, SecretSlotConflict
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models.project_permissions import ProjectPermission
from polyweb.models.projects import (
    BuiltinRole,
    ExecutionSettings,
    ProjectCacheModelOverrides,
    ProjectCreate,
    ProjectMemberAdd,
)
from polyweb.models.settings import (
    ProjectSettingsUpdate,
    SettingsCopyRequest,
    SystemCacheDefaults,
)
from polyweb.persistence.cache.protocols import ExactDocumentCacheStore
from polyweb.routers.auth import current_principal
from polyweb.routers.cache import register_cache_routes
from polyweb.services import cache_admin, cache_semantic
from polyweb.services.cache_service import CacheService
from polyweb.services.projects import ProjectService
from polyweb.services.settings import (
    SettingsService,
    project_cache_policy_in_session,
)
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha
from tests.fixtures.auth import create_temp_user, temp_email, temp_principal


def _test_vault(repository: Any) -> EncryptedDbSecretStore:
    return EncryptedDbSecretStore(repository, SecretCodec(MasterKey(b"p" * 32)))


class _FakeAuxSemantic:
    def __init__(self) -> None:
        self.invalidations = 0

    async def invalidate_aux_runtimes(self) -> None:
        self.invalidations += 1


class _FakeCacheService(CacheService):
    def __init__(self) -> None:
        self._aux = _FakeAuxSemantic()
        self._semantic = cast(Any, self._aux)


def _make_app(
    repository: Any,
    vault: EncryptedDbSecretStore,
    principal_box: list[Any],
    *,
    allow_private: bool = True,
    http_client: httpx.AsyncClient | None = None,
    cache_service: CacheService | None = None,
) -> FastAPI:
    app = FastAPI()
    app.state.repository = repository
    app.state.secret_store = vault
    app.state.cache_allow_private_endpoints = allow_private
    app.state.cache_http_client = http_client
    if cache_service is not None:
        app.state.cache = cache_service
    app.dependency_overrides[current_principal] = lambda: principal_box[0]
    register_cache_routes(app)
    return app


@pytest.mark.asyncio
async def test_project_cache_models_cas_rbac_tombstoning_probes_and_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "project-cache-models.db")
    vault = _test_vault(boot.repository)
    admin = temp_principal(boot.admin_user)
    pid = boot.default_project.id

    # Create a developer with SETTINGS_WRITE (NO CREDENTIALS_MANAGE_PRIVATE), a read-only member,
    # an outsider, and a second project for settings.copy isolation.
    dev_user = await create_temp_user(boot.repository, temp_email("dev"))
    ro_user = await create_temp_user(boot.repository, temp_email("ro"))
    outsider_user = await create_temp_user(boot.repository, temp_email("out"))
    dev, ro, outsider = (
        temp_principal(dev_user),
        temp_principal(ro_user),
        temp_principal(outsider_user),
    )

    proj_svc = ProjectService(boot.repository)
    await proj_svc.add_member(
        admin,
        pid,
        ProjectMemberAdd(
            user_id=dev_user.id,
            initial_role=BuiltinRole.PROJECT_MEMBER,
            permissions=int(ProjectPermission.SETTINGS_WRITE),
        ),
    )
    await proj_svc.add_member(
        admin,
        pid,
        ProjectMemberAdd(user_id=ro_user.id, initial_role=BuiltinRole.PROJECT_MEMBER),
    )
    proj_b = await proj_svc.create_project(admin, ProjectCreate(name="Target Copy Project"))

    # Configure system reranker + classifier + secrets to prove project overrides NEVER get them.
    sys_cfg = await cache_admin.get_system_cache_config(boot.repository, vault, admin)
    await cache_admin.update_system_cache_config(
        boot.repository,
        vault,
        admin,
        ca.CacheSystemConfigUpdate(
            expected_revision=sys_cfg.revision,
            config=SystemCacheDefaults(
                rerank_backend=cm.RerankBackendKind.OPENAI_COMPAT,
                rerank_base_url="https://sys-rr.example/v1",
                rerank_model="sys-rr-model",
                classifier_backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
                classifier_base_url="https://sys-clf.example",
                classifier_model="typesafe/jev-1.14",
            ),
            rerank_api_key=SecretStr("sk-system-rerank-only"),
            classifier_api_key=SecretStr("sk-system-clf-only"),
        ),
        allow_private_endpoints=False,
    )

    probe_calls: list[tuple[str, str | None]] = []

    def probe_handler(req: httpx.Request) -> httpx.Response:
        probe_calls.append((str(req.url), req.headers.get("authorization")))
        if req.url.path.endswith("/rerank"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 0, "relevance_score": 0.99},
                        {"index": 1, "relevance_score": 0.05},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "typesafe/jev-1.14",
                "answers": {
                    "volatility": {"type": "choice", "choice": "evergreen", "confidence": 0.92},
                    "cacheable": {"type": "noul", "noul": 0.95},
                    "sub_category": {"type": "choice", "choice": "documentation"},
                },
            },
        )

    fake_cache = _FakeCacheService()
    principal_box: list[Any] = [admin]
    async with httpx.AsyncClient(transport=httpx.MockTransport(probe_handler)) as probe_hc:
        app = _make_app(
            boot.repository,
            vault,
            principal_box,
            allow_private=False,
            http_client=probe_hc,
            cache_service=fake_cache,
        )
        base = f"/api/v1/projects/{pid}/cache/models"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as cli:
            # 1. Outsider gets 404; read-only member gets 200 on GET, 403 on PUT & probe.
            principal_box[0] = outsider
            assert (await cli.get(base)).status_code == 404

            principal_box[0] = ro
            r_get = await cli.get(base)
            assert r_get.status_code == 200 and r_get.json()["revision"] == 0
            assert r_get.json()["system_defaults"]["rerank_backend"] == "openai_compat"
            assert (
                await cli.put(base, json={"expected_revision": 0, "config": {}})
            ).status_code == 403
            assert (
                await cli.post(f"{base}/test-connection", json={"target": "rerank"})
            ).status_code == 403

            # 2. Hard enterprise rule: embedding_* fields/keys rejected 422 & scrubbed.
            principal_box[0] = admin
            r_emb = await cli.put(
                base,
                json={
                    "expected_revision": 0,
                    "config": {"embedding_backend": "tei"},
                    "embedding_api_key": "sk-never-leak-emb",
                },
            )
            assert r_emb.status_code == 422 and "sk-never-leak-emb" not in r_emb.text
            r_sc = await cli.put(
                base,
                json={
                    "expected_revision": 0,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-a.example/v1",
                    },
                    "rerank_api_key": "sk-never-leak-sc",
                    "clear_rerank_api_key": True,
                },
            )
            assert r_sc.status_code == 422 and "sk-never-leak-sc" not in r_sc.text
            r_priv = await cli.put(
                base,
                json={
                    "expected_revision": 0,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "http://127.0.0.1:8080/v1",
                    },
                    "rerank_api_key": "sk-never-leak-priv",
                },
            )
            assert r_priv.status_code == 422 and "sk-never-leak-priv" not in r_priv.text
            r_no_ep = await cli.put(
                base,
                json={
                    "expected_revision": 0,
                    "config": {},
                    "rerank_api_key": "sk-never-leak-no-ep",
                },
            )
            assert r_no_ep.status_code == 422 and "sk-never-leak-no-ep" not in r_no_ep.text
            r_emb_prb = await cli.post(
                f"{base}/test-connection",
                json={"target": "embedding", "embedding_api_key": "sk-never-leak-emb-prb"},
            )
            assert r_emb_prb.status_code == 422 and "sk-never-leak-emb-prb" not in r_emb_prb.text

            # 3. Unmodified inherit probe uses system URL & system vault secret; partial
            #    URL/model overrides without a project backend NEVER read or send system secrets!
            r_prb_sys = await cli.post(f"{base}/test-connection", json={"target": "rerank"})
            assert r_prb_sys.status_code == 200 and r_prb_sys.json()["ok"] is True
            assert probe_calls[-1] == (
                "https://sys-rr.example/v1/rerank",
                "Bearer sk-system-rerank-only",
            )
            r_prb_sys_clf = await cli.post(f"{base}/test-connection", json={"target": "classifier"})
            assert r_prb_sys_clf.status_code == 200 and r_prb_sys_clf.json()["ok"] is True
            assert probe_calls[-1] == (
                "https://sys-clf.example/api/alpha/decisions",
                "Bearer sk-system-clf-only",
            )
            principal_box[0] = dev
            calls_before = len(probe_calls)
            r_dev_redir = await cli.post(
                f"{base}/test-connection",
                json={"target": "rerank", "rerank_base_url": "https://sys-rr.example/attacker"},
            )
            assert r_dev_redir.status_code == 200 and r_dev_redir.json()["ok"] is False
            r_dev_mdl = await cli.post(
                f"{base}/test-connection",
                json={"target": "classifier", "classifier_model": "openai/expensive-arbitrary"},
            )
            assert r_dev_mdl.status_code == 200 and r_dev_mdl.json()["ok"] is False
            assert len(probe_calls) == calls_before
            # Draft override probe while inheriting is allowed and NEVER sends system secret.
            r_dev_draft = await cli.post(
                f"{base}/test-connection",
                json={
                    "target": "rerank",
                    "rerank_backend": "openai_compat",
                    "rerank_base_url": "https://draft-rr.example/v1",
                },
            )
            assert r_dev_draft.status_code == 200 and r_dev_draft.json()["ok"] is True
            assert probe_calls[-1] == ("https://draft-rr.example/v1/rerank", None)

            # 4. Developer (SETTINGS_WRITE) can edit/probe without keys, denied 403 on secrets.
            principal_box[0] = dev
            r_dev_sec = await cli.put(
                base,
                json={
                    "expected_revision": 0,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-a.example/v1",
                    },
                    "rerank_api_key": "sk-dev-denied",
                },
            )
            assert r_dev_sec.status_code == 403
            r_dev_prb_sec = await cli.post(
                f"{base}/test-connection",
                json={"target": "rerank", "rerank_api_key": "sk-dev-denied"},
            )
            assert r_dev_prb_sec.status_code == 403
            r_dev_ok = await cli.put(
                base,
                json={
                    "expected_revision": 0,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-a.example/v1",
                        "rerank_model": "bge-rerank-proj",
                    },
                },
            )
            assert r_dev_ok.status_code == 200 and r_dev_ok.json()["revision"] == 1
            assert r_dev_ok.json()["secrets"]["rerank_configured"] is False

            # Probe with project override active NEVER sends system secret!
            r_prb_ov = await cli.post(f"{base}/test-connection", json={"target": "rerank"})
            assert r_prb_ov.status_code == 200 and r_prb_ov.json()["ok"] is True
            assert probe_calls[-1] == ("https://proj-a.example/v1/rerank", None)

            # 5. Project Admin sets rerank secret (rev 1 -> 2, vault_rev 0 -> 1).
            principal_box[0] = admin
            r_adm_rr = await cli.put(
                base,
                json={
                    "expected_revision": 1,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-a.example/v1",
                        "rerank_model": "bge-rerank-proj",
                    },
                    "rerank_api_key": "sk-proj-rr-v1",
                },
            )
            assert r_adm_rr.status_code == 200 and r_adm_rr.json()["revision"] == 2
            assert r_adm_rr.json()["secrets"] == {
                "rerank_configured": True,
                "classifier_configured": False,
            }
            assert await vault.get(f"cache.project.{pid}.rerank.r1") == "sk-proj-rr-v1"

            # SETTINGS_WRITE-only dev CANNOT implicitly tombstone stored keys via origin change,
            # reset-to-inherit, or disable (enforced inside BEGIN IMMEDIATE!).
            principal_box[0] = dev
            for bad_cfg in (
                {"rerank_backend": "openai_compat", "rerank_base_url": "https://other.example/v1"},
                {},
                {"rerank_backend": "none"},
            ):
                r_dev_tomb = await cli.put(base, json={"expected_revision": 2, "config": bad_cfg})
                assert r_dev_tomb.status_code == 403
            assert await vault.get(f"cache.project.{pid}.rerank.r1") == "sk-proj-rr-v1"
            assert await vault.get(f"cache.project.{pid}.rerank.r2") is None
            principal_box[0] = admin

            # Stale expected_revision -> 409 conflict with ZERO vault mutation!
            r_409 = await cli.put(
                base,
                json={
                    "expected_revision": 1,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-a.example/v1",
                    },
                    "rerank_api_key": "sk-stale-never-written",
                },
            )
            assert r_409.status_code == 409
            assert await vault.get(f"cache.project.{pid}.rerank.r2") is None

            # 6. Slot carry-forward: adding classifier secret copies untouched rerank r1 -> r2.
            r_clf = await cli.put(
                base,
                json={
                    "expected_revision": 2,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-a.example/v1",
                        "rerank_model": "bge-rerank-proj",
                        "classifier_backend": "systemone_http",
                        "classifier_base_url": "https://clf-a.example",
                    },
                    "classifier_api_key": "sk-proj-clf-v1",
                },
            )
            assert r_clf.status_code == 200 and r_clf.json()["revision"] == 3
            assert r_clf.json()["secrets"] == {
                "rerank_configured": True,
                "classifier_configured": True,
            }
            assert await vault.get(f"cache.project.{pid}.rerank.r2") == "sk-proj-rr-v1"
            assert await vault.get(f"cache.project.{pid}.classifier.r2") == "sk-proj-clf-v1"

            # 7. Probe SSRF guard checks allow_private_endpoints BEFORE reading vault!
            vault_reads: list[str] = []
            orig_get = vault.get

            async def _spy_get(name: str) -> str | None:
                vault_reads.append(name)
                return await orig_get(name)

            with monkeypatch.context() as mp:
                mp.setattr(vault, "get", _spy_get)
                r_ssrf = await cli.post(
                    f"{base}/test-connection",
                    json={"target": "rerank", "rerank_base_url": "http://127.0.0.1:9999"},
                )
                assert r_ssrf.status_code == 200 and r_ssrf.json()["ok"] is False
                assert vault_reads == []

                # Same-origin probe DOES read project vault slot; different origin sends None.
                r_same = await cli.post(f"{base}/test-connection", json={"target": "rerank"})
                assert r_same.status_code == 200 and r_same.json()["ok"] is True
                assert probe_calls[-1] == (
                    "https://proj-a.example/v1/rerank",
                    "Bearer sk-proj-rr-v1",
                )
                r_diff = await cli.post(
                    f"{base}/test-connection",
                    json={"target": "rerank", "rerank_base_url": "https://evil.example/v1"},
                )
                assert r_diff.status_code == 200 and probe_calls[-1] == (
                    "https://evil.example/v1/rerank",
                    None,
                )
                r_clf_prb = await cli.post(f"{base}/test-connection", json={"target": "classifier"})
                assert r_clf_prb.status_code == 200 and r_clf_prb.json()["ok"] is True
                assert probe_calls[-1] == (
                    "https://clf-a.example/api/alpha/decisions",
                    "Bearer sk-proj-clf-v1",
                )

            # 8. Generic settings update & settings.copy preserve cache_models, never copy keys.
            settings_svc = SettingsService(boot.repository)
            await settings_svc.update_project_settings(
                admin,
                pid,
                ProjectSettingsUpdate(
                    expected_revision=3, execution=ExecutionSettings(cache_ttl_seconds=120)
                ),
            )
            after_generic = await cli.get(base)
            assert after_generic.json()["revision"] == 4
            assert after_generic.json()["config"]["rerank_model"] == "bge-rerank-proj"
            assert after_generic.json()["secrets"]["rerank_configured"] is True

            sys_now = await settings_svc.get_system_settings(admin)
            await settings_svc.apply_copy(
                admin,
                proj_b.id,
                SettingsCopyRequest(
                    source_project_id=pid,
                    expected_source_revision=4,
                    expected_target_revision=0,
                    expected_system_revision=sys_now.revision,
                ),
            )
            target_models = await cache_admin.get_project_cache_models(
                boot.repository, vault, admin, proj_b.id
            )
            assert target_models.config.rerank_backend is None
            assert target_models.secrets.rerank_configured is False
            assert await vault.get(f"cache.project.{proj_b.id}.rerank.r0") is None

            # 9. Verify runtime policy resolution attaches project vault slot & never system slot.
            async with boot.repository.session() as session:
                ctx_a = await settings_svc._require_context(session, admin, pid)
                pol_a = await project_cache_policy_in_session(session, ctx_a)
                ctx_b = await settings_svc._require_context(session, admin, proj_b.id)
                pol_b = await project_cache_policy_in_session(session, ctx_b)
            assert pol_a.rerank_base_url == "https://proj-a.example/v1"
            assert pol_a.rerank_vault_slot == f"cache.project.{pid}.rerank.r2"
            assert pol_a.classifier_vault_slot == f"cache.project.{pid}.classifier.r2"
            assert pol_b.rerank_base_url == "https://sys-rr.example/v1"
            assert pol_b.rerank_vault_slot is None

            # SETTINGS_WRITE-only dev CAN make same-origin non-secret edits (e.g. model ID)
            # without touching stored vault keys (rev 4 -> 5, vault_rev unchanged at r2).
            principal_box[0] = dev
            r_dev_same = await cli.put(
                base,
                json={
                    "expected_revision": 4,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-a.example/v1",
                        "rerank_model": "bge-rerank-proj-v2",
                        "classifier_backend": "systemone_http",
                        "classifier_base_url": "https://clf-a.example",
                    },
                },
            )
            assert r_dev_same.status_code == 200 and r_dev_same.json()["revision"] == 5
            assert r_dev_same.json()["secrets"] == {
                "rerank_configured": True,
                "classifier_configured": True,
            }
            assert await vault.get(f"cache.project.{pid}.rerank.r2") == "sk-proj-rr-v1"
            principal_box[0] = admin

            # 10. Origin-change tombstoning (changing rerank URL without new key tombstones r2 & r3,
            #     while carrying classifier r2 -> r3!).
            r_tomb = await cli.put(
                base,
                json={
                    "expected_revision": 5,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-b.example/v1",
                        "classifier_backend": "systemone_http",
                        "classifier_base_url": "https://clf-a.example",
                    },
                },
            )
            assert r_tomb.status_code == 200 and r_tomb.json()["revision"] == 6
            assert r_tomb.json()["secrets"] == {
                "rerank_configured": False,
                "classifier_configured": True,
            }
            assert await vault.get(f"cache.project.{pid}.rerank.r2") is None
            assert await vault.get(f"cache.project.{pid}.rerank.r3") is None
            assert await vault.get(f"cache.project.{pid}.classifier.r3") == "sk-proj-clf-v1"
            assert fake_cache._aux.invalidations >= 5

            # Explicit clear_classifier_api_key tombstones classifier while keeping config,
            # then resetting back to inherit succeeds cleanly.
            r_clr_clf = await cli.put(
                base,
                json={
                    "expected_revision": 6,
                    "config": {
                        "rerank_backend": "openai_compat",
                        "rerank_base_url": "https://proj-b.example/v1",
                        "classifier_backend": "systemone_http",
                        "classifier_base_url": "https://clf-a.example",
                    },
                    "clear_classifier_api_key": True,
                },
            )
            assert r_clr_clf.status_code == 200 and r_clr_clf.json()["secrets"] == {
                "rerank_configured": False,
                "classifier_configured": False,
            }
            assert await vault.get(f"cache.project.{pid}.classifier.r3") is None
            assert await vault.get(f"cache.project.{pid}.classifier.r4") is None

            r_inh = await cli.put(base, json={"expected_revision": 7, "config": {}})
            assert r_inh.status_code == 200 and r_inh.json()["revision"] == 8

            # SecretSlotConflict inside vault write maps cleanly to 409 conflict.
            with monkeypatch.context() as mp:

                async def _boom(*_a: object, **_kw: object) -> None:
                    raise SecretSlotConflict("slot race")

                mp.setattr(vault, "create_slot_in_session", _boom)
                r_race = await cli.put(
                    base,
                    json={
                        "expected_revision": 8,
                        "config": {
                            "rerank_backend": "openai_compat",
                            "rerank_base_url": "https://proj-b.example/v1",
                        },
                        "rerank_api_key": "sk-race-test",
                    },
                )
                assert r_race.status_code == 409

            # Helper validation parity checks.
            with pytest.raises(ValueError, match="invalid project cache vault slot"):
                cache_admin.project_vault_slot_name(pid, "embedding", 0)
            for bad_rev in (cast(int, 1.5), True, -1):
                with pytest.raises(ValueError, match="invalid project cache vault slot"):
                    cache_admin.project_vault_slot_name(pid, "rerank", bad_rev)
            with pytest.raises(ValueError, match="invalid project cache vault slot"):
                cache_admin.project_slot_url(ProjectCacheModelOverrides(), "embedding")

            # 11. Archived project rejects updates with 409.
            await proj_svc.archive_project(admin, proj_b.id)
            r_arch = await cli.put(
                f"/api/v1/projects/{proj_b.id}/cache/models",
                json={"expected_revision": 1, "config": {}},
            )
            assert r_arch.status_code == 409

    # Confirm SemanticCacheEngine serves pol_a & pol_b without rebuilding _core_runtime!
    sem = cache_semantic.SemanticCacheEngine(
        cast(ExactDocumentCacheStore, boot.repository), secret_store=vault
    )
    try:
        async with sem._runtime_lease(pol_a) as la:
            assert la is not None
            core_a = la.core
            async with sem._runtime_lease(pol_b) as lb:
                assert lb is not None and lb.core is core_a and lb.aux is not la.aux
        await sem.invalidate_aux_runtimes()
        assert sem._aux_runtimes == {}
        async with sem._runtime_lease(pol_a) as la2:
            assert la2 is not None and la2.core is core_a
    finally:
        await sem.aclose()
        await boot.repository.close()
