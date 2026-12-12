"""Shared async HTTP client for Polyweb CLIs and Admin MCP."""

import asyncio
import os
import re
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, Final, Self

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from polyweb.infrastructure import client_credentials as creds
from polyweb.infrastructure.observability_asgi import TRACE_HEADER
from polyweb.models.client import ClientErrorCode, ClientErrorPayload, StoredSession, TokenPair
from polyweb.models.contracts import FetchRequest, FetchResponse, SearchRequest, SearchResponse
from polyweb.models.projects import SystemAccessRead
from polyweb.models.users import UserAccount
from polyweb.services.execution_forward import DEADLINE_HEADER

REFRESH_SKEW_SECONDS: Final[int] = 30
_ADMIN_KEY_MSG: Final[str] = (
    "project API keys cannot be used for admin operations; authenticate with a human account"
)
_FS_LIVE_RE: Final[re.Pattern[str]] = re.compile(r"\bfs_live_[A-Za-z0-9_-]+\b")
_BEARER_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_E = ClientErrorCode
_STATUS_CODES: Final[dict[int, ClientErrorCode]] = {
    400: _E.VALIDATION_ERROR,
    401: _E.UNAUTHENTICATED,
    402: _E.PAYMENT_REQUIRED,
    403: _E.FORBIDDEN,
    404: _E.NOT_FOUND,
    409: _E.CONFLICT,
    413: _E.VALIDATION_ERROR,
    422: _E.VALIDATION_ERROR,
    429: _E.RATE_LIMITED,
    502: _E.UPSTREAM_UNAVAILABLE,
    503: _E.SERVICE_UNAVAILABLE,
}


class PolywebClientError(RuntimeError):
    """Structured, secret-safe error raised by :class:`PolywebApiClient`."""

    def __init__(self, payload: ClientErrorPayload) -> None:
        super().__init__(payload.detail)
        self.payload = payload


def redact_secrets(text: str) -> str:
    return _BEARER_RE.sub("Bearer [REDACTED]", _FS_LIVE_RE.sub("[REDACTED]", text))


def _fail(code: ClientErrorCode, detail: str, *, retryable: bool = False) -> PolywebClientError:
    return PolywebClientError(ClientErrorPayload(code=code, detail=detail, retryable=retryable))


