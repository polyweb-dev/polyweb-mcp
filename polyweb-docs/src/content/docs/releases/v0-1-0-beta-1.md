---
title: v0.1.0-beta.1
description: Initial versioned beta release with signed manifests, verified backups, host updater, and MCP readiness probes.
---

- **Channel:** Beta
- **Alembic revision:** `0009_usage_event_cost`
- **Minimum supported source:** `0.1.0-beta.1` (existing `0001_alpha_baseline`–`0009_usage_event_cost` SQLite databases upgrade cleanly via `polyweb-db upgrade`)

## Highlights

- Synchronized SemVer `0.1.0` product version across Python package, FastAPI, MCP server, dashboard, and documentation.
- Build-once GHCR images pinned by immutable `@sha256` digest with OCI labels and GitHub Build Provenance attestations.
- Hybrid post-quantum manifest signing (**Ed25519 + ML-DSA-65 / NIST FIPS 204**).
- Verified external SQLite Backup API + `.secret_key` checkpoints (`polyweb-db backup`, `verify-backup`, `restore`, `rehearse`) and `POLYWEB_DB_AUTO_UPGRADE=false` startup guard.
- Crash-safe host updater (`polyweb-updater`) with single-writer host lock, TLA+-verified state machine, protected `/_updater/*` progress view during restarts, and dashboard **System → Updates** controls.
- Public MCP `/health` readiness endpoint and Docker Compose healthchecks for `api`, `mcp`, and `ui`.
