#!/usr/bin/env python3
"""Create a disposable polyweb.dev.db for manual project workflow testing.

Run from the repository root: uv run python scripts/seed_dev.py
Existing files are never overwritten. Stop the backend and delete the dev DB
before recreating it. Provider keys are imported into the encrypted vault;
this script never contacts providers or changes the application's key resolver.

Mock mode: uv run python scripts/seed_dev.py --keys-from-mock http://127.0.0.1:8212
seeds the running provider mock (polyweb-provider-mock/), reads its fake keys,
and creates polyweb.mock-dev.db instead. It never reads provider keys from the
environment or the env file. Alpha gets one keyed pool per provider; Beta gets
the keyless Keenable and Tavily pools.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import sqlite3
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import dotenv_values
from pydantic import SecretStr

from polyweb.configuration.config import Settings, get_settings
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.infrastructure.secrets import (
    KEYLESS_PROVIDER_TYPES,
    PROVIDER_ENV_VARS,
    ProviderName,
    provider_env_var_names,
)
from polyweb.models.project_permissions import STANDARD
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    BuiltinRole,
    CredentialOwnerScope,
    ProjectCreate,
    ProjectMemberAdd,
    ProjectRead,
)
from polyweb.models.users import UserPrincipal
from polyweb.persistence.cache.sqlite_schema import ensure_cache_database
from polyweb.persistence.credentials import CredentialRepository
from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues
from polyweb.persistence.projects import ProjectRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.credentials import credential_secret_slot
from polyweb.services.pool_materializer import materialize_pools
from polyweb.services.projects import ProjectService
from polyweb.services.provider_bindings import provider_capability
from polyweb.services.users import AuthService

DEV_DATABASE = "polyweb.dev.db"
# Mock mode writes another name, so fake mock keys never mix with real ones.
MOCK_DEV_DATABASE = "polyweb.mock-dev.db"
MOCK_ADMIN_TOKEN_VARIABLE = "POLYWEB_PROVIDER_MOCK_ADMIN_TOKEN"
# Deliberately public fixture password, for this disposable local database only.
DEV_PASSWORD = "PolywebDev123!"
USER_EMAILS = (
    "admin1@example.com",
    "admin2@example.com",
    "user1@example.com",
    "user2@example.com",
    "user3@example.com",
)
# User indices: first member is the initial admin; all listed admins get that role.
PROJECTS = (
    ("Alpha - Shared team", "alpha", (0, 1), (2, 3)),
    ("Beta - Single admin", "beta", (1,), (2, 3, 4)),
    ("Gamma - Admins only", "gamma", (0, 1), ()),
)


def read_provider_keys(env_file: Path) -> dict[ProviderName, SecretStr]:
    """Read import-only keys, with process values taking precedence over the file."""

    values = dotenv_values(env_file, interpolate=False)
    keys: dict[ProviderName, SecretStr] = {}
    for provider in PROVIDER_ENV_VARS:
        for name in provider_env_var_names(provider):
            value = os.environ.get(name, values.get(name))
            if value and value.strip():
                keys[provider] = SecretStr(value.strip())
                break
    return keys


def _provider_for_variable(name: str) -> ProviderName | None:
    for provider in PROVIDER_ENV_VARS:
        if name in provider_env_var_names(provider):
            return provider
    return None


def read_mock_keys(
    origin: str,
    *,
    admin_token: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[ProviderName, SecretStr]:
    """Seed the provider mock and read its fake keys from the mock admin API.

    ``POST /_mock/seed`` is idempotent, and ``GET /_mock/export-keys`` returns
    ``POLYWEB_<PROVIDER>_API_KEY=...`` lines. Lines without a Polyweb provider
    (Brave Answers) are skipped. Errors name the origin only, never a key.
    """

    url = httpx.URL(origin)
    if url.scheme not in {"http", "https"} or not url.host:
        raise ValueError("--keys-from-mock needs the mock origin, e.g. http://127.0.0.1:8212")
    headers = {"Authorization": f"Bearer {admin_token}"} if admin_token else {}
    try:
        with httpx.Client(
            base_url=url, headers=headers, timeout=10.0, transport=transport
        ) as client:
            client.post("/_mock/seed", json={"reset": False}).raise_for_status()
            exported = client.get("/_mock/export-keys")
            exported.raise_for_status()
    except httpx.HTTPError as error:
        raise ValueError(f"provider mock at {url} failed ({type(error).__name__})") from None
    keys: dict[ProviderName, SecretStr] = {}
    for name, value in dotenv_values(stream=io.StringIO(exported.text)).items():
        provider = _provider_for_variable(name)
        if provider is not None and value and value.strip():
            keys.setdefault(provider, SecretStr(value.strip()))
    return keys


def reserve_database(database: Path, name: str = DEV_DATABASE) -> Path:
    """Exclusively reserve the dev filename, ignoring the runtime DB selector."""

    if database.name != name or database.is_symlink():
        raise ValueError(f"Only a new {name} is allowed; normal databases are protected.")
    database = database.absolute()
    if any(Path(f"{database}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise FileExistsError("Dev database sidecars exist. Stop the backend before recreating it.")
    # x prevents a concurrent seed from opening or overwriting the same database.
    with database.open("xb"):
        pass
    return database


async def seed_users(auth: AuthService, password: SecretStr) -> list[UserPrincipal]:
    """Create real password hashes, usernames, and explicit system-admin assignments."""

    users: list[UserPrincipal] = []
    for index, email in enumerate(USER_EMAILS):
        username = email.split("@", 1)[0]
        account = await auth.provision_account(email, password, username=username)
        if index < 2:
            await auth.grant_system_admin(account.id)
        users.append(
            UserPrincipal(
                id=account.id,
                email=account.email,
                session_id=uuid4(),
                is_active=account.is_active,
                is_verified=account.is_verified,
            )
        )
    return users


async def seed_projects(
    service: ProjectService, users: Sequence[UserPrincipal]
) -> list[tuple[ProjectRead, UserPrincipal]]:
    """Build the membership matrix using each project's own administrator."""

    seeded: list[tuple[ProjectRead, UserPrincipal]] = []
    for name, slug, admins, members in PROJECTS:
        administrator = users[admins[0]]
        project = await service.create_project(
            administrator,
            ProjectCreate(name=name, slug=slug, initial_admin_user_id=administrator.id),
        )
        for index in (*admins[1:], *members):
            role = BuiltinRole.PROJECT_ADMIN if index in admins else BuiltinRole.PROJECT_MEMBER
            await service.add_member(
                administrator,
                project.id,
                ProjectMemberAdd(user_id=users[index].id, initial_role=role),
            )
        seeded.append((project, administrator))
    return seeded


