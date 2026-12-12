"""Authentication runtime, ASGI Bearer middleware, and HTTP app builder for Admin MCP."""

import logging
import math
from collections.abc import AsyncGenerator as _G
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx
from mcp.server.fastmcp import Context, FastMCP
from pydantic import SecretStr
from starlette import applications, requests, routing
from starlette import types as st
from starlette.middleware import Middleware
from starlette.responses import JSONResponse as _Json

from polyweb.configuration.version import load_build_info
from polyweb.infrastructure import auth_asgi as asgi
from polyweb.infrastructure import client_credentials as _c
from polyweb.mcp import admin_policy as _pol
from polyweb.models.users import UserAccount
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import PolywebApiClient

logger = logging.getLogger(__name__)
MCP_ROUTES = frozenset({("POST", "/mcp"), ("GET", "/mcp"), ("DELETE", "/mcp")})
McpContext = Context[Any, Any, Any]  # Plain alias so FastMCP recognizes Context.
JsonDict = dict[str, Any]  # Plain alias so FastMCP skips wrap_output.
type _Verifier = Callable[[str], Awaitable[UserAccount | None]]
type _Call = Callable[[AdminApiClient], Awaitable[Any]]
type _IdCall = Callable[[AdminApiClient, str], Awaitable[Any]]
_Out = JsonDict


def _valid_human_token(tok: str) -> bool:
    bad = not tok or not tok.isascii() or _c.is_project_api_key(tok)
    return not bad and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in tok)


