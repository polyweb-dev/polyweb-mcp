"""Host-side Polyweb release updater CLI and protected progress HTTP service."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import cast
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from polyweb.infrastructure.docker_updater import DockerComposeRuntimeBackend, DockerUpdaterConfig
from polyweb.infrastructure.release_signing import (
    HybridKeyPair,
    ManifestSignatureError,
    TrustedKeyRing,
    generate_hybrid_keypair,
    sign_payload,
    verify_channel_index,
    verify_release_manifest,
)
from polyweb.infrastructure.updater_client import (
    HMAC_ACTOR_HEADER,
    HMAC_NONCE_HEADER,
    HMAC_SIGNATURE_HEADER,
    HMAC_TIMESTAMP_HEADER,
    ReplayCache,
    UpdaterClientError,
    validate_hmac_secret,
    verify_updater_request,
)
from polyweb.models.release import (
    ChannelIndex,
    PublishedChannel,
    ReleaseManifest,
    SignedManifestEnvelope,
    StartUpdateRequest,
    StartUpdateResponse,
    UpdateJobRecord,
)
from polyweb.services.release_planner import UpgradePlanError
from polyweb.services.release_updater import (
    ReleaseUpdater,
    UpdaterBusyError,
    UpdaterConflictError,
    UpdaterError,
)

logger = logging.getLogger(__name__)

HMAC_SECRET_ENV_VAR = "POLYWEB_UPDATER_HMAC_SECRET"
_LOCK_RETRY_DELAYS: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4, 0.8, 1.5, 2.0)
_PROGRESS_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}


def _render_progress_html(job: UpdateJobRecord) -> str:
    status_esc = html.escape(job.status)
    target_esc = html.escape(job.target_version)
    verified_esc = html.escape(job.last_verified_version)
    schema_esc = html.escape(job.last_verified_schema)
    err_block = (
        f'<p class="error"><strong>Error:</strong> {html.escape(job.error)}</p>'
        if job.error
        else ""
    )
    events_text = html.escape("\n".join(job.events[-40:]))
    refresh_meta = (
        '<meta http-equiv="refresh" content="3">'
        if job.status not in {"completed", "rolled_back", "failed", "halted_operator_required"}
        else ""
    )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"{refresh_meta}<title>Polyweb Update {html.escape(job.job_id)}</title>"
        "<style>:root{color-scheme:dark}"
        "body{font-family:system-ui,sans-serif;background:#0b0f17;color:#e5e7eb;"
        "max-width:780px;margin:2rem auto;padding:0 1rem;line-height:1.5}"
        "code{background:#182032;padding:2px 5px;border-radius:4px}"
        "pre{background:#182032;border:1px solid #263147;border-radius:8px;padding:0.875rem;"
        "white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,monospace;"
        "font-size:0.875rem;line-height:1.55;margin:0}"
        ".error{color:#f87171}"
        ".card{background:#111827;border:1px solid #263147;border-radius:10px;padding:1.25rem}"
        "</style></head><body><div class='card'>"
        f"<h1>Polyweb Update — <code>{status_esc}</code></h1>"
        f"<p><strong>Job:</strong> <code>{html.escape(job.job_id)}</code> &middot; "
        f"<strong>Target:</strong> <code>v{target_esc}</code> &middot; "
        f"<strong>Last verified:</strong> <code>v{verified_esc}</code> "
        f"(schema <code>{schema_esc}</code>)</p>"
        f"{err_block}<h2>Progress log</h2><pre>{events_text}</pre>"
        "</div></body></html>"
    )


def _extract_progress_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return request.query_params.get("token")


class _UpdaterHttpHandlers:
    """Thin HTTP handlers for the host updater's progress and internal APIs."""

    def __init__(
        self,
        updater: ReleaseUpdater,
        *,
        hmac_secret: str,
        load_catalog: Callable[[], ChannelIndex],
        progress_base_url: str,
        run_async: bool,
        lock_retry_delays: Sequence[float] = _LOCK_RETRY_DELAYS,
    ) -> None:
        self._updater = updater
        self._hmac_secret = validate_hmac_secret(hmac_secret)
        self._load_catalog = load_catalog
        self._progress_base_url = progress_base_url.rstrip("/")
        self._run_async = run_async
        self._lock_retry_delays = tuple(lock_retry_delays)
        self._replay_cache = ReplayCache()

    async def _require_hmac(self, request: Request) -> tuple[str, bytes]:
        body = await request.body()
        actor = verify_updater_request(
            secret=self._hmac_secret,
            method=request.method,
            path=request.url.path,
            timestamp_header=request.headers.get(HMAC_TIMESTAMP_HEADER),
            nonce_header=request.headers.get(HMAC_NONCE_HEADER),
            actor_header=request.headers.get(HMAC_ACTOR_HEADER),
            signature_header=request.headers.get(HMAC_SIGNATURE_HEADER),
            body=body,
            replay_cache=self._replay_cache,
        )
        return actor, body

    def _run_job_background(self, job_id: str) -> None:
        last_busy: UpdaterBusyError | None = None
        for attempt in range(len(self._lock_retry_delays) + 1):
            try:
                self._updater.execute_job(job_id)
                return
            except UpdaterBusyError as error:
                last_busy = error
                if attempt < len(self._lock_retry_delays):
                    time.sleep(self._lock_retry_delays[attempt])
            except Exception as error:
                logger.exception("Background update job %s failed unexpectedly", job_id)
                with suppress(Exception):
                    self._updater.fail_pending_job(job_id, str(error))
                return
        logger.error(
            "Background update job %s could not acquire updater lock: %s", job_id, last_busy
        )
        with suppress(Exception):
            self._updater.fail_pending_job(
                job_id, f"timed out waiting for updater lock: {last_busy}"
            )

    async def health(self, _request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def job_progress(self, request: Request) -> Response:
        job_id = str(request.path_params["job_id"])
        token = _extract_progress_token(request)
        if not self._updater.store.verify_progress_token(job_id, token):
            return JSONResponse(
                {"detail": "invalid or missing progress token"},
                status_code=401,
                headers=_PROGRESS_HEADERS,
            )
        job = self._updater.store.load(job_id)
        if job is None:
            return JSONResponse(
                {"detail": "job not found"}, status_code=404, headers=_PROGRESS_HEADERS
            )
        accept = request.headers.get("accept", "")
        if "text/html" in accept and request.query_params.get("format") != "json":
            return HTMLResponse(_render_progress_html(job), headers=_PROGRESS_HEADERS)
        return JSONResponse(job.model_dump(mode="json"), headers=_PROGRESS_HEADERS)

    async def internal_plan(self, request: Request) -> JSONResponse:
        try:
            _, body = await self._require_hmac(request)
            payload = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(payload, dict):
                return JSONResponse(
                    {"detail": "request body must be a JSON object"}, status_code=400
                )
            raw_channel = payload.get("channel")
            channel: PublishedChannel | None = (
                cast(PublishedChannel, raw_channel)
                if raw_channel in {"stable", "beta", "nightly"}
                else None
            )
            target = payload.get("target_version")
            catalog = self._load_catalog()
            plan = self._updater.plan_upgrade(
                catalog,
                target_version=str(target) if isinstance(target, str) and target else None,
                channel=channel,
            )
            latest_job = self._updater.store.load_latest()
            return JSONResponse(
                {
                    "available_version": catalog.channels.get(plan.channel),
                    "plan": plan.model_dump(mode="json"),
                    "active_job": latest_job.model_dump(mode="json") if latest_job else None,
                }
            )
        except UpdaterClientError as error:
            return JSONResponse({"detail": str(error)}, status_code=error.status_code)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            return JSONResponse({"detail": f"invalid JSON payload: {error}"}, status_code=400)
        except ValidationError as error:
            return JSONResponse({"detail": str(error)}, status_code=422)
        except (ManifestSignatureError, UpgradePlanError, UpdaterError) as error:
            return JSONResponse({"detail": str(error)}, status_code=400)

    def _find_replay_response(
        self, actor: str, req: StartUpdateRequest
    ) -> StartUpdateResponse | None:
        if not req.idempotency_key:
            return None
        existing = self._updater.store.find_by_idempotency(req.idempotency_key)
        if existing is None:
            return None
        req_target = req.target_version.removeprefix("v") if req.target_version else None
        if (
            existing.requested_by != actor
            or (req.channel is not None and existing.channel != req.channel)
            or (req_target is not None and existing.target_version != req_target)
        ):
            raise UpdaterConflictError(
                f"idempotency_key {req.idempotency_key!r} already bound to a different request"
            )
        return StartUpdateResponse(
            job_id=existing.job_id,
            status=existing.status,
            progress_token=None,
            progress_url=f"{self._progress_base_url}/jobs/{existing.job_id}",
            target_version=existing.target_version,
            steps=existing.steps,
        )

    async def internal_start_job(self, request: Request) -> JSONResponse:
        try:
            actor, body = await self._require_hmac(request)
            req = StartUpdateRequest.model_validate_json(body)
            replay = self._find_replay_response(actor, req)
            if replay is not None:
                return JSONResponse(replay.model_dump(mode="json"), status_code=202)
            catalog = self._load_catalog()
            plan = self._updater.plan_upgrade(
                catalog, target_version=req.target_version, channel=req.channel
            )
            job, progress_token, should_execute = self._updater.create_job(
                plan, requested_by=actor, idempotency_key=req.idempotency_key
            )
            if should_execute:
                if self._run_async:
                    threading.Thread(
                        target=self._run_job_background, args=(job.job_id,), daemon=True
                    ).start()
                else:
                    job = self._updater.execute_job(job.job_id)
            response = StartUpdateResponse(
                job_id=job.job_id,
                status=job.status,
                progress_token=progress_token,
                progress_url=f"{self._progress_base_url}/jobs/{job.job_id}",
                target_version=job.target_version,
                steps=job.steps,
            )
            return JSONResponse(response.model_dump(mode="json"), status_code=202)
        except UpdaterClientError as error:
            return JSONResponse({"detail": str(error)}, status_code=error.status_code)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            return JSONResponse({"detail": f"invalid JSON payload: {error}"}, status_code=400)
        except ValidationError as error:
            return JSONResponse({"detail": str(error)}, status_code=422)
        except (UpdaterBusyError, UpdaterConflictError) as error:
            return JSONResponse({"detail": str(error)}, status_code=409)
        except (ManifestSignatureError, UpgradePlanError, UpdaterError) as error:
            return JSONResponse({"detail": str(error)}, status_code=400)


def build_updater_app(
    updater: ReleaseUpdater,
    *,
    hmac_secret: str,
    load_catalog: Callable[[], ChannelIndex],
    progress_base_url: str = "/_updater",
    run_async: bool = True,
    lock_retry_delays: Sequence[float] = _LOCK_RETRY_DELAYS,
) -> Starlette:
    """Build the host updater Starlette app (protected progress + HMAC internal endpoints)."""

    handlers = _UpdaterHttpHandlers(
        updater,
        hmac_secret=hmac_secret,
        load_catalog=load_catalog,
        progress_base_url=progress_base_url,
        run_async=run_async,
        lock_retry_delays=lock_retry_delays,
    )
    return Starlette(
        routes=[
            Route("/_updater/health", handlers.health, methods=["GET"]),
            Route("/_updater/jobs/{job_id:str}", handlers.job_progress, methods=["GET"]),
            Route("/_updater/internal/plan", handlers.internal_plan, methods=["POST"]),
            Route("/_updater/internal/jobs", handlers.internal_start_job, methods=["POST"]),
        ]
    )


def _fetch_remote_catalog(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise UpdaterError("remote release catalogs must use https://")
    try:
        response = httpx.get(url, timeout=15.0, follow_redirects=True)
        response.raise_for_status()
    except httpx.HTTPError as error:
        raise UpdaterError(f"failed to fetch signed catalog from {url}: {error}") from error
    return response.text


def _read_catalog_text(catalog_source: str | Path) -> str:
    raw_source = str(catalog_source)
    if urlparse(raw_source).scheme in {"https", "http"}:
        return _fetch_remote_catalog(raw_source)
    return Path(raw_source).read_text(encoding="utf-8")


def _load_verified_catalog(envelope_source: str | Path, keyring_path: Path) -> ChannelIndex:
    keyring = TrustedKeyRing.from_json(keyring_path.read_text(encoding="utf-8"))
    envelope = SignedManifestEnvelope.model_validate_json(_read_catalog_text(envelope_source))
    return verify_channel_index(envelope, keyring)


def _write_private_key(path: Path, pem: str) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(pem)
    else:
        path.write_text(pem, encoding="utf-8")


def _cmd_keygen(key_id: str, out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    pair = generate_hybrid_keypair(key_id)
    _write_private_key(out_dir / f"{key_id}.ed25519.key", pair.ed25519_private_pem)
    (out_dir / f"{key_id}.ed25519.pub").write_text(pair.ed25519_public_pem, encoding="utf-8")
    _write_private_key(out_dir / f"{key_id}.mldsa65.key", pair.mldsa65_private_pem)
    (out_dir / f"{key_id}.mldsa65.pub").write_text(pair.mldsa65_public_pem, encoding="utf-8")
    keyring = {
        "keys": [
            {
                "key_id": key_id,
                "ed25519_public_pem": pair.ed25519_public_pem,
                "mldsa65_public_pem": pair.mldsa65_public_pem,
            }
        ]
    }
    (out_dir / "keyring.json").write_text(json.dumps(keyring, indent=2) + "\n", encoding="utf-8")
    print(f"Generated hybrid Ed25519 + ML-DSA-65 keypair '{key_id}' in {out_dir}")
    return 0


def _cmd_sign(manifest_path: Path, keys_dir: Path, key_id: str, out_path: Path, kind: str) -> int:
    raw = manifest_path.read_text(encoding="utf-8")
    payload = (
        ChannelIndex.model_validate_json(raw)
        if kind == "catalog"
        else ReleaseManifest.model_validate_json(raw)
    )
    pair = HybridKeyPair(
        key_id=key_id,
        ed25519_private_pem=(keys_dir / f"{key_id}.ed25519.key").read_text(encoding="utf-8"),
        ed25519_public_pem=(keys_dir / f"{key_id}.ed25519.pub").read_text(encoding="utf-8"),
        mldsa65_private_pem=(keys_dir / f"{key_id}.mldsa65.key").read_text(encoding="utf-8"),
        mldsa65_public_pem=(keys_dir / f"{key_id}.mldsa65.pub").read_text(encoding="utf-8"),
    )
    envelope = sign_payload(payload, pair)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(envelope.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(f"Signed {kind} with Ed25519 + ML-DSA-65 -> {out_path}")
    return 0


def _cmd_verify(envelope_path: Path, keyring_path: Path, kind: str) -> int:
    keyring = TrustedKeyRing.from_json(keyring_path.read_text(encoding="utf-8"))
    envelope = SignedManifestEnvelope.model_validate_json(envelope_path.read_text(encoding="utf-8"))
    if kind == "catalog":
        index = verify_channel_index(envelope, keyring)
        print(f"Verified catalog with {len(index.releases)} release(s)")
    else:
        manifest = verify_release_manifest(envelope, keyring)
        print(f"Verified release manifest v{manifest.version} ({manifest.channel})")
    return 0


def _build_docker_updater(args: argparse.Namespace) -> ReleaseUpdater:
    default_key = args.database.parent / ".secret_key"
    key_file = (
        args.key_file
        if args.key_file is not None
        else (default_key if default_key.is_file() else None)
    )
    cfg = DockerUpdaterConfig(
        compose_project=args.compose_project,
        compose_file=args.compose_file,
        database_path=args.database,
        encryption_key_file=key_file,
        api_base_url=args.api_url,
        mcp_base_url=args.mcp_url,
        ui_base_url=args.ui_url,
        env_override_file=args.env_override_file,
    )
    return ReleaseUpdater(DockerComposeRuntimeBackend(cfg), args.state_dir)


def _add_runtime_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--compose-project", default="polyweb")
    parser.add_argument("--compose-file", type=Path, default=Path("compose.yaml"))
    parser.add_argument("--database", type=Path, default=Path("/data/polyweb.db"))
    parser.add_argument("--key-file", type=Path, default=None)
    parser.add_argument("--env-override-file", type=Path, default=None)
    parser.add_argument("--api-url", default="http://127.0.0.1:8001")
    parser.add_argument("--mcp-url", default="http://127.0.0.1:8000")
    parser.add_argument("--ui-url", default="http://127.0.0.1:3000")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polyweb-updater", description="Polyweb host updater CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    kg = sub.add_parser("keygen", help="generate a hybrid Ed25519 + ML-DSA-65 signing keypair")
    kg.add_argument("--key-id", required=True)
    kg.add_argument("--out-dir", type=Path, required=True)

    sg = sub.add_parser("sign-manifest", help="sign a release manifest or channel catalog")
    sg.add_argument("--manifest", type=Path, required=True)
    sg.add_argument("--keys-dir", type=Path, required=True)
    sg.add_argument("--key-id", required=True)
    sg.add_argument("--out", type=Path, required=True)
    sg.add_argument("--kind", choices=["manifest", "catalog"], default="catalog")

    vf = sub.add_parser("verify-manifest", help="verify a signed manifest or catalog envelope")
    vf.add_argument("--envelope", type=Path, required=True)
    vf.add_argument("--keyring", type=Path, required=True)
    vf.add_argument("--kind", choices=["manifest", "catalog"], default="catalog")

    pl = sub.add_parser("plan", help="resolve the ordered upgrade path against a signed catalog")
    _add_runtime_args(pl)
    pl.add_argument("--catalog", required=True, help="local path or https:// URL to signed catalog")
    pl.add_argument("--keyring", type=Path, required=True)
    pl.add_argument("--channel", choices=["stable", "beta", "nightly"], default=None)
    pl.add_argument("--target", default=None)

    ap = sub.add_parser("apply", help="execute a verified ordered upgrade")
    _add_runtime_args(ap)
    ap.add_argument("--catalog", required=True, help="local path or https:// URL to signed catalog")
    ap.add_argument("--keyring", type=Path, required=True)
    ap.add_argument("--channel", choices=["stable", "beta", "nightly"], default=None)
    ap.add_argument("--target", default=None)
    ap.add_argument("--actor", default="cli-operator")

    rc = sub.add_parser("reconcile", help="reconcile an interrupted job after host restart")
    _add_runtime_args(rc)

    ch = sub.add_parser("clear-halt", help="acknowledge an operator-required halt gate")
    _add_runtime_args(ch)

    sv = sub.add_parser("serve", help="run the local host updater HTTP/Unix-socket service")
    _add_runtime_args(sv)
    sv.add_argument("--catalog", required=True, help="local path or https:// URL to signed catalog")
    sv.add_argument("--keyring", type=Path, required=True)
    sv.add_argument(
        "--hmac-secret",
        default=None,
        help="HMAC secret (prefer --hmac-secret-file or POLYWEB_UPDATER_HMAC_SECRET)",
    )
    sv.add_argument(
        "--hmac-secret-file",
        type=Path,
        default=None,
        help="path to a file containing the updater HMAC secret",
    )
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8299)
    return parser


def _cmd_clear_halt(updater: ReleaseUpdater) -> int:
    cleared = updater.clear_operator_halt()
    print(cleared.model_dump_json(indent=2) if cleared else "No halted job.")
    return 0


def _cmd_reconcile(updater: ReleaseUpdater) -> int:
    reconciled = updater.reconcile_on_startup()
    print(reconciled.model_dump_json(indent=2) if reconciled else "No active job.")
    return 1 if reconciled and reconciled.status == "halted_operator_required" else 0


def _cmd_plan(updater: ReleaseUpdater, args: argparse.Namespace) -> int:
    catalog = _load_verified_catalog(args.catalog, args.keyring)
    plan = updater.plan_upgrade(catalog, target_version=args.target, channel=args.channel)
    print(plan.model_dump_json(indent=2))
    return 0


def _cmd_apply(updater: ReleaseUpdater, args: argparse.Namespace) -> int:
    reconciled = updater.reconcile_on_startup()
    if reconciled and reconciled.status == "halted_operator_required":
        print("Deployment is halted pending operator recovery.", file=sys.stderr)
        return 1
    catalog = _load_verified_catalog(args.catalog, args.keyring)
    plan = updater.plan_upgrade(catalog, target_version=args.target, channel=args.channel)
    job, _, should_execute = updater.create_job(plan, requested_by=args.actor)
    result = updater.execute_job(job.job_id) if should_execute else job
    print(result.model_dump_json(indent=2))
    return 0 if result.status == "completed" else 1


def _resolve_hmac_secret(args: argparse.Namespace) -> str:
    if args.hmac_secret is not None and args.hmac_secret_file is not None:
        raise UpdaterError("specify only one of --hmac-secret or --hmac-secret-file")
    if args.hmac_secret_file is not None:
        raw = args.hmac_secret_file.read_text(encoding="utf-8").strip()
    elif args.hmac_secret is not None:
        raw = str(args.hmac_secret)
    else:
        raw = os.environ.get(HMAC_SECRET_ENV_VAR, "").strip()
    try:
        return validate_hmac_secret(raw)
    except ValueError as error:
        raise UpdaterError(
            f"{error} (set {HMAC_SECRET_ENV_VAR}, --hmac-secret-file, or --hmac-secret)"
        ) from error


def _cmd_serve(updater: ReleaseUpdater, args: argparse.Namespace) -> int:
    secret = _resolve_hmac_secret(args)
    updater.reconcile_on_startup()
    import uvicorn

    app = build_updater_app(
        updater,
        hmac_secret=secret,
        load_catalog=lambda: _load_verified_catalog(args.catalog, args.keyring),
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def _run_runtime_command(args: argparse.Namespace) -> int:
    updater = _build_docker_updater(args)
    dispatch: dict[str, Callable[[], int]] = {
        "clear-halt": lambda: _cmd_clear_halt(updater),
        "reconcile": lambda: _cmd_reconcile(updater),
        "plan": lambda: _cmd_plan(updater, args),
        "apply": lambda: _cmd_apply(updater, args),
        "serve": lambda: _cmd_serve(updater, args),
    }
    return dispatch[args.command]()


def _run(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "keygen":
            return _cmd_keygen(args.key_id, args.out_dir)
        if args.command == "sign-manifest":
            return _cmd_sign(args.manifest, args.keys_dir, args.key_id, args.out, args.kind)
        if args.command == "verify-manifest":
            return _cmd_verify(args.envelope, args.keyring, args.kind)
        return _run_runtime_command(args)
    except (ManifestSignatureError, UpgradePlanError, UpdaterError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1


def main() -> None:
    """Entrypoint for ``polyweb-updater``."""

    raise SystemExit(_run())


if __name__ == "__main__":
    main()
