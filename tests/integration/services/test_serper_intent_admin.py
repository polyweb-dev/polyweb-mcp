"""Integration tests for Serper search-intent Design 3B vault CAS, routes, RBAC, and copy safety."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from polyweb.configuration.config import get_settings
from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.models.project_permissions import ProjectPermission
from polyweb.models.projects import (
    BuiltinRole,
    ExecutionSettings,
    ProjectCreate,
    ProjectMemberAdd,
)
from polyweb.models.serper_intent_admin import project_serper_intent_vault_slot
from polyweb.models.settings import (
    ProjectSettingsUpdate,
    SettingsCopyMode,
    SettingsCopyRequest,
)
from polyweb.models.users import UserPrincipal
from polyweb.persistence.audit import AuditRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.auth import current_principal
from polyweb.routers.serper_intent import register_serper_intent_routes
from polyweb.routers.settings import register_settings_routes
from polyweb.services.projects import ProjectService
from polyweb.services.settings import SettingsService
from polyweb.services.users import AuthService
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha
from tests.fixtures.auth import create_temp_user, temp_email, temp_principal


def _make_secret_store(repository: SQLiteRepository) -> EncryptedDbSecretStore:
    return EncryptedDbSecretStore(repository, SecretCodec(MasterKey(b"\x11" * 32)))


def _choice_json(choice: str = "scholar", confidence: float = 0.94) -> dict[str, Any]:
    return {
        "id": "gen-dec-probe",
        "model": "typesafe/jev-1.14-20261014",
        "provider": "TypeSafe",
        "answers": {
            "search_type": {
                "type": "choice",
                "choice": choice,
                "confidence": confidence,
            }
        },
    }


def _build_app(
    repository: SQLiteRepository,
    secret_store: EncryptedDbSecretStore,
    principal_box: list[UserPrincipal],
    *,
    allow_private: bool = True,
    probe_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    app = FastAPI()
    app.state.repository = repository
    app.state.auth_service = AuthService(get_settings(), repository=repository)
    app.state.secret_store = secret_store
    app.state.cache_allow_private_endpoints = allow_private
    if probe_client is not None:
        app.state.serper_intent_http_client = probe_client
    app.dependency_overrides[current_principal] = lambda: principal_box[0]
    register_serper_intent_routes(app)
    register_settings_routes(app)
    return app


async def _audit_actions(repository: SQLiteRepository, project_id: UUID) -> list[tuple[str, dict]]:
    async with repository.session() as session:
        rows = await AuditRepository(session).list_project_events(project_id=project_id)
    return [(row.action, row.detail) for row in rows]


@pytest.mark.asyncio
async def test_serper_intent_vault_cas_origin_tombstoning_and_audit(tmp_path: Path) -> None:
    """Design 3B vault CAS writes immutable slots, tombstones on origin change, and never leaks."""
    boot = await bootstrap_fresh_alpha(tmp_path / "serper-intent-cas.db")
    try:
        repo = boot.repository
        store = _make_secret_store(repo)
        admin = temp_principal(boot.admin_user)
        pid = boot.default_project.id
        app = _build_app(repo, store, [admin])

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = f"/api/v1/projects/{pid}/serper-intent"

            # 1. Initial GET shows defaults and no configured key.
            r0 = await client.get(f"{base}/config")
            assert r0.status_code == 200
            d0 = r0.json()
            assert d0["revision"] == 0
            assert d0["enabled"] is False
            assert d0["base_url"] is None
            assert d0["effective_base_url"] == "https://openrouter.ai"
            assert d0["api_key_configured"] is False
            assert d0["system_api_key_configured"] is False

            # 2. Save OpenRouter key + enable routing -> writes immutable slot r1.
            secret_v1 = "sk-or-v1-super-secret-alpha"
            r1 = await client.put(
                f"{base}/config",
                json={
                    "expected_revision": 0,
                    "enabled": True,
                    "base_url": "https://openrouter.ai",
                    "api_key": secret_v1,
                },
            )
            assert r1.status_code == 200
            assert secret_v1 not in r1.text
            d1 = r1.json()
            assert d1["revision"] == 1
            assert d1["enabled"] is True
            assert d1["api_key_configured"] is True
            assert await store.get(project_serper_intent_vault_slot(pid, 1)) == secret_v1

            # 3. Stale expected_revision fails 409 without mutating vault!
            r_stale = await client.put(
                f"{base}/config",
                json={"expected_revision": 0, "api_key": "sk-or-stale-should-not-write"},
            )
            assert r_stale.status_code == 409
            assert await store.get(project_serper_intent_vault_slot(pid, 1)) == secret_v1
            assert await store.get(project_serper_intent_vault_slot(pid, 2)) is None

            # 4. Origin change WITHOUT a new api_key -> atomically tombstones old (r1) & new (r2)!
            r2 = await client.put(
                f"{base}/config",
                json={
                    "expected_revision": 1,
                    "base_url": "http://localhost:8080",
                },
            )
            assert r2.status_code == 200
            d2 = r2.json()
            assert d2["revision"] == 2
            assert d2["base_url"] == "http://localhost:8080"
            assert d2["api_key_configured"] is False
            assert await store.get(project_serper_intent_vault_slot(pid, 1)) is None
            assert await store.get(project_serper_intent_vault_slot(pid, 2)) is None

            # 5. Setting a new key on localhost writes r3; clear_api_key=True tombstones r3 & r4.
            secret_v3 = "local-systemone-token-333"
            r3 = await client.put(
                f"{base}/config",
                json={"expected_revision": 2, "api_key": secret_v3},
            )
            assert r3.status_code == 200 and secret_v3 not in r3.text
            assert r3.json()["api_key_configured"] is True
            assert await store.get(project_serper_intent_vault_slot(pid, 3)) == secret_v3

            r4 = await client.put(
                f"{base}/config",
                json={"expected_revision": 3, "clear_api_key": True},
            )
            assert r4.status_code == 200
            assert r4.json()["api_key_configured"] is False
            assert await store.get(project_serper_intent_vault_slot(pid, 3)) is None
            assert await store.get(project_serper_intent_vault_slot(pid, 4)) is None

            # 6. 422 validation error NEVER echoes raw api_key!
            leak_key = "sk-or-422-must-not-echo-999"
            r_422 = await client.put(
                f"{base}/config",
                json={
                    "expected_revision": 4,
                    "min_confidence": 99.0,
                    "api_key": leak_key,
                },
            )
            assert r_422.status_code == 422
            assert leak_key not in r_422.text

        # Verify audit trail recorded secret mutations with zero secret leakage.
        actions = await _audit_actions(repo, pid)
        action_names = [name for name, _ in actions]
        assert "serper_intent.secret.set" in action_names
        assert "serper_intent.secret.tombstone" in action_names
        assert "serper_intent.secret.clear" in action_names
        serialized_audit = json.dumps(actions)
        assert secret_v1 not in serialized_audit
        assert secret_v3 not in serialized_audit
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_serper_intent_rbac_and_same_origin_probe_guard(tmp_path: Path) -> None:
    """RBAC enforces CREDENTIALS_MANAGE_PRIVATE for secret writes and same-origin probes."""
    boot = await bootstrap_fresh_alpha(tmp_path / "serper-intent-rbac.db")
    try:
        repo = boot.repository
        store = _make_secret_store(repo)
        admin = temp_principal(boot.admin_user)
        pid = boot.default_project.id

        # Create a member with SETTINGS_READ + SETTINGS_WRITE, but NO CREDENTIALS_MANAGE_PRIVATE.
        editor_row = await create_temp_user(repo, temp_email("settings-editor"))
        editor = temp_principal(editor_row)
        await ProjectService(repo).add_member(
            admin,
            pid,
            ProjectMemberAdd(
                user_id=editor_row.id,
                initial_role=BuiltinRole.PROJECT_MEMBER,
                permissions=int(ProjectPermission.SETTINGS_WRITE),
            ),
        )
        # Create a read-only project member.
        reader_row = await create_temp_user(repo, temp_email("settings-reader"))
        reader = temp_principal(reader_row)
        await ProjectService(repo).add_member(
            admin,
            pid,
            ProjectMemberAdd(user_id=reader_row.id, initial_role=BuiltinRole.PROJECT_MEMBER),
        )

        captured_probes: list[httpx.Request] = []

        def probe_handler(request: httpx.Request) -> httpx.Response:
            captured_probes.append(request)
            return httpx.Response(200, json=_choice_json("scholar", 0.96))

        principal_box = [admin]
        async with httpx.AsyncClient(transport=httpx.MockTransport(probe_handler)) as probe_client:
            app = _build_app(repo, store, principal_box, probe_client=probe_client)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                base = f"/api/v1/projects/{pid}/serper-intent"

                # Admin stores an OpenRouter key.
                saved_secret = "sk-or-saved-same-origin-777"
                r_set = await client.put(
                    f"{base}/config",
                    json={
                        "expected_revision": 0,
                        "enabled": True,
                        "base_url": "https://openrouter.ai",
                        "api_key": saved_secret,
                    },
                )
                assert r_set.status_code == 200

                # Read-only member can GET, gets 403 on PUT and test-connection.
                principal_box[0] = reader
                assert (await client.get(f"{base}/config")).status_code == 200
                assert (
                    await client.put(
                        f"{base}/config", json={"expected_revision": 1, "enabled": False}
                    )
                ).status_code == 403
                assert (await client.post(f"{base}/test-connection", json={})).status_code == 403

                # Settings editor (SETTINGS_WRITE only, NO CREDENTIALS_MANAGE_PRIVATE):
                principal_box[0] = editor
                # Can update non-secret field (same origin).
                r_ed = await client.put(
                    f"{base}/config",
                    json={"expected_revision": 1, "timeout_ms": 1100},
                )
                assert r_ed.status_code == 200 and r_ed.json()["api_key_configured"] is True

                # Blocked (403) from setting api_key, clearing api_key, or passing inline probe key!
                assert (
                    await client.put(
                        f"{base}/config",
                        json={"expected_revision": 2, "api_key": "sk-forbidden"},
                    )
                ).status_code == 403
                assert (
                    await client.put(
                        f"{base}/config",
                        json={"expected_revision": 2, "clear_api_key": True},
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        f"{base}/test-connection",
                        json={"api_key": "sk-inline-forbidden"},
                    )
                ).status_code == 403

                # Same-origin probe (no inline key) sends saved OpenRouter vault secret!
                r_probe_same = await client.post(f"{base}/test-connection", json={})
                assert r_probe_same.status_code == 200
                p_same = r_probe_same.json()
                assert p_same["ok"] is True
                assert p_same["selected_search_type"] == "scholar"
                assert p_same["confidence"] == 0.96
                assert saved_secret not in r_probe_same.text
                assert str(captured_probes[-1].url) == "https://openrouter.ai/api/alpha/decisions"
                assert captured_probes[-1].headers["authorization"] == f"Bearer {saved_secret}"

                # Cross-origin probe (keyless local SystemOne) NEVER sends the saved OpenRouter key!
                r_probe_local = await client.post(
                    f"{base}/test-connection",
                    json={"base_url": "http://localhost:8080/decisions"},
                )
                assert r_probe_local.status_code == 200
                assert r_probe_local.json()["ok"] is True
                assert str(captured_probes[-1].url) == "http://localhost:8080/decisions"
                assert "authorization" not in captured_probes[-1].headers

                # Admin can pass inline api_key to test a new endpoint before saving.
                principal_box[0] = admin
                inline_secret = "sk-inline-allowed-888"
                r_probe_inline = await client.post(
                    f"{base}/test-connection",
                    json={"base_url": "http://localhost:9090", "api_key": inline_secret},
                )
                assert r_probe_inline.status_code == 200
                assert inline_secret not in r_probe_inline.text
                assert captured_probes[-1].headers["authorization"] == f"Bearer {inline_secret}"
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_serper_intent_ssrf_guard_and_settings_copy_safety(tmp_path: Path) -> None:
    """SSRF blocks private URLs when disabled; copy never copies keys and tombstones target."""
    boot = await bootstrap_fresh_alpha(tmp_path / "serper-intent-copy.db")
    try:
        repo = boot.repository
        store = _make_secret_store(repo)
        admin = temp_principal(boot.admin_user)
        proj_a = boot.default_project.id
        proj_b = (
            await ProjectService(repo).create_project(
                admin,
                ProjectCreate(
                    name="Target Project B",
                    slug="target-project-b",
                    initial_admin_user_id=admin.id,
                ),
            )
        ).id

        # 1. Verify SSRF guard rejects loopback when allow_private_endpoints=False.
        strict_app = _build_app(repo, store, [admin], allow_private=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=strict_app), base_url="http://test"
        ) as client:
            r_put = await client.put(
                f"/api/v1/projects/{proj_a}/serper-intent/config",
                json={"expected_revision": 0, "base_url": "http://127.0.0.1:8080"},
            )
            assert r_put.status_code == 422
            r_test = await client.post(
                f"/api/v1/projects/{proj_a}/serper-intent/test-connection",
                json={"base_url": "http://127.0.0.1:8080"},
            )
            assert r_test.status_code == 200 and r_test.json()["ok"] is False
            # Generic settings routes must also enforce allow_private_endpoints=False.
            r_proj_settings = await client.put(
                f"/api/v1/projects/{proj_a}/settings",
                json={
                    "expected_revision": 0,
                    "execution": {"serper_intent_base_url": "http://127.0.0.1:8080"},
                },
            )
            assert r_proj_settings.status_code == 400
            r_sys_settings = await client.put(
                "/api/v1/system/settings",
                json={
                    "expected_revision": 0,
                    "execution": {"serper_intent_base_url": "http://127.0.0.1:8080"},
                },
            )
            assert r_sys_settings.status_code == 400

        # 2. Configure Project A with custom URL + key, and Project B with OpenRouter + key.
        dev_app = _build_app(repo, store, [admin], allow_private=True)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dev_app), base_url="http://test"
        ) as client:
            assert (
                await client.put(
                    f"/api/v1/projects/{proj_a}/serper-intent/config",
                    json={
                        "expected_revision": 0,
                        "enabled": True,
                        "base_url": "http://localhost:8080",
                        "api_key": "sk-proj-a-secret",
                    },
                )
            ).status_code == 200
            assert (
                await client.put(
                    f"/api/v1/projects/{proj_b}/serper-intent/config",
                    json={
                        "expected_revision": 0,
                        "enabled": True,
                        "base_url": "https://openrouter.ai",
                        "api_key": "sk-proj-b-secret",
                    },
                )
            ).status_code == 200

            # 3. Copy settings from Project A -> Project B:
            #    - Project A's vault key MUST NEVER be copied to Project B.
            #    - Because Project B's effective origin changed (openrouter.ai -> localhost:8080),
            #      Project B's own vault slot (r1) MUST be atomically tombstoned!
            settings_svc = SettingsService(repo, secret_store=store)
            copy_res = await settings_svc.apply_copy(
                admin,
                proj_b,
                SettingsCopyRequest(
                    source_project_id=proj_a,
                    expected_source_revision=1,
                    expected_target_revision=1,
                    expected_system_revision=0,
                    mode=SettingsCopyMode.OVERRIDES_ONLY,
                ),
            )
            assert copy_res.target.effective_settings["execution.serper_intent_base_url"] == (
                "http://localhost:8080"
            )
            assert (
                await store.get(project_serper_intent_vault_slot(proj_a, 1)) == "sk-proj-a-secret"
            )
            assert await store.get(project_serper_intent_vault_slot(proj_b, 1)) is None
            assert await store.get(project_serper_intent_vault_slot(proj_b, 2)) is None

            r_b_after = await client.get(f"/api/v1/projects/{proj_b}/serper-intent/config")
            assert r_b_after.status_code == 200
            assert r_b_after.json()["api_key_configured"] is False

            # 4. Generic PUT /settings changing Project A's origin ALSO tombstones Project A's slot!
            await settings_svc.update_project_settings(
                admin,
                proj_a,
                ProjectSettingsUpdate(
                    expected_revision=1,
                    execution=ExecutionSettings(serper_intent_base_url="https://openrouter.ai"),
                ),
            )
            assert await store.get(project_serper_intent_vault_slot(proj_a, 1)) is None
            assert await store.get(project_serper_intent_vault_slot(proj_a, 2)) is None
            r_a_after = await client.get(f"/api/v1/projects/{proj_a}/serper-intent/config")
            assert r_a_after.status_code == 200
            assert r_a_after.json()["api_key_configured"] is False
    finally:
        await boot.repository.close()