async def seed_permissions(
    repository: SQLiteRepository,
    users: Sequence[UserPrincipal],
    projects: Sequence[tuple[ProjectRead, UserPrincipal]],
) -> None:
    """Give each developer the standard search, fetch, traces and usage bits."""

    async with repository.session() as session:
        members = ProjectRepository(session)
        for (project, _), (_, _, _, indices) in zip(projects, PROJECTS, strict=True):
            for index in indices:
                if not await members.set_member_permissions(project.id, users[index].id, STANDARD):
                    raise ValueError("Seeded project member not found.")
        await session.commit()


async def seed_providers(
    repository: SQLiteRepository,
    settings: Settings,
    users: Sequence[UserPrincipal],
    projects: Sequence[tuple[ProjectRead, UserPrincipal]],
    keys: Mapping[ProviderName, SecretStr],
) -> None:
    """Store admin1's vault keys and assign one pool per provider to Alpha."""

    store = EncryptedDbSecretStore(repository, load_secret_codec(settings))
    project, _ = projects[0]
    for provider, secret in keys.items():
        await _seed_pool(repository, store, users[0], project, provider.value, secret)
    async with repository.session() as session:
        await materialize_pools(session, project_id=project.id)
        await session.commit()


async def seed_keyless_providers(
    repository: SQLiteRepository,
    settings: Settings,
    users: Sequence[UserPrincipal],
    projects: Sequence[tuple[ProjectRead, UserPrincipal]],
) -> None:
    """Give Beta admin1's keyless Keenable and Tavily pools (mock mode only).

    A project holds one pool per provider, so the keyless pools live in Beta
    while Alpha keeps the keyed ones.
    """

    store = EncryptedDbSecretStore(repository, load_secret_codec(settings))
    project, _ = projects[1]
    for provider in sorted(KEYLESS_PROVIDER_TYPES):
        await _seed_pool(repository, store, users[0], project, provider, None)
    async with repository.session() as session:
        await materialize_pools(session, project_id=project.id)
        await session.commit()


