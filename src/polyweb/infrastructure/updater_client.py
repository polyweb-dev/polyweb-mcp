"""Signed IPC client and HMAC authentication for API <-> host updater calls."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from urllib.parse import urlsplit

import httpx

from polyweb.models.release import (
    PublishedChannel,
    StartUpdateRequest,
    StartUpdateResponse,
    UpdateJobRecord,
    UpgradePlan,
)

HMAC_TIMESTAMP_HEADER = "X-Polyweb-Updater-Timestamp"
HMAC_NONCE_HEADER = "X-Polyweb-Updater-Nonce"
HMAC_SIGNATURE_HEADER = "X-Polyweb-Updater-Signature"
HMAC_ACTOR_HEADER = "X-Polyweb-Updater-Actor"
MAX_CLOCK_SKEW_SECONDS = 60
MIN_HMAC_SECRET_LENGTH = 32


class UpdaterClientError(RuntimeError):
    """Raised when the host updater cannot be reached or rejects a request."""

    def __init__(self, message: str, *, status_code: int = 503) -> None:
        super().__init__(message)
        self.status_code = status_code


def validate_hmac_secret(secret: str) -> str:
    """Validate that an updater HMAC secret is non-empty and meets minimum length."""

    if not secret or not secret.strip() or len(secret) < MIN_HMAC_SECRET_LENGTH:
        raise ValueError(
            f"updater HMAC secret must be at least {MIN_HMAC_SECRET_LENGTH} characters"
        )
    return secret


class ReplayCache:
    """Thread-safe TTL-bounded cache rejecting replayed HMAC nonces."""

    def __init__(self, *, max_entries: int = 10_000) -> None:
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def check_and_record(self, nonce: str, *, now: int, expires_at: int) -> bool:
        """Return ``True`` if ``nonce`` is fresh and recorded, ``False`` if replayed."""

        with self._lock:
            expired = [key for key, exp in self._seen.items() if exp < now]
            for key in expired:
                del self._seen[key]
            if nonce in self._seen:
                return False
            if len(self._seen) >= self._max_entries:
                del self._seen[next(iter(self._seen))]
            self._seen[nonce] = expires_at
            return True


_DEFAULT_REPLAY_CACHE = ReplayCache()


def _signing_message(
    method: str, path: str, timestamp: str, nonce: str, actor: str, body: bytes
) -> bytes:
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{actor}\n{body_hash}".encode()


def _validate_auth_headers(
    *,
    timestamp_header: str | None,
    nonce_header: str | None,
    actor_header: str | None,
    signature_header: str | None,
    current_time: int,
    max_skew_seconds: int,
) -> tuple[int, str, str, str, str]:
    if not timestamp_header or not nonce_header or not actor_header or not signature_header:
        raise UpdaterClientError("missing updater authentication headers", status_code=401)
    if (
        len(nonce_header) < 16
        or len(nonce_header) > 128
        or "\n" in nonce_header
        or "\r" in nonce_header
    ):
        raise UpdaterClientError("invalid updater nonce header", status_code=401)
    try:
        ts_val = int(timestamp_header)
    except ValueError as error:
        raise UpdaterClientError("invalid updater timestamp header", status_code=401) from error
    if abs(current_time - ts_val) > max_skew_seconds:
        raise UpdaterClientError(
            "updater request timestamp outside allowed window", status_code=401
        )
    return ts_val, timestamp_header, nonce_header, actor_header, signature_header


def sign_updater_request(
    *,
    secret: str,
    method: str,
    path: str,
    actor: str,
    body: bytes = b"",
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Build HMAC-SHA256 authentication headers for one API -> host updater call."""

    validate_hmac_secret(secret)
    ts = str(int(time.time()) if timestamp is None else timestamp)
    req_nonce = secrets.token_hex(16) if nonce is None else nonce
    message = _signing_message(method, path, ts, req_nonce, actor, body)
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return {
        HMAC_TIMESTAMP_HEADER: ts,
        HMAC_NONCE_HEADER: req_nonce,
        HMAC_ACTOR_HEADER: actor,
        HMAC_SIGNATURE_HEADER: signature,
    }


