#!/usr/bin/env python3
"""Prepare the disposable Docker dev stack for high-concurrency load testing.

Lives outside ``src/polyweb`` by design. Two sub-modes:

1. ``--lift-db /data/polyweb.mock-dev.db`` (run inside the ``api`` container):
   Raises catalog rate windows and dev pool rate limits to 1,000,000 so
   hundreds of parallel requests exercise full routing, admission, execution,
   and provider-mock I/O rather than short-circuiting on free-tier 10-60 RPM
   caps. Every limit rail still executes end to end.

2. ``--prepare-http`` (run on the host):
   Sets mock provider credits to unlimited, lifts configurable mock rate
   attributes via ``/_mock``, authenticates multiple dev users, issues
   project API keys, and writes an ephemeral manifest to
   ``test_reports/loadtest/env.json`` (gitignored).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx


def _dotenv_port(name: str, fallback: int) -> int:
    """Resolve a worktree port from environment or repo-root ``.env``."""

    raw = os.environ.get(name)
    if raw and raw.isdigit():
        return int(raw)
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(f"{name}="):
                val = line.split("=", 1)[1].strip().strip("'\"")
                if val.isdigit():
                    return int(val)
    return fallback


DEV_PASSWORD = "PolywebDev123!"
DEV_USERS = (
    "admin1@example.com",
    "admin2@example.com",
    "user1@example.com",
    "user2@example.com",
)
MOCK_PROVIDERS = (
    "exa",
    "firecrawl",
    "tavily",
    "parallel",
    "you",
    "brave",
    "keenable",
    "tinyfish",
)
MOCK_RATE_ATTRS: dict[str, dict[str, Any]] = {
    "tavily": {"requests_per_minute": 1_000_000, "usage_per_10_minutes": 1_000_000},
    "brave": {"rate_per_second": 1_000_000},
    "parallel": {"search_per_minute": 1_000_000, "extract_per_minute": 1_000_000},
    "tinyfish": {
        "search_per_minute": 1_000_000,
        "search_per_day": 1_000_000,
        "fetch_per_minute": 1_000_000,
        "fetch_per_day": 1_000_000,
    },
    "exa": {"search_per_second": 1_000_000, "contents_per_second": 1_000_000},
    "firecrawl": {"search_per_minute": 1_000_000, "scrape_per_minute": 1_000_000},
    "you": {"rate_per_second": 1_000_000},
    "keenable": {"rate_per_second": 1_000_000},
}


async def lift_db_limits(database: Path, *, limit_value: int = 1_000_000) -> dict[str, int]:
    """Raise catalog rate windows and key-pool rate/concurrency caps in a dev DB."""

    from sqlalchemy import update

    from polyweb.models.provider_limits import LimitRecordUpdate, RateBlock
    from polyweb.persistence.key_pools import KeyPoolRow
    from polyweb.persistence.pools import ProjectPoolAllocationRow, UpstreamQuotaPoolRow
    from polyweb.persistence.storage import SQLiteRepository
    from polyweb.services.provider_limits import ProviderLimitsService

    lifted_records = 0
    async with await SQLiteRepository.open(database) as repository:
        limits = ProviderLimitsService(repository.limits)
        await limits.initialize()
        for record in list(limits.records):
            if record.rate is None or not record.rate.windows:
                continue
            windows = [
                window.model_copy(update={"limit": Decimal(limit_value)})
                for window in record.rate.windows
            ]
            await limits.update_record(
                LimitRecordUpdate(
                    provider=record.provider,
                    operation=record.operation,
                    auth_mode=record.auth_mode,
                    version=record.version,
                    rate=RateBlock(windows=windows, published=record.rate.published),
                )
            )
            lifted_records += 1

        from sqlalchemy import select

        from polyweb.persistence.projects import ProjectRow
        from polyweb.services.pool_materializer import materialize_pools

        async with repository.session() as session:
            kp = await session.execute(
                update(KeyPoolRow).values(rate_limit=limit_value, budget_limit=1_000_000_000)
            )
            project_ids = (await session.scalars(select(ProjectRow.id))).all()
            for pid in project_ids:
                await materialize_pools(session, project_id=pid)
            up = await session.execute(
                update(UpstreamQuotaPoolRow).values(max_concurrency=500, max_queued_requests=500)
            )
            pa = await session.execute(
                update(ProjectPoolAllocationRow).values(
                    max_concurrency=500,
                    max_queued_requests=500,
                )
            )
            await session.commit()
        return {
            "lifted_catalog_records": lifted_records,
            "updated_key_pools": int(kp.rowcount or 0),
            "updated_upstream_pools": int(up.rowcount or 0),
            "updated_allocations": int(pa.rowcount or 0),
        }


def prepare_http_env(
    *,
    api_url: str,
    mcp_url: str,
    mock_url: str,
    output: Path,
    api_key_count: int = 4,
) -> dict[str, Any]:
    """Configure provider-mock state and collect auth tokens + project API keys."""

    with httpx.Client(base_url=mock_url, timeout=15.0) as mock:
        mock.post("/_mock/seed", json={"reset": False}).raise_for_status()
        for provider in MOCK_PROVIDERS:
            mock.post(
                "/_mock/credits/set",
                json={"provider": provider, "amount": None, "used": "0"},
            ).raise_for_status()
            attrs = MOCK_RATE_ATTRS.get(provider)
            if attrs:
                mock.put(
                    "/_mock/accounts/attributes",
                    json={"provider": provider, "attributes": attrs},
                ).raise_for_status()
        for keyless_provider in ("tavily", "keenable"):
            mock.put(
                "/_mock/keyless",
                json={
                    "provider": keyless_provider,
                    "enabled": True,
                    "per_day": 1_000_000,
                    "per_minute": 1_000_000,
                },
            ).raise_for_status()
        exported = mock.get("/_mock/export-keys")
        exported.raise_for_status()
        mock_keys: dict[str, str] = {}
        for line in exported.text.splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                mock_keys[k.strip()] = v.strip().strip("'\"")

    user_tokens: list[dict[str, str]] = []
    with httpx.Client(base_url=api_url, timeout=15.0) as api:
        for email in DEV_USERS:
            resp = api.post(
                "/auth/jwt/login",
                data={"username": email, "password": DEV_PASSWORD},
            )
            resp.raise_for_status()
            user_tokens.append({"email": email, "access_token": resp.json()["access_token"]})

        admin_headers = {"Authorization": f"Bearer {user_tokens[0]['access_token']}"}
        admin2_headers = {"Authorization": f"Bearer {user_tokens[1]['access_token']}"}
        projects_resp = api.get("/api/v1/projects", headers=admin_headers)
        projects_resp.raise_for_status()
        alpha = next(p for p in projects_resp.json() if p["slug"] == "alpha")
        projects2_resp = api.get("/api/v1/projects", headers=admin2_headers)
        projects2_resp.raise_for_status()
        beta = next(p for p in projects2_resp.json() if p["slug"] == "beta")

        api_keys: list[str] = []
        for idx in range(api_key_count):
            issued = api.post(
                f"/api/v1/projects/{alpha['id']}/api-keys",
                headers=admin_headers,
                json={
                    "label": f"loadtest-key-{idx}",
                    "scopes": ["search.execute", "fetch.execute"],
                    "expires_at": None,
                },
            )
            issued.raise_for_status()
            api_keys.append(issued.json()["key"])

        beta_api_keys: list[str] = []
        for idx in range(api_key_count):
            issued = api.post(
                f"/api/v1/projects/{beta['id']}/api-keys",
                headers=admin2_headers,
                json={
                    "label": f"loadtest-beta-key-{idx}",
                    "scopes": ["search.execute", "fetch.execute"],
                    "expires_at": None,
                },
            )
            issued.raise_for_status()
            beta_api_keys.append(issued.json()["key"])

    manifest: dict[str, Any] = {
        "api_url": api_url.rstrip("/"),
        "mcp_url": mcp_url.rstrip("/"),
        "mock_url": mock_url.rstrip("/"),
        "alpha_project_id": alpha["id"],
        "beta_project_id": beta["id"],
        "user_tokens": user_tokens,
        "alpha_api_keys": api_keys,
        "beta_api_keys": beta_api_keys,
        "mock_keys": mock_keys,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lift-db", type=Path, help="SQLite DB path to lift dev limits on")
    parser.add_argument(
        "--prepare-http", action="store_true", help="Prepare mock and auth manifest"
    )
    api_port = _dotenv_port("POLYWEB_API_PORT", 8201)
    mcp_port = _dotenv_port("POLYWEB_MCP_PORT", 8200)
    mock_port = _dotenv_port("POLYWEB_PROVIDER_MOCK_PORT", 8202)
    parser.add_argument("--api-url", default=f"http://127.0.0.1:{api_port}")
    parser.add_argument("--mcp-url", default=f"http://127.0.0.1:{mcp_port}/mcp")
    parser.add_argument("--mock-url", default=f"http://127.0.0.1:{mock_port}")
    parser.add_argument("--output", type=Path, default=Path("test_reports/loadtest/env.json"))
    args = parser.parse_args()

    if args.lift_db is not None:
        summary = asyncio.run(lift_db_limits(args.lift_db))
        print(json.dumps(summary))
        return 0

    if args.prepare_http:
        manifest = prepare_http_env(
            api_url=args.api_url,
            mcp_url=args.mcp_url,
            mock_url=args.mock_url,
            output=args.output,
        )
        print(
            f"Prepared loadtest env -> {args.output} "
            f"(alpha={manifest['alpha_project_id']}, beta={manifest['beta_project_id']}, "
            f"users={len(manifest['user_tokens'])}, "
            f"alpha_keys={len(manifest['alpha_api_keys'])}, "
            f"beta_keys={len(manifest['beta_api_keys'])})"
        )
        return 0

    parser.error("Specify --lift-db or --prepare-http")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