async def _seed_pool(
    repository: SQLiteRepository,
    store: EncryptedDbSecretStore,
    owner: UserPrincipal,
    project: ProjectRead,
    provider: str,
    secret: SecretStr | None,
) -> None:
    """Create one owned vault credential (keyless without a secret) and its pool."""

    async with repository.session() as session:
        credential = await CredentialRepository(session).insert_credential(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            provider_type=provider,
            owner_scope=CredentialOwnerScope.SYSTEM,
            owner_project_id=None,
            owner_user_id=owner.id,
            label=f"dev-{provider}" if secret is not None else f"dev-{provider}-keyless",
            auth_mode="api_key" if secret is not None else "keyless",
            created_by=owner.id,
        )
        if secret is not None:
            await store.create_slot_in_session(
                session,
                credential_secret_slot(credential.id, credential.generation),
                secret.get_secret_value(),
            )
        await KeyPoolRepository(session).create(
            credential_id=credential.id,
            project_id=project.id,
            provider_type=provider,
            created_by=owner.id,
            values=KeyPoolValues.model_validate(
                {
                    "label": project.name,
                    "rate_limit": 60,
                    "budget_limit": 20_000_000,
                    "operations": provider_capability(provider),
                }
            ),
        )
        await session.commit()


def _sibling_cache_database(database: Path) -> Path:
    cache_db = database.absolute().with_name(f"{database.stem}-cache.db")
    if cache_db.is_symlink():
        raise ValueError(f"Cache database path must not be a symlink: {cache_db}")
    return cache_db


def _has_seeded_cache_events(database: Path, cache_db: Path) -> bool:
    if not database.is_file() or not cache_db.is_file():
        return False
    try:
        with closing(sqlite3.connect(database)) as primary:
            proj = primary.execute("SELECT id FROM projects WHERE slug = 'alpha'").fetchone()
        if not proj or not proj[0]:
            return False
        with closing(sqlite3.connect(cache_db)) as conn:
            row = conn.execute(
                "SELECT 1 FROM cache_events WHERE project_id = ? LIMIT 1", (str(proj[0]),)
            ).fetchone()
            return row is not None
    except sqlite3.Error:
        return False


@contextmanager
def _mock_warmup_env(mock_origin: str, cache_db: Path) -> Generator[None]:
    updates = {
        "POLYWEB_ENVIRONMENT": "development",
        "POLYWEB_PROVIDER_MOCK_URL": mock_origin.rstrip("/"),
        "POLYWEB_CACHE_DB": str(cache_db),
        "POLYWEB_CACHE_ENABLED": "true",
    }
    previous = {key: os.environ.get(key) for key in updates}
    os.environ.update(updates)
    get_settings.cache_clear()
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        get_settings.cache_clear()


