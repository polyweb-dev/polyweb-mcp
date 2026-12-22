"""Shared async HTTP client for Polyweb CLIs and Admin MCP."""

import asyncio
import os
import re
import threading
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Self
from weakref import WeakKeyDictionary

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from polyweb.infrastructure import client_credentials as creds
from polyweb.infrastructure.observability_asgi import TRACE_HEADER
from polyweb.models.client import ClientErrorCode, ClientErrorPayload, StoredSession, TokenPair
from polyweb.models.contracts import FetchRequest, FetchResponse, SearchRequest, SearchResponse
from polyweb.models.projects import SystemAccessRead
from polyweb.models.result_replay import ReplayView, ResultReplayResponse, is_valid_request_id
from polyweb.models.users import UserAccount
from polyweb.services.execution_forward import DEADLINE_HEADER

REFRESH_SKEW_SECONDS: Final[int] = 30
_ADMIN_KEY_MSG: Final[str] = (
    "project API keys cannot be used for admin operations; authenticate with a human account"
)
_FS_LIVE_RE = re.compile(r"fs_live_[A-Za-z0-9_-]+")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
_BAD_PCT_RE = re.compile(r"%2[ef]|%5c", re.IGNORECASE)
_E = ClientErrorCode
_STATUS_CODES: Final[dict[int, ClientErrorCode]] = {
    401: _E.UNAUTHENTICATED,
    402: _E.PAYMENT_REQUIRED,
    403: _E.FORBIDDEN,
    404: _E.NOT_FOUND,
    409: _E.CONFLICT,
    429: _E.RATE_LIMITED,
    502: _E.UPSTREAM_UNAVAILABLE,
    503: _E.SERVICE_UNAVAILABLE,
}
_LockMap = WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Path, asyncio.Lock]]
_LOOP_LOCKS: _LockMap = WeakKeyDictionary()


class PolywebClientError(RuntimeError):
    def __init__(self, payload: ClientErrorPayload) -> None:
        super().__init__(payload.detail)
        self.payload = payload


def redact_secrets(text: str) -> str:
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", _FS_LIVE_RE.sub("[REDACTED]", text))
    return _JWT_RE.sub("[REDACTED]", cleaned)


def _fail(code: ClientErrorCode, detail: str, *, retryable: bool = False) -> PolywebClientError:
    return PolywebClientError(ClientErrorPayload(code=code, detail=detail, retryable=retryable))


def _s(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _validate_path(path: str) -> str:
    bad = not path.startswith("/") or path.startswith("//") or _CTRL_RE.search(path)
    if bad or re.search(r"[\s?#\\]", path) or _BAD_PCT_RE.search(path):
        raise ValueError("request path must be a normalized relative API path")
    if any(seg in {".", ".."} for seg in path.split("/")):
        raise ValueError("request path must not contain dot-segments")
    return path


def _parse_token(raw: str) -> SecretStr | None:
    if _CTRL_RE.search(raw) or not (s := raw.strip()) or re.search(r"\s", s) or not s.isascii():
        return None
    return SecretStr(s)


def _env_token(env: Mapping[str, str], var: str) -> SecretStr | None:
    if (raw := env.get(var)) is None or not raw.strip(" \t"):
        return None
    if (cleaned := _parse_token(raw)) is None:
        raise _fail(_E.UNAUTHENTICATED, f"invalid credential value in {var}")
    return cleaned


def _check_human(tok: SecretStr, require_human: bool, *, is_key: bool = False) -> SecretStr:
    if require_human and (is_key or creds.is_project_api_key(tok.get_secret_value())):
        raise _fail(_E.UNAUTHENTICATED, _ADMIN_KEY_MSG)
    return tok


async def _run_shielded[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    task, cancelled = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs)), False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        with suppress(BaseException):
            task.result()
        raise asyncio.CancelledError
    return task.result()


async def _acquire_lock_safe(
    store: creds.FileCredentialStore, profile: str
) -> creds.LockHandle | None:
    handoff, cancelled = threading.Lock(), False
    handles: list[creds.LockHandle] = []

    def _acquire() -> creds.LockHandle | None:
        if (h := store.acquire_lock(profile)) is None:
            return None
        with handoff:
            if not cancelled:
                handles.append(h)
                return h
        store.release_lock(h)
        return None

    try:
        return await asyncio.to_thread(_acquire)
    except BaseException:
        with handoff:
            cancelled = True
            leaked = handles.pop() if handles else None
        if leaked is not None:
            store.release_lock(leaked)
        raise