@dataclass(frozen=True)
class AdminMcpRuntime:
    api_url: str = "http://127.0.0.1:8001"
    allow_insecure_http: bool = False
    http_only: bool = False
    profile_name: str | None = None
    credential_store: _c.FileCredentialStore | None = None
    environ: Mapping[str, str] | None = field(default=None, repr=False)
    timeout: float = 30.0
    transport: httpx.AsyncBaseTransport | None = None
    http_client: httpx.AsyncClient | None = None
    _cell: list[Any] = field(default_factory=list, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if isinstance(self.timeout, bool) or not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be a positive number")
        url = _c.validate_api_base_url(self.api_url, allow_insecure_http=self.allow_insecure_http)
        object.__setattr__(self, "api_url", url)

    def _api(self, tok: SecretStr | None, hc: httpx.AsyncClient | None = None) -> PolywebApiClient:
        c = hc or self.http_client or next(iter(self._cell), None)
        cfg_dir = _c.default_config_dir(self.environ) if tok is None else None
        st_c = (self.credential_store or _c.FileCredentialStore(cfg_dir)) if tok is None else None
        p, env = (self.profile_name, self.environ) if tok is None else (None, {})
        kw: dict[str, Any] = {"bearer_token": tok, "credential_store": st_c, "profile_name": p}
        kw |= {"allow_insecure_http": self.allow_insecure_http, "timeout": self.timeout}
        return PolywebApiClient(self.api_url, **kw, transport=self.transport, client=c, environ=env)


async def verify_admin_token(
    token: str, runtime: AdminMcpRuntime, http_client: httpx.AsyncClient | None = None
) -> UserAccount | None:
    if _valid_human_token(token):
        try:
            async with runtime._api(SecretStr(token), http_client) as api:
                return a if (a := await api.whoami()).is_active else None
        except Exception:
            logger.warning("admin MCP token verification failed", exc_info=False)
    return None


class AdminBearerMiddleware:
    def __init__(self, app: st.ASGIApp, *, verify_token: _Verifier) -> None:
        self.app, self._verify = app, verify_token

    @staticmethod
    async def _cap(receive: st.Receive, limit: int | None) -> st.Receive | None:
        buf, seen, more = list[st.Message](), 0, limit is not None
        while more and limit is not None:
            buf.append(ev := await receive())
            if ev.get("type") != "http.request":
                break
            if (seen := seen + len(ev.get("body") or b"")) > limit:
                return None
            more = bool(ev.get("more_body", False))
        it = iter(buf)

        async def replay() -> st.Message:
            return m if (m := next(it, None)) is not None else await receive()

        return replay

    async def _authenticate(self, scope: st.Scope) -> bool:
        tok, acct = asgi.bearer_credential_from_scope(dict(scope)), None
        if tok and _valid_human_token(tok):
            try:
                acct = await self._verify(tok)
            except Exception:
                logger.warning("admin MCP middleware verifier raised", exc_info=False)
        if not (tok and acct and acct.is_active):
            return False
        scope["state"] = (sd := scope["state"] if isinstance(scope.get("state"), dict) else {})
        sd["admin_account"], sd["admin_token"] = acct, SecretStr(tok)
        return True

    async def __call__(self, scope: st.Scope, receive: st.Receive, send: st.Send) -> None:
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        route = (str(scope.get("method", "")).upper(), str(scope.get("path", "")))
        if route == ("GET", "/health"):
            limit: int | None = asgi.MAX_PUBLIC_AUTH_BODY_BYTES
        elif await self._authenticate(scope):
            limit = asgi.MAX_PUBLIC_OPERATION_BODY_BYTES if route in MCP_ROUTES else None
        else:
            r = _Json({"detail": "not authenticated"}, 401, {"WWW-Authenticate": "Bearer"})
            return await r(scope, receive, send)
        if (rep := await self._cap(receive, limit)) is None:
            return await _Json({"detail": "request body is too large"}, 413)(scope, receive, send)
        await self.app(scope, rep, send)


@asynccontextmanager
async def open_admin_client(ctx: McpContext | None, runtime: AdminMcpRuntime) -> _G[AdminApiClient]:
    req: Any = None
    with suppress(AttributeError, LookupError, ValueError):
        req = None if ctx is None else ctx.request_context.request
    bearer: SecretStr | None = None
    if req is not None:
        sc = getattr(req, "scope", None)
        sd = sc["state"] if isinstance(sc, dict) and isinstance(sc.get("state"), dict) else {}
        a, t = sd.get("admin_account"), sd.get("admin_token")
        ok = isinstance(a, UserAccount) and a.is_active and isinstance(t, SecretStr)
        bearer = t if ok and _valid_human_token(t.get_secret_value()) else None
    if bearer is None and (req is not None or runtime.http_only):
        raise _pol.AdminMcpError.unauthenticated()
    async with AdminApiClient(runtime._api(bearer)) as admin:
        yield admin


def _tool_title(name: str) -> str:
    t = name.replace("_", " ").title().replace("Api ", "API ").replace("Oauth", "OAuth")
    return t.replace("Usd", "USD")


class ToolGroup:
    def __init__(
        self, s: FastMCP, rt: AdminMcpRuntime, p: _pol.AdminMcpPolicy, ts: _pol.AdminToolset
    ) -> None:
        self._s, self._rt, self._p, self._ts = s, rt, p, ts

    def tool[F: Callable[..., Any]](
        self, sf: _pol.ToolSafety, name: str = "", desc: str = "", **kw: Any
    ) -> Callable[[F], F]:
        def _dec(fn: F) -> F:
            n = name or str(getattr(fn, "__name__", ""))
            d = desc or str(getattr(fn, "__doc__", "") or f"{_tool_title(n)}.")
            t = _tool_title(n)
            return _pol.register_admin_tool(
                self._s, self._p, name=n, title=t, toolset=self._ts, safety=sf, description=d, **kw
            )(fn)

        return _dec

    async def call(
        self,
        ctx: McpContext,
        fn: _Call,
        *,
        wrap: str | None = None,
        check: Callable[[], None] | None = None,
        post: Callable[[Any], _Out] | None = None,
    ) -> _Out:
        async def _run() -> _Out:
            if check is not None:
                check()
            async with open_admin_client(ctx, self._rt) as admin:
                raw = await fn(admin)
                res = post(raw) if post is not None else _pol.serialize_result(raw)
                return {wrap: res} if wrap is not None else res

        return await _pol.translate_admin_call(_run)

    async def confirm(
        self,
        ctx: McpContext,
        ok: bool,
        act: str,
        fn: _Call,
        *,
        post: Callable[[Any], _Out] | None = None,
    ) -> _Out:
        return await self.call(ctx, fn, check=lambda: _pol.require_confirm(ok, act), post=post)

    def read_list(self, name: str, fn: _Call) -> None:
        @self.tool(_pol.ToolSafety.READ, name)
        async def _t(ctx: McpContext) -> _Out:
            return await self.call(ctx, fn, wrap="items")

    def read_project(self, name: str, fn: _IdCall, *, wrap: str | None = None) -> None:
        @self.tool(_pol.ToolSafety.READ, name)
        async def _t(ctx: McpContext, project_id: str) -> _Out:
            return await self.call(ctx, lambda a: fn(a, project_id), wrap=wrap)

    def by_key(
        self, name: str, sf: _pol.ToolSafety, fn: _IdCall, *, wrap: str | None = None, **kw: Any
    ) -> None:
        @self.tool(sf, name, **kw)
        async def _t(ctx: McpContext, key_id: str) -> _Out:
            return await self.call(ctx, lambda a: fn(a, key_id), wrap=wrap)


def build_admin_http_app(server: FastMCP, runtime: AdminMcpRuntime) -> applications.Starlette:
    if not runtime.http_only:
        raise ValueError("HTTP app requires http_only=True")
    inner = server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(app: applications.Starlette) -> _G[None]:
        app.state.ready = False
        async with AsyncExitStack() as stk:
            if runtime.http_client is None:
                jar = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))
                kw: dict[str, Any] = {"base_url": runtime.api_url, "timeout": runtime.timeout}
                kw |= {"follow_redirects": False, "transport": runtime.transport, "cookies": jar}
                runtime._cell[:] = [await stk.enter_async_context(httpx.AsyncClient(**kw))]
                stk.callback(runtime._cell.clear)
            await stk.enter_async_context(inner.router.lifespan_context(inner))
            app.state.ready = True
            stk.callback(setattr, app.state, "ready", False)
            yield

    async def health(req: requests.Request) -> _Json:
        i, ok = load_build_info(), bool(getattr(req.app.state, "ready", False))
        d = {"status": "ok" if ok else "starting", "version": i.version, "git_sha": i.git_sha}
        return _Json(d | {"channel": i.channel}, 200 if ok else 503)

    rts = [routing.Route("/health", health, methods=["GET"]), routing.Mount("/", app=inner)]
    mw = [Middleware(AdminBearerMiddleware, verify_token=lambda t: verify_admin_token(t, runtime))]
    return applications.Starlette(routes=rts, middleware=mw, lifespan=lifespan)