async def _run_warmup_requests(
    client: httpx.AsyncClient, password: SecretStr, provider: str
) -> dict[str, int]:
    login = await client.post(
        "/auth/jwt/login",
        data={"username": USER_EMAILS[0], "password": password.get_secret_value()},
    )
    login.raise_for_status()
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    projects_resp = await client.get("/api/v1/projects", headers=headers)
    projects_resp.raise_for_status()
    alpha_id = next(p["id"] for p in projects_resp.json() if p["slug"] == "alpha")
    routing: dict[str, object] = {"mode": "require", "providers": [provider]}
    s_base: dict[str, object] = {
        "project_id": alpha_id,
        "query": "reciprocal rank fusion overview",
        "limit": 5,
        "routing": routing,
    }
    f_base: dict[str, object] = {
        "project_id": alpha_id,
        "url": "https://docs.python.org/3/library/asyncio.html",
        "routing": routing,
    }
    summary = {"skipped": 0, "hits": 0, "misses": 0, "bypasses": 0}
    for path, body in (
        ("/search", s_base),
        ("/search", s_base),
        ("/search", {**s_base, "cache_mode": "live"}),
        ("/search", {**s_base, "query": "AAPL stock price right now"}),
        ("/fetch", f_base),
        ("/fetch", f_base),
    ):
        resp = await client.post(path, headers=headers, json=body)
        resp.raise_for_status()
        info = resp.json().get("cache") or {}
        bucket = (
            "hits"
            if info.get("cached")
            else ("bypasses" if info.get("tier") == "bypass" else "misses")
        )
        summary[bucket] += 1
    return summary


async def seed_cache_warmup(
    database: Path,
    settings: Settings,
    password: SecretStr,
    *,
    mock_origin: str,
    provider: str = "tavily",
) -> dict[str, int]:
    """Populate deterministic mock cache hits, misses, and bypass traces idempotently."""

    if settings.environment != "development":
        raise ValueError("Cache warmup requires POLYWEB_ENVIRONMENT=development.")
    if database.name != MOCK_DEV_DATABASE or database.is_symlink():
        raise ValueError(f"Cache warmup is only allowed on {MOCK_DEV_DATABASE}.")
    url = httpx.URL(mock_origin)
    if url.scheme not in {"http", "https"} or not url.host:
        raise ValueError("Cache warmup needs an http(s) provider-mock origin.")
    db_abs = database.absolute()
    cache_db = _sibling_cache_database(db_abs)
    if _has_seeded_cache_events(db_abs, cache_db):
        return {"skipped": 1, "hits": 0, "misses": 0, "bypasses": 0}

    from polyweb.routers.api import create_app

    with _mock_warmup_env(mock_origin, cache_db):
        async with await SQLiteRepository.open(db_abs) as repository:
            store = EncryptedDbSecretStore(repository, load_secret_codec(settings))
            auth = AuthService(settings, repository=repository)
            app = create_app(
                repository=repository, database=db_abs, secret_store=store, auth_service=auth
            )
            transport = httpx.ASGITransport(app=app)
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=transport, base_url="http://polyweb.local", timeout=15.0
                ) as client,
            ):
                return await _run_warmup_requests(client, password, provider)


def _maybe_warmup_cache(
    args: argparse.Namespace,
    database: Path,
    settings: Settings,
    password: SecretStr,
    keys: Mapping[ProviderName, SecretStr],
) -> dict[str, int] | None:
    if not args.seed_cache:
        return None
    for candidate in (ProviderName.TAVILY, ProviderName.EXA, ProviderName.FIRECRAWL):
        if candidate in keys:
            return asyncio.run(
                seed_cache_warmup(
                    database,
                    settings,
                    password,
                    mock_origin=args.keys_from_mock,
                    provider=candidate.value,
                )
            )
    return None


async def seed_database(
    database: Path,
    settings: Settings,
    keys: Mapping[ProviderName, SecretStr],
    password: SecretStr,
    *,
    mock: bool = False,
) -> list[ProjectRead]:
    """Seed only a new dev database; errors leave it available for diagnosis/removal.

    ``mock`` selects ``polyweb.mock-dev.db`` and adds the keyless pools.
    """

    if settings.environment != "development":
        raise ValueError("The dev seed requires POLYWEB_ENVIRONMENT=development.")
    cache_db = _sibling_cache_database(database)
    database = reserve_database(database, MOCK_DEV_DATABASE if mock else DEV_DATABASE)
    # Do not use resolve_database_path: POLYWEB_DB may still point at the normal DB.
    async with await SQLiteRepository.open(database) as repository:
        auth = AuthService(settings, repository=repository)
        users = await seed_users(auth, password)
        projects = await seed_projects(ProjectService(repository), users)
        await seed_permissions(repository, users, projects)
        await seed_providers(repository, settings, users, projects, keys)
        if mock:
            await seed_keyless_providers(repository, settings, users, projects)
        ensure_cache_database(cache_db)
        return [project for project, _ in projects]