def _s(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _extract_error(body: dict[str, Any], fallback: str) -> tuple[str, str | None, str | None]:
    prov, scode, raw = _s(body.get("provider")), _s(body.get("code")), body.get("detail")
    if isinstance(raw, str):
        return redact_secrets(raw.strip()) or fallback, scode, prov
    if isinstance(raw, dict):
        scode = _s(raw.get("code")) or scode
        prov = _s(raw.get("provider")) or prov
        msg = raw.get("message") or raw.get("detail") or scode
        return (redact_secrets(str(msg).strip()) if msg else fallback), scode, prov
    if isinstance(raw, list):
        parts = [
            f"{'.'.join(str(p) for p in x['loc'])}: {x['msg']}"
            if isinstance(x.get("loc"), list)
            else str(x["msg"])
            for x in raw
            if isinstance(x, dict) and x.get("msg") is not None
        ]
        return (redact_secrets("; ".join(parts)) if parts else fallback), scode, prov
    alt = body.get("message") or body.get("error")
    return (redact_secrets(str(alt).strip()) if alt else fallback), scode, prov


def _error_from_response(resp: httpx.Response) -> PolywebClientError:
    st = resp.status_code
    code = _STATUS_CODES.get(st) or (
        _E.TRANSPORT_ERROR
        if 300 <= st < 400
        else (_E.SERVER_ERROR if st >= 500 else _E.VALIDATION_ERROR)
    )
    scode: str | None = None
    prov: str | None = None
    if 300 <= st < 400:
        detail = "unexpected redirect response from API"
    else:
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            detail, scode, prov = _extract_error(body, f"HTTP {st}")
        else:
            detail = redact_secrets(resp.text.strip())[:300] or f"HTTP {st}"
    ra = _s(resp.headers.get("retry-after"))
    retry_after = int(ra) if ra and ra.isascii() and ra.isdigit() else None
    return PolywebClientError(
        ClientErrorPayload(
            code=code,
            detail=detail,
            status_code=st,
            provider=prov,
            server_code=scode,
            retryable=st == 429 or st >= 500,
            retry_after_s=retry_after,
            trace_id=_s(resp.headers.get(TRACE_HEADER)),
        )
    )


def _decode_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError as exc:
        raise PolywebClientError(
            ClientErrorPayload(
                code=_E.INVALID_RESPONSE,
                detail="API returned invalid JSON",
                status_code=resp.status_code,
                trace_id=_s(resp.headers.get(TRACE_HEADER)),
            )
        ) from exc


def _validate[ModelT: BaseModel](model_cls: type[ModelT], data: Any) -> ModelT:
    try:
        return model_cls.model_validate(data)
    except ValidationError as exc:
        raise _fail(
            _E.INVALID_RESPONSE, f"API returned an invalid {model_cls.__name__} payload"
        ) from exc


class PolywebApiClient:
    """Shared async HTTP client for Polyweb auth, health, execution, and admin APIs."""

    def __init__(
        self,
        base_url: str,
        *,
        bearer_token: SecretStr | None = None,
        credential_store: creds.FileCredentialStore | None = None,
        profile_name: str | None = None,
        prefer_api_key: bool = False,
        allow_insecure_http: bool = False,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.base_url = creds.validate_api_base_url(
            base_url, allow_insecure_http=allow_insecure_http
        )
        self._bearer_token, self._store, self._prefer_api_key = (
            bearer_token,
            credential_store,
            prefer_api_key,
        )
        self._profile = profile_name or (
            credential_store.active_profile_name()
            if credential_store
            else creds.DEFAULT_PROFILE_NAME
        )
        self._environ = environ
        self._now: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._refresh_lock = asyncio.Lock()
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
            transport=transport,
            headers={"Accept": "application/json"},
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @asynccontextmanager
    async def _store_lock(self) -> AsyncGenerator[creds.FileCredentialStore]:
        if self._store is None:
            raise _fail(_E.UNAUTHENTICATED, "refresh requires a profile session store")
        async with self._refresh_lock:
            cm = self._store.refresh_lock(self._profile)
            await asyncio.to_thread(cm.__enter__)
            try:
                yield self._store
            finally:
                cm.__exit__(None, None, None)

    def _resolve_auth(
        self, *, require_human: bool
    ) -> tuple[SecretStr | None, SecretStr | None, bool, bool]:
        """Return ``(token, refresh_token, is_profile_session, needs_proactive_refresh)``."""
        if self._bearer_token is not None:
            if require_human and creds.is_project_api_key(self._bearer_token.get_secret_value()):
                raise _fail(_E.UNAUTHENTICATED, _ADMIN_KEY_MSG)
            return self._bearer_token, None, False, False
        env = os.environ if self._environ is None else self._environ
        session = self._store.load_session(self._profile) if self._store else None
        if self._prefer_api_key:
            env_key = (env.get(creds.ENV_API_KEY) or "").strip()
            key = SecretStr(env_key) if env_key else (session.api_key if session else None)
            if key is not None:
                if require_human:
                    raise _fail(_E.UNAUTHENTICATED, _ADMIN_KEY_MSG)
                return key, None, False, False
        if env_tok := (env.get(creds.ENV_ADMIN_TOKEN) or "").strip():
            if require_human and creds.is_project_api_key(env_tok):
                raise _fail(_E.UNAUTHENTICATED, _ADMIN_KEY_MSG)
            return SecretStr(env_tok), None, False, False
        return self._resolve_session(session, require_human)

    def _resolve_session(
        self, session: StoredSession | None, require_human: bool
    ) -> tuple[SecretStr | None, SecretStr | None, bool, bool]:
        if session is None or (session.access_token is None and session.refresh_token is None):
            raise _fail(_E.UNAUTHENTICATED, "not authenticated; login or provide credentials")
        if (
            require_human
            and session.access_token
            and creds.is_project_api_key(session.access_token.get_secret_value())
        ):
            raise _fail(_E.UNAUTHENTICATED, _ADMIN_KEY_MSG)
        skew = self._now() + timedelta(seconds=REFRESH_SKEW_SECONDS)
        expiring = session.access_expires_at is not None and session.access_expires_at <= skew
        proactive = session.refresh_token is not None and (session.access_token is None or expiring)
        return session.access_token, session.refresh_token, True, proactive

    def _build_session(
        self, pair: TokenPair, existing: StoredSession | None, email: str | None = None
    ) -> StoredSession:
        now = self._now()
        return StoredSession(
            access_token=pair.access_token,
            refresh_token=pair.refresh_token,
            access_expires_at=now + timedelta(seconds=pair.expires_in),
            refresh_expires_at=now + timedelta(seconds=pair.refresh_expires_in),
            api_key=existing.api_key if existing else None,
            user_email=email or (existing.user_email if existing else None),
            updated_at=now,
        )

    async def _send(
        self, method: str, path: str, headers: Mapping[str, str], kw: dict[str, Any]
    ) -> httpx.Response:
        try:
            return await self._client.request(
                method, path, headers=headers, follow_redirects=False, **kw
            )
        except httpx.TimeoutException as exc:
            raise _fail(_E.TRANSPORT_ERROR, "request timed out", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise _fail(
                _E.TRANSPORT_ERROR,
                redact_secrets(str(exc)) or "HTTP transport error",
                retryable=True,
            ) from exc

    async def _rotate(
        self, *, expected_refresh: str | None
    ) -> tuple[StoredSession, TokenPair | None]:
        if self._bearer_token is not None:
            raise _fail(_E.UNAUTHENTICATED, "refresh requires a profile session store")
        async with self._store_lock() as store:
            cur = store.load_session(self._profile)
            if cur is None or cur.refresh_token is None:
                raise _fail(_E.UNAUTHENTICATED, "no refresh token available; please login again")
            cur_ref = cur.refresh_token.get_secret_value()
            if (
                expected_refresh is not None
                and cur_ref != expected_refresh
                and cur.access_token is not None
            ):
                return cur, None
            resp = await self._send(
                "POST", "/auth/jwt/refresh", {"Authorization": f"Bearer {cur_ref}"}, {}
            )
            if not (200 <= resp.status_code < 300):
                if resp.status_code == 401:
                    store.clear_session(self._profile, clear_api_key=False)
                raise _error_from_response(resp)
            pair = _validate(TokenPair, _decode_json(resp))
            updated = self._build_session(pair, cur)
            store.save_session(self._profile, updated)
            return updated, pair

    async def _auth_header(self, *, require_human: bool) -> tuple[str, str | None]:
        tok, ref, is_sess, proactive = self._resolve_auth(require_human=require_human)
        if proactive and ref is not None:
            refreshed, _ = await self._rotate(expected_refresh=ref.get_secret_value())
            if refreshed.access_token is None:
                raise _fail(_E.UNAUTHENTICATED, "refresh did not yield an access token")
            return f"Bearer {refreshed.access_token.get_secret_value()}", None
        if tok is None:
            raise _fail(_E.UNAUTHENTICATED, "not authenticated; login or provide credentials")
        return f"Bearer {tok.get_secret_value()}", (
            ref.get_secret_value() if is_sess and ref else None
        )

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        form_body: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        authenticated: bool = True,
        require_human_auth: bool = False,
        allow_empty: bool = False,
    ) -> Any:
        if (
            not path.startswith("/")
            or path.startswith("//")
            or any(ord(c) < 32 or ord(c) == 127 for c in path)
        ):
            raise ValueError("request path must be a single-leading-slash relative API path")
        hdrs = dict(headers) if headers else {}
        kw: dict[str, Any] = {"params": params, "json": json_body, "data": form_body}
        retry_ref: str | None = None
        if authenticated:
            hdrs["Authorization"], retry_ref = await self._auth_header(
                require_human=require_human_auth
            )
        resp = await self._send(method, path, hdrs, kw)
        if resp.status_code == 401 and retry_ref is not None:
            refreshed, _ = await self._rotate(expected_refresh=retry_ref)
            if refreshed.access_token is not None:
                hdrs["Authorization"] = f"Bearer {refreshed.access_token.get_secret_value()}"
                resp = await self._send(method, path, hdrs, kw)
        if not (200 <= resp.status_code < 300):
            raise _error_from_response(resp)
        if resp.status_code == 204 or (allow_empty and not resp.content):
            return None
        return _decode_json(resp)

    async def health(self) -> dict[str, Any]:
        return _expect_dict(await self.request_json("GET", "/health", authenticated=False))

    async def ready(self) -> dict[str, Any]:
        return _expect_dict(await self.request_json("GET", "/health/ready", authenticated=False))

    async def login(self, email: str, password: str, *, persist: bool = True) -> TokenPair:
        raw = await self.request_json(
            "POST",
            "/auth/jwt/login",
            form_body={"username": email, "password": password},
            authenticated=False,
        )
        pair = _validate(TokenPair, raw)
        if persist and self._store is not None:
            async with self._store_lock() as store:
                store.save_session(
                    self._profile,
                    self._build_session(pair, store.load_session(self._profile), email),
                )
        return pair

    async def refresh(self) -> TokenPair:
        _, pair = await self._rotate(expected_refresh=None)
        if pair is None:
            raise _fail(_E.UNAUTHENTICATED, "refresh did not yield a token pair")
        return pair

    async def logout(self, *, clear_local: bool = True) -> None:
        try:
            await self.request_json(
                "POST", "/auth/jwt/logout", require_human_auth=True, allow_empty=True
            )
        except PolywebClientError as exc:
            if exc.payload.status_code != 401:
                raise
        if clear_local and self._store is not None:
            async with self._store_lock() as store:
                store.clear_session(self._profile, clear_api_key=False)

    async def whoami(self) -> UserAccount:
        return _validate(
            UserAccount, await self.request_json("GET", "/users/me", require_human_auth=True)
        )

    async def system_access(self) -> SystemAccessRead:
        return _validate(
            SystemAccessRead,
            await self.request_json("GET", "/api/v1/system/access", require_human_auth=True),
        )

    async def _exec[RespT: BaseModel](
        self, path: str, request: BaseModel, model_cls: type[RespT], deadline_ms: int | None
    ) -> RespT:
        headers = {DEADLINE_HEADER: str(deadline_ms)} if deadline_ms is not None else None
        payload = request.model_dump(mode="json", by_alias=True, exclude_none=True)
        return _validate(
            model_cls, await self.request_json("POST", path, json_body=payload, headers=headers)
        )

    async def search(
        self, request: SearchRequest, *, deadline_ms: int | None = None
    ) -> SearchResponse:
        return await self._exec("/search", request, SearchResponse, deadline_ms)

    async def fetch(
        self, request: FetchRequest, *, deadline_ms: int | None = None
    ) -> FetchResponse:
        return await self._exec("/fetch", request, FetchResponse, deadline_ms)


def _expect_dict(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _fail(_E.INVALID_RESPONSE, "API returned a non-object JSON payload")
    return data
