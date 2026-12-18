---
title: Back up and upgrade
description: Back up the SQLite database and master key, upgrade Polyweb safely across releases, and restore verified checkpoints.
---

Polyweb keeps all of its state in one SQLite database and one master key file. Back up both together. A backup of the database without the key cannot decrypt your provider keys.

Polyweb runs as a single node. The API server and the MCP server share one database file, so do not run replicas.

## Where your data lives

| What | Docker | Manual setup |
| --- | --- | --- |
| Database (accounts, projects, vault, quotas, traces) | `/data/polyweb.db` on the `polyweb-data` volume | The `POLYWEB_DB` path |
| Companion cache database (rebuildable cache entries) | `/data/polyweb-cache.db` (or `POLYWEB_CACHE_DB`) | `<db-stem>-cache.db` beside `POLYWEB_DB` |
| Master key that encrypts provider keys | `/data/.secret_key` on the same volume | `POLYWEB_ENCRYPTION_KEY_FILE`, by default `~/.local/share/polyweb/.secret_key` |

Whoever holds the master key and the database can read your provider keys. Keep backups somewhere private.

## Create a verified backup checkpoint

Use `polyweb-db backup` to create an online SQLite Backup API snapshot alongside `.secret_key` and SHA-256 verification metadata (`checkpoint.json`) **outside** the live data directory:

```bash
# Manual setup
uv run polyweb-db backup --out /var/backups/polyweb/2026-12-08 --key-file ~/.local/share/polyweb/.secret_key
uv run polyweb-db verify-backup --dir /var/backups/polyweb/2026-12-08
```

With Docker, stop writers first for a completely quiet checkpoint or copy the backup out of the container to a host backup directory:

```bash
docker compose stop mcp api
docker compose run --rm -v /var/backups/polyweb:/backups api \
  uv run --no-sync polyweb-db backup --out /backups/checkpoint-latest --key-file /data/.secret_key
docker compose start api mcp
```

## Upgrade Polyweb safely

Known earlier Alembic schema revisions upgrade cleanly through the migration chain (`0001_alpha_baseline` onward). **Do not delete or reset a known database revision** — always rehearse and upgrade it in place after verifying a backup.

### Option 1: Host updater (`polyweb-updater`, recommended for production)

1. Pin production images by digest in a dedicated override file (for example `.env.release` — **never** point `--env-override-file` at `.env`, which holds secrets), set `POLYWEB_DB_AUTO_UPGRADE=false`, and pass `COMPOSE_ENV_FILES=.env,.env.release` if you run `docker compose` manually later.
2. Point `--database` at the host path of `polyweb.db` (either a bind mount such as `/srv/polyweb/data/polyweb.db` — recommended — or the Docker volume mountpoint returned by `docker volume inspect polyweb_polyweb-data`, which requires root). When `.secret_key` lives next to `polyweb.db`, `polyweb-updater` backs it up automatically; pass `--key-file` explicitly if stored elsewhere.
3. Pass a local path or HTTPS URL to `--catalog` (for example the rolling signed `channels.signed.json` GitHub Release asset) and run `polyweb-updater plan` / `polyweb-updater apply` (or click **Update to vX.Y.Z** in **Settings → Administration → Updates** as a `system_admin`).
4. The updater verifies the hybrid `Ed25519` + `ML-DSA-65` manifest signature, resolves every required upgrade stop in order, pulls images by digest, rehearses migrations on an isolated DB copy, quiesces writers, backs up SQLite + `.secret_key`, runs `polyweb-db upgrade`, starts the new stack, and checks API `/health/ready`, MCP `/health`, UI `/build-info.json`, and the Alembic revision before moving to the next stop.

> **Upgrading from a pre-versioned install:** Builds prior to `v0.1.0-beta.1` do not expose `/health/ready` or MCP `/health`. Perform your first upgrade to `v0.1.0-beta.1` using Option 2 below, then use `polyweb-updater` for all subsequent releases.

> **Rollback safety:** Preflight, backup, and pre-start migration failures roll back automatically before live traffic resumes. Once containers for a new step start (`starting` onward), any startup or readiness failure halts safely in `halted_operator_required` with the exact checkpoint path and previous image digests rather than automatically overwriting potential post-start writes. Inspect the stack, restore manually if needed, and run `polyweb-updater clear-halt` to re-enable upgrades.

### Option 2: Manual Docker or CLI upgrade

```bash
# 1. Inspect current revision
uv run polyweb-db status

# 2. Rehearse migration on an isolated copy without touching production data
uv run polyweb-db rehearse

# 3. Create and verify an external checkpoint
uv run polyweb-db backup --out /var/backups/polyweb/pre-upgrade --key-file ~/.local/share/polyweb/.secret_key

# 4. Stop writers, upgrade schema, and start the new version
uv run polyweb-db upgrade
```

## Roll back from a verified checkpoint

If an upgrade fails **before** live traffic resumes, restore the pre-step checkpoint cleanly (this removes stale `-wal`/`-shm` side files before atomically replacing the database):

```bash
docker compose stop mcp api
uv run polyweb-db restore --dir /var/backups/polyweb/pre-upgrade --key-file /data/.secret_key
```

> **Important:** Once production traffic has resumed on a new release, restoring an older backup discards writes made after cutover. Always confirm with an operator before restoring after traffic resumes.

## Reset an unreadable or foreign database

Only reset if the database file is corrupted or has an unknown/unversioned schema that `polyweb-db status` marks as `reset required`. Polyweb refuses to open it and changes nothing in the file. Move the file (along with any `-wal` and `-shm` side files) aside before starting a fresh instance.

## Run behind a reverse proxy (Caddy)

Put an HTTPS reverse proxy in front of the dashboard, API, and MCP servers when serving Polyweb beyond localhost, and route only `/_updater/jobs/*` to `polyweb-updater` (explicitly blocking `/_updater/internal/*`) so update progress stays live while application containers restart:

```text
polyweb.example.com {
    respond /_updater/internal/* 403
    handle /_updater/jobs/* {
        reverse_proxy 127.0.0.1:8299
    }
    handle {
        reverse_proxy 127.0.0.1:3000
    }
    handle_errors {
        @updating expression `{err.status_code} in [502, 503]`
        header @updating Retry-After 15
        respond @updating "Polyweb is updating. Check your update progress page or retry shortly." 503
    }
}
```

Then set `POLYWEB_AUTH_BROWSER_ORIGINS`, `POLYWEB_AUTH_ISSUER_URL`, and `POLYWEB_MCP_RESOURCE_URL` to your public `https` addresses. See [Configuration](/setup/configuration/#sign-in-from-a-browser).