def verify_updater_request(
    *,
    secret: str,
    method: str,
    path: str,
    timestamp_header: str | None,
    nonce_header: str | None,
    actor_header: str | None,
    signature_header: str | None,
    body: bytes = b"",
    now: int | None = None,
    max_skew_seconds: int = MAX_CLOCK_SKEW_SECONDS,
    replay_cache: ReplayCache | None = None,
) -> str:
    """Verify HMAC-SHA256 headers, enforce nonce replay protection, and return the actor id."""

    validate_hmac_secret(secret)
    current_time = int(time.time()) if now is None else now
    ts_val, ts_raw, nonce, actor, signature = _validate_auth_headers(
        timestamp_header=timestamp_header,
        nonce_header=nonce_header,
        actor_header=actor_header,
        signature_header=signature_header,
        current_time=current_time,
        max_skew_seconds=max_skew_seconds,
    )
    expected = hmac.new(
        secret.encode("utf-8"),
        _signing_message(method, path, ts_raw, nonce, actor, body),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise UpdaterClientError("invalid updater HMAC signature", status_code=401)
    cache = _DEFAULT_REPLAY_CACHE if replay_cache is None else replay_cache
    if not cache.check_and_record(nonce, now=current_time, expires_at=ts_val + max_skew_seconds):
        raise UpdaterClientError("replayed updater request nonce", status_code=401)
    return actor


def _build_client(updater_url: str, timeout: float) -> tuple[httpx.AsyncClient, str]:
    if updater_url.startswith("unix://"):
        socket_path = updater_url.removeprefix("unix://")
        transport = httpx.AsyncHTTPTransport(uds=socket_path)
        return httpx.AsyncClient(
            transport=transport, base_url="http://localhost", timeout=timeout
        ), ""
    parsed = urlsplit(updater_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    prefix = parsed.path.rstrip("/")
    return httpx.AsyncClient(base_url=base, timeout=timeout), prefix


class UpdaterClient:
    """HTTP/Unix-socket client connecting the API control plane to ``polyweb-updater``."""

    def __init__(self, updater_url: str, hmac_secret: str, *, timeout: float = 15.0) -> None:
        self._updater_url = updater_url.strip()
        self._secret = validate_hmac_secret(hmac_secret)
        self._timeout = timeout

    async def _request(
        self,
        method: str,
        path: str,
        *,
        actor: str,
        body: bytes = b"",
    ) -> httpx.Response:
        client, prefix = _build_client(self._updater_url, self._timeout)
        full_path = f"{prefix}{path}"
        headers = sign_updater_request(
            secret=self._secret,
            method=method,
            path=full_path,
            actor=actor,
            body=body,
        )
        headers["Content-Type"] = "application/json"
        try:
            async with client:
                response = await client.request(method, full_path, content=body, headers=headers)
        except httpx.HTTPError as error:
            raise UpdaterClientError(
                f"host updater unreachable: {error}", status_code=503
            ) from error
        if response.status_code >= 400:
            detail = response.text.strip() or f"updater error ({response.status_code})"
            raise UpdaterClientError(detail, status_code=response.status_code)
        return response

    async def fetch_plan(
        self,
        *,
        actor: str,
        channel: PublishedChannel | None = None,
        target_version: str | None = None,
    ) -> tuple[str | None, UpgradePlan | None, UpdateJobRecord | None]:
        """Ask the host updater to verify the signed catalog and resolve an upgrade plan."""

        import json

        payload = json.dumps({"channel": channel, "target_version": target_version}).encode("utf-8")
        response = await self._request("POST", "/_updater/internal/plan", actor=actor, body=payload)
        data = response.json()
        available = data.get("available_version")
        plan = UpgradePlan.model_validate(data["plan"]) if data.get("plan") else None
        active = (
            UpdateJobRecord.model_validate(data["active_job"]) if data.get("active_job") else None
        )
        return (str(available) if available is not None else None, plan, active)

    async def start_update(
        self,
        request: StartUpdateRequest,
        *,
        actor: str,
    ) -> StartUpdateResponse:
        """Request the host updater to acquire its lock and start an ordered upgrade."""

        body = request.model_dump_json().encode("utf-8")
        response = await self._request("POST", "/_updater/internal/jobs", actor=actor, body=body)
        return StartUpdateResponse.model_validate(response.json())


__all__ = [
    "HMAC_ACTOR_HEADER",
    "HMAC_NONCE_HEADER",
    "HMAC_SIGNATURE_HEADER",
    "HMAC_TIMESTAMP_HEADER",
    "MAX_CLOCK_SKEW_SECONDS",
    "MIN_HMAC_SECRET_LENGTH",
    "ReplayCache",
    "UpdaterClient",
    "UpdaterClientError",
    "sign_updater_request",
    "validate_hmac_secret",
    "verify_updater_request",
]