def _extract_error(body: dict[str, Any], fallback: str) -> tuple[str, str | None, str | None]:
    prov, scode, raw = _s(body.get("provider")), _s(body.get("code")), body.get("detail")
    if isinstance(raw, str):
        return redact_secrets(raw.strip()) or fallback, scode, prov
    if isinstance(raw, dict):
        scode, prov = _s(raw.get("code")) or scode, _s(raw.get("provider")) or prov
        msg = raw.get("message") or raw.get("detail") or scode
        return (redact_secrets(str(msg).strip()) if msg else fallback), scode, prov
    if isinstance(raw, list):
        parts = [
            f"{'.'.join(str(p) for p in x['loc'])}: {x['msg']}"
            if isinstance(x.get("loc"), list) and x["loc"]
            else str(x["msg"])
            for x in raw
            if isinstance(x, dict) and x.get("msg") is not None
        ]
        return (redact_secrets("; ".join(parts)) if parts else fallback), scode, prov
    alt = body.get("message") or body.get("error") or body.get("status")
    return (redact_secrets(str(alt).strip()) if alt else fallback), scode, prov


def _error_from_response(resp: httpx.Response) -> PolywebClientError:
    st, scode, prov = resp.status_code, None, None
    fb = _E.SERVER_ERROR if st >= 500 else _E.VALIDATION_ERROR
    code = _E.TRANSPORT_ERROR if 300 <= st < 400 else _STATUS_CODES.get(st, fb)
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
    quota_exhausted_429 = st == 429 and scode == "quota_exhausted"
    if quota_exhausted_429:
        code = _E.PAYMENT_REQUIRED
    payload = ClientErrorPayload(
        code=code,
        detail=detail,
        status_code=st,
        provider=prov,
        server_code=scode,
        retryable=(st == 429 and not quota_exhausted_429) or st >= 500,
        retry_after_s=(
            None
            if quota_exhausted_429
            else (int(ra) if ra and ra.isascii() and ra.isdigit() else None)
        ),
        trace_id=_s(resp.headers.get(TRACE_HEADER)),
    )
    return PolywebClientError(payload)


def _decode_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        p = ClientErrorPayload(
            code=_E.INVALID_RESPONSE,
            detail="API returned invalid JSON",
            status_code=resp.status_code,
            trace_id=_s(resp.headers.get(TRACE_HEADER)),
        )
        raise PolywebClientError(p) from None


def _validate[T: BaseModel](cls: type[T], data: Any) -> T:
    try:
        return cls.model_validate(data)
    except ValidationError:
        raise _fail(_E.INVALID_RESPONSE, f"API returned invalid {cls.__name__} payload") from None