def main(argv: Sequence[str] | None = None) -> int:
    """Create the dev fixture and report identities and provider names, never secrets."""

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--database",
        type=Path,
        help=f"default {DEV_DATABASE} ({MOCK_DEV_DATABASE} with --keys-from-mock)",
    )
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument(
        "--keys-from-mock",
        metavar="ORIGIN",
        help="seed the running provider mock and import its fake keys, never real ones",
    )
    parser.add_argument(
        "--seed-cache",
        action="store_true",
        help="run deterministic mock cache warmup calls (requires --keys-from-mock)",
    )
    args = parser.parse_args(argv)
    mock = args.keys_from_mock is not None
    if args.seed_cache and not mock:
        parser.error("--seed-cache requires --keys-from-mock so warmup never hits live providers.")
    database = args.database or Path(MOCK_DEV_DATABASE if mock else DEV_DATABASE)
    # A container has no env file; mock mode then reads settings from the process.
    env_file = args.env_file if args.env_file.is_file() else None
    if env_file is None and not mock:
        parser.error("Environment file not found; pass --env-file or run from the repository root.")
    try:
        values = dotenv_values(env_file, interpolate=False) if env_file else {}
        password = SecretStr(
            os.environ.get("POLYWEB_DEV_PASSWORD")
            or values.get("POLYWEB_DEV_PASSWORD")
            or DEV_PASSWORD
        )
        keys = (
            read_mock_keys(
                args.keys_from_mock,
                admin_token=os.environ.get(MOCK_ADMIN_TOKEN_VARIABLE)
                or values.get(MOCK_ADMIN_TOKEN_VARIABLE),
            )
            if mock
            else read_provider_keys(args.env_file)
        )
        settings = Settings(_env_file=env_file)
        projects = asyncio.run(seed_database(database, settings, keys, password, mock=mock))
        warmup = _maybe_warmup_cache(args, database, settings, password, keys)
    except (FileExistsError, ValueError) as error:
        # Validation exceptions can include input; only print our own safe path errors.
        if type(error) in (FileExistsError, ValueError):
            print(f"Dev seed refused: {error}", file=sys.stderr)
        else:
            print("Dev seed failed validation; check local configuration.", file=sys.stderr)
        return 1
    except Exception as error:
        print(
            f"Dev seed failed ({type(error).__name__}); no secret values printed.", file=sys.stderr
        )
        return 1
    print(f"Created {database.absolute()}")
    print("Accounts: " + ", ".join(USER_EMAILS))
    for project in projects:
        print(f"Project: {project.name} /p/{project.id}")
    print("Imported providers: " + (", ".join(key.value for key in keys) or "none"))
    print("Missing keys (skipped): " + ", ".join(p.value for p in ProviderName if p not in keys))
    print(
        "Brave Answers has no separate credential/adapter in this runtime; its env key is unused."
    )
    if mock:
        print(f"Keyless pools ({projects[1].name}): " + ", ".join(sorted(KEYLESS_PROVIDER_TYPES)))
        if warmup is not None:
            print(
                f"Cache warmup: hits={warmup['hits']} misses={warmup['misses']} "
                f"bypasses={warmup['bypasses']} skipped={warmup['skipped']}"
            )
        print("Parallel OAuth: connect in the UI, then run `polyweb-mock parallel oauth approve`.")
        print(
            f"Start the API and MCP with POLYWEB_DB={database.name} and "
            f"POLYWEB_PROVIDER_MOCK_URL={args.keys_from_mock.rstrip('/')}."
        )
    else:
        print("Set POLYWEB_DB=polyweb.dev.db in .env, then restart the API and MCP.")
    print("Login password: docs/development-database.md, or your POLYWEB_DEV_PASSWORD override.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
