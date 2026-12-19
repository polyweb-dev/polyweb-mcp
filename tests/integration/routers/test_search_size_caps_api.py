"""POST /search applies the size caps at the boundary (POLYWEBMCP-84).

The Firecrawl case: five oversized markdown results (293k chars in the
probe) reached the client whole. Real SQLite and app composition; only the
provider adapter is a fake.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from polyweb.models.contracts import SearchRequest, SearchResponse, SearchResult
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.monitoring import clear_quota_poll_cache
from polyweb.services.provider_runtime import clear_config_cache
from tests.fixtures.execution import (
    install_adapter_map,
    seed_member_project,
    seed_provider_bindings,
)
from tests.integration.routers.test_api import (
    _authed_headers,
    _drain_background_tasks,
    _execution_store,
    _QuotaAdapter,
)

_PAGE = 60_000


class _MarkdownAdapter(_QuotaAdapter):
    """Returns five results of 60k characters each, like Firecrawl markdown."""

    async def search(self, request: SearchRequest) -> SearchResponse:
        self.search_calls += 1
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=[
                SearchResult(title=f"page {n}", url=f"https://example.com/{n}", snippet="m" * _PAGE)
                for n in range(5)
            ],
            total_results=5,
        )


def _text_chars(body: dict[str, Any]) -> list[int]:
    return [len(item["snippet"]) for item in body["results"]]


async def test_search_caps_apply_at_the_rest_boundary(
    tmp_path: Path, auth_secret: str, monkeypatch: Any
) -> None:
    clear_config_cache()
    clear_quota_poll_cache()
    repository = await SQLiteRepository.open(tmp_path / "caps.db")
    store = _execution_store(repository)
    try:
        adapter = _MarkdownAdapter("firecrawl")
        secrets: dict[str, str] = {}
        install_adapter_map(monkeypatch, [adapter], secrets=secrets)
        app = create_app([adapter], repository=repository, secret_store=store)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                headers = await _authed_headers(client, "caps")
                project = await seed_member_project(repository, headers)
                await seed_provider_bindings(
                    repository,
                    project_id=project.project_id,
                    actor_id=project.actor_id,
                    store=store,
                    providers=("firecrawl",),
                    secrets=secrets,
                )
                pid = str(project.project_id)

                capped = await client.post(
                    "/search",
                    json={
                        "project_id": pid,
                        "query": "big pages",
                        "max_chars_per_result": 4_000,
                        "max_chars_total": 10_000,
                    },
                    headers=headers,
                )
                assert capped.status_code == 200
                body = capped.json()
                assert body["truncated"] is True
                assert _text_chars(body) == [4_000, 4_000, 2_000, 0, 0]
                assert [item["title"] for item in body["results"]] == [
                    f"page {n}" for n in range(5)
                ]

                # No request caps: the server ceiling (200k by default) still holds.
                ceiling = await client.post(
                    "/search",
                    json={"project_id": pid, "query": "big pages, no caps"},
                    headers=headers,
                )
                assert ceiling.status_code == 200
                assert sum(_text_chars(ceiling.json())) == 200_000
                assert ceiling.json()["truncated"] is True

                invalid = await client.post(
                    "/search",
                    json={"project_id": pid, "query": "zero", "max_chars_total": 0},
                    headers=headers,
                )
                assert invalid.status_code == 422
                await _drain_background_tasks()
    finally:
        await _drain_background_tasks()
        clear_config_cache()
        clear_quota_poll_cache()
        await repository.close()


async def test_caps_do_not_narrow_what_a_later_caller_reads_from_cache(
    tmp_path: Path, auth_secret: str, monkeypatch: Any
) -> None:
    """A tight cap must not shrink the cached entry a wider caller later reads.

    This is the invariant the module docstring promises: capping runs after the
    cache, so the cache keeps whole results and each caller gets the size it
    asked for. If capping ever moved in front of the cache, the second call
    here would be served the first call's 1k truncation.
    """

    clear_config_cache()
    clear_quota_poll_cache()
    repository = await SQLiteRepository.open(tmp_path / "caps-cache.db")
    store = _execution_store(repository)
    try:
        adapter = _MarkdownAdapter("firecrawl")
        secrets: dict[str, str] = {}
        install_adapter_map(monkeypatch, [adapter], secrets=secrets)
        app = create_app([adapter], repository=repository, secret_store=store)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                headers = await _authed_headers(client, "caps-cache")
                project = await seed_member_project(repository, headers)
                await seed_provider_bindings(
                    repository,
                    project_id=project.project_id,
                    actor_id=project.actor_id,
                    store=store,
                    providers=("firecrawl",),
                    secrets=secrets,
                )
                pid = str(project.project_id)
                payload = {"project_id": pid, "query": "cached pages"}

                tight = await client.post(
                    "/search", json={**payload, "max_chars_total": 1_000}, headers=headers
                )
                assert tight.status_code == 200
                assert tight.json()["truncated"] is True
                assert sum(_text_chars(tight.json())) == 1_000

                wide = await client.post(
                    "/search", json={**payload, "max_chars_total": 150_000}, headers=headers
                )
                assert wide.status_code == 200
                assert wide.json().get("cache", {}).get("cached") is True
                assert adapter.search_calls == 1
                assert sum(_text_chars(wide.json())) == 150_000
                await _drain_background_tasks()
    finally:
        await _drain_background_tasks()
        clear_config_cache()
        clear_quota_poll_cache()
        await repository.close()