class PolywebApiClient:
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
        self._bearer_token = _parse_token(bearer_token.get_secret_value()) if bearer_token else None
        if bearer_token is not None and self._bearer_token is None:
            raise ValueError("bearer_token must be non-empty ASCII without control or whitespace")
        self._store, self._prefer_api_key = credential_store, prefer_api_key
        st = credential_store
        self._profile = profile_name or (
            st.active_profile_name() if st else creds.DEFAULT_PROFILE_NAME
        )
        self._environ, self._owns_client = environ, client is None
        self._now: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @asynccontextmanager
    async def _store_lock(self) -> AsyncGenerator[creds.FileCredentialStore]:
        if self._store is None:
            raise _fail(_E.UNAUTHENTICATED, "refresh requires a profile session store")
        store = self._store
        key = store.lock_path.parent.resolve() / store.lock_path.name
        lk = _LOOP_LOCKS.setdefault(asyncio.get_running_loop(), {}).setdefault(key, asyncio.Lock())
        async with lk:
            if (handle := await _acquire_lock_safe(store, self._profile)) is None:
                yield store
                return
            pending: list[creds.LockHandle] = [handle]

            def _rel() -> None:
                with suppress(IndexError):
                    store.release_lock(pending.pop())

            try:
                with store.hold_lock_context(handle[0]):
                    yield store
            finally:
                try:
                    await _run_shielded(_rel)
                finally:
                    _rel()

    async def _load_session(self) -> StoredSession | None:
        if self._store is None:
            return None
        return await asyncio.to_thread(self._store.load_session, self._profile)

    async def _resolve_auth(
        self, *, require_human: bool
    ) -> tuple[SecretStr | None, SecretStr | None, bool, bool]:
        if self._bearer_token is not None:
            return _check_human(self._bearer_token, require_human), None, False, False
        env = os.environ if self._environ is None else self._environ
        if self._prefer_api_key and (raw_key := _env_token(env, creds.ENV_API_KEY)):
            return _check_human(raw_key, require_human, is_key=True), None, False, False
        if env_tok := _env_token(env, creds.ENV_ADMIN_TOKEN):
            return _check_human(env_tok, require_human), None, False, False
        session = await self._load_session()
        if self._prefer_api_key and session and session.api_key is not None:
            return _check_human(session.api_key, require_human, is_key=True), None, False, False
        return self._resolve_session(session, require_human)

    def _resolve_session(
        self, session: StoredSession | None, require_human: bool
    ) -> tuple[SecretStr | None, SecretStr | None, bool, bool]:
        if session is None or (session.access_token is None and session.refresh_token is None):
            raise _fail(_E.UNAUTHENTICATED, "not authenticated; login or provide credentials")
        tok = session.access_token
        if require_human and tok and creds.is_project_api_key(tok.get_secret_value()):
            raise _fail(_E.UNAUTHENTICATED, _ADMIN_KEY_MSG)
        skew = self._now() + timedelta(seconds=REFRESH_SKEW_SECONDS)
        expiring = session.access_expires_at is not None and session.access_expires_at <= skew
        proactive = session.refresh_token is not None and (tok is None or expiring)
        return tok, session.refresh_token, True, proactive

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
        hdrs = dict(headers)
        if not any(k.lower() == "accept" for k in hdrs):
            hdrs["Accept"] = "application/json"
        try:
            return await self._client.request(
                method, f"{self.base_url}{path}", headers=hdrs, follow_redirects=False, **kw
            )
        except httpx.TimeoutException:
            raise _fail(_E.TRANSPORT_ERROR, "request timed out", retryable=True) from None
        except httpx.HTTPError as exc:
            msg = redact_secrets(str(exc)) or "HTTP transport error"
            raise _fail(_E.TRANSPORT_ERROR, msg, retryable=True) from None

    async def _rotate(
        self, *, expected_refresh: str | None
    ) -> tuple[StoredSession, TokenPair | None]:
        if self._bearer_token is not None:
            raise _fail(_E.UNAUTHENTICATED, "refresh requires a profile session store")
        async with self._store_lock() as store:
            cur = await asyncio.to_thread(store.load_session, self._profile)
            if cur is None or cur.refresh_token is None:
                raise _fail(_E.UNAUTHENTICATED, "no refresh token available; please login again")
            cur_ref = cur.refresh_token.get_secret_value()
            skew = self._now() + timedelta(seconds=REFRESH_SKEW_SECONDS)
            fresh = cur.access_expires_at is None or cur.access_expires_at > skew
            if expected_refresh and cur_ref != expected_refresh and cur.access_token and fresh:
                return cur, None
            auth = {"Authorization": f"Bearer {cur_ref}"}
            resp = await self._send("POST", "/auth/jwt/refresh", auth, {})
            if not (200 <= resp.status_code < 300):
                if resp.status_code == 401:
                    await _run_shielded(store.clear_session, self._profile, clear_api_key=False)
                raise _error_from_response(resp)
            pair = _validate(TokenPair, _decode_json(resp))
            updated = self._build_session(pair, cur)
            await _run_shielded(store.save_session, self._profile, updated)
            return updated, pair

    async def _auth_header(self, *, require_human: bool) -> tuple[str, str | None]:
        tok, ref, is_sess, proactive = await self._resolve_auth(require_human=require_human)
        if proactive and ref is not None:
            refreshed, _ = await self._rotate(expected_refresh=ref.get_secret_value())
            if refreshed.access_token is None:
                raise _fail(_E.UNAUTHENTICATED, "refresh did not yield an access token")
            return f"Bearer {refreshed.access_token.get_secret_value()}", None
        if tok is None:
            raise _fail(_E.UNAUTHENTICATED, "not authenticated; login or provide credentials")
        retry = ref.get_secret_value() if is_sess and ref else None
        return f"Bearer {tok.get_secret_value()}", retry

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
        validated = _validate_path(path)
        if json_body is not None and form_body is not None:
            raise ValueError("cannot specify both json_body and form_body")
        hdrs = dict(headers or {})
        if authenticated:
            hdrs = {k: v for k, v in hdrs.items() if k.lower() != "authorization"}
        kw: dict[str, Any] = {"params": params, "json": json_body, "data": form_body}
        retry_ref: str | None = None
        if authenticated:
            hdrs["Authorization"], retry_ref = await self._auth_header(
                require_human=require_human_auth
            )
        resp = await self._send(method, validated, hdrs, kw)
        if resp.status_code == 401 and retry_ref is not None:
            refreshed, _ = await self._rotate(expected_refresh=retry_ref)
            if refreshed.access_token is not None:
                hdrs["Authorization"] = f"Bearer {refreshed.access_token.get_secret_value()}"
                resp = await self._send(method, validated, hdrs, kw)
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
        f = {"username": email, "password": password}
        raw = await self.request_json("POST", "/auth/jwt/login", form_body=f, authenticated=False)
        pair = _validate(TokenPair, raw)
        if persist and self._store is not None:
            async with self._store_lock() as store:
                existing = await asyncio.to_thread(store.load_session, self._profile)
                updated = self._build_session(pair, existing, email)
                await _run_shielded(store.save_session, self._profile, updated)
        return pair

    async def refresh(self) -> TokenPair:
        if (pair := (await self._rotate(expected_refresh=None))[1]) is None:
            raise _fail(_E.UNAUTHENTICATED, "refresh did not yield a token pair")
        return pair

    async def logout(self, *, clear_local: bool = True) -> None:
        env = os.environ if self._environ is None else self._environ
        env_tok = (env.get(creds.ENV_ADMIN_TOKEN) or "").strip(" \t")
        uses_profile = self._bearer_token is None and not env_tok and self._store is not None
        try:
            await self.request_json(
                "POST", "/auth/jwt/logout", require_human_auth=True, allow_empty=True
            )
        except PolywebClientError as exc:
            if not (exc.payload.code is _E.UNAUTHENTICATED and exc.payload.status_code == 401):
                raise
        if clear_local and uses_profile:
            async with self._store_lock() as store:
                await _run_shielded(store.clear_session, self._profile, clear_api_key=False)

    async def whoami(self) -> UserAccount:
        raw = await self.request_json("GET", "/users/me", require_human_auth=True)
        return _validate(UserAccount, raw)

    async def system_access(self) -> SystemAccessRead:
        raw = await self.request_json("GET", "/api/v1/system/access", require_human_auth=True)
        return _validate(SystemAccessRead, raw)

    async def _exec[T: BaseModel](
        self, path: str, request: BaseModel, cls: type[T], deadline_ms: int | None
    ) -> T:
        """Execute search/fetch with optional absolute UTC epoch-ms ``deadline_ms``."""
        hdrs: dict[str, str] | None = None
        if deadline_ms is not None:
            if isinstance(deadline_ms, bool) or deadline_ms <= 0:
                raise ValueError("deadline_ms must be a positive epoch-millisecond integer")
            hdrs = {DEADLINE_HEADER: str(deadline_ms)}
        body = request.model_dump(mode="json", by_alias=True, exclude_none=True)
        return _validate(cls, await self.request_json("POST", path, json_body=body, headers=hdrs))

    async def search(
        self, request: SearchRequest, *, deadline_ms: int | None = None
    ) -> SearchResponse:
        return await self._exec("/search", request, SearchResponse, deadline_ms)

    async def fetch(
        self, request: FetchRequest, *, deadline_ms: int | None = None
    ) -> FetchResponse:
        return await self._exec("/fetch", request, FetchResponse, deadline_ms)

    async def get_result(
        self,
        request_id: str,
        *,
        view: ReplayView = "summary",
        deadline_ms: int | None = None,
    ) -> ResultReplayResponse:
        """Retrieve a stored search/fetch result by ``request_id`` without rerunning or billing."""
        if not is_valid_request_id(request_id):
            raise ValueError("invalid request_id")
        hdrs: dict[str, str] | None = None
        if deadline_ms is not None:
            if isinstance(deadline_ms, bool) or deadline_ms <= 0:
                raise ValueError("deadline_ms must be a positive epoch-millisecond integer")
            hdrs = {DEADLINE_HEADER: str(deadline_ms)}
        raw = await self.request_json(
            "GET",
            f"/results/{request_id}",
            params={"view": view},
            headers=hdrs,
        )
        return _validate(ResultReplayResponse, raw)


def _expect_dict(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _fail(_E.INVALID_RESPONSE, "API returned a non-object JSON payload")
    return data
