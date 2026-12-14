"""The shared async adapter contract implemented by every provider."""

import functools
import inspect
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx

from polyweb.infrastructure import observability as _obs
from polyweb.infrastructure import resilience as _res
from polyweb.models import observability as _om
from polyweb.models.contracts import (
    CostEstimate,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderCapabilities,
    ProviderError,
    ProviderHealth,
    QuotaSnapshot,
    SearchRequest,
    SearchResponse,
)
from polyweb.models.provider_limits import (
    AuthMode,
    NativeUsageSnapshot,
    UsageSyncRequest,
)


def _http_span_attrs(method: str, url: str) -> dict[str, object]:
    p, ta = urlsplit(url), _om.TraceAttribute
    host = p.hostname or ""
    netloc = f"{host}:{p.port}" if p.port else host
    return {
        ta.HTTP_REQUEST_METHOD: method,
        ta.SERVER_ADDRESS: host,
        ta.SERVER_PORT: p.port or (443 if p.scheme == "https" else 80),
        ta.REQUEST_URL: f"{p.scheme}://{netloc}{p.path}" if host else url,
    }


_WRAPPED_OPS: set[object] = set()


def _stamp_parse_span(span: Any, res: Any) -> None:
    ta = _om.TraceAttribute
    if isinstance(res, SearchResponse):
        span.set_attributes({ta.RESPONSE_RESULT_COUNT: len(res.results)})
    elif isinstance(res, FetchResponse):
        n = len(res.document.content)
        span.set_attributes({ta.RESPONSE_RESULT_COUNT: 1, ta.RESPONSE_CONTENT_LENGTH: n})


def _wrap_parse_span(fn: Callable[..., Any], op: str) -> Callable[..., Any]:
    @functools.wraps(fn)
    async def wrapped(self: ProviderAdapter, request: Any) -> Any:
        obs, ta = _obs.current_observability(), _om.TraceAttribute
        if obs is _obs.NO_OP_OBSERVABILITY or _res._POST_RUN_HOOK.get() is not None:
            return await fn(self, request)
        cm, span = None, None

        def _open() -> None:
            nonlocal cm, span
            if cm is None:
                cm = obs.span(_om.TraceSpanName.PROVIDER_PARSE, attributes={ta.OPERATION: op})
                span = cm.__enter__()

        token = _res._POST_RUN_HOOK.set(_open)
        try:
            res = await fn(self, request)
            if span is not None:
                _stamp_parse_span(span, res)
            return res
        except BaseException as exc:
            if cm is not None:
                cm.__exit__(type(exc), exc, exc.__traceback__)
                cm = None
            raise
        finally:
            _res._POST_RUN_HOOK.reset(token)
            if cm is not None:
                cm.__exit__(None, None, None)

    _WRAPPED_OPS.add(wrapped)
    return wrapped


class ProviderAdapter(ABC):
    """Provider-neutral interface for search, fetch, cost, health, and quota."""

    _AUTO_PARSE_SPAN: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if not cls._AUTO_PARSE_SPAN:
            return
        for op in ("search", "fetch"):
            fn = cls.__dict__.get(op)
            if inspect.iscoroutinefunction(fn) and fn not in _WRAPPED_OPS:
                setattr(cls, op, _wrap_parse_span(fn, op))

    async def _traced_http[T](
        self,
        method: str,
        url: str,
        call: Callable[[], Awaitable[T]],
        *,
        on_error: Callable[[Exception], Exception] | None = None,
    ) -> T:
        obs, ta, poe = _obs.current_observability(), _om.TraceAttribute, _res.ProviderOperationError
        if obs is _obs.NO_OP_OBSERVABILITY and on_error is None:
            return await call()
        attrs, kind = _http_span_attrs(method, url), _obs.SpanKindName.CLIENT
        with obs.span(_om.TraceSpanName.PROVIDER_HTTP, kind=kind, attributes=attrs) as span:
            try:
                res = await call()
            except httpx.TransportError:
                raise
            except Exception as exc:
                err = exc if isinstance(exc, poe) or on_error is None else on_error(exc)
                if isinstance(err, poe) and err.error.status_code is not None:
                    span.set_attributes({ta.HTTP_RESPONSE_STATUS_CODE: err.error.status_code})
                if err is exc:
                    raise
                raise err from None
            code = res.status_code if isinstance(res, httpx.Response) else 200
            span.set_attributes({ta.HTTP_RESPONSE_STATUS_CODE: code})
            if isinstance(res, httpx.Response) and res.is_error:
                pe = ProviderError(
                    provider=self.name, code="http_error", message=f"HTTP {code}", status_code=code
                )
                span.mark_error(poe(pe))
            return res

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the stable provider identifier."""
        pass

    @property
    @abstractmethod
    def capabilities(self) -> ProviderCapabilities:
        """Describe the operations supported by this adapter."""
        pass

    @abstractmethod
    async def search(self, request: SearchRequest) -> SearchResponse:
        """Search for documents matching ``request``."""
        pass

    @abstractmethod
    async def fetch(self, request: FetchRequest) -> FetchResponse:
        """Fetch and normalize the document at ``request.url``."""
        pass

    @abstractmethod
    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        """Estimate usage for an operation without executing it."""
        pass

    async def health(self) -> ProviderHealth:
        """Return a default unknown health state until a provider overrides it."""

        from datetime import UTC, datetime

        return ProviderHealth(
            provider=self.name,
            status=HealthStatus.UNKNOWN,
            checked_at=datetime.now(UTC),
        )

    async def quota(self) -> QuotaSnapshot | None:
        """Return quota information when a provider exposes it."""

        return None

    @property
    def limit_auth_mode(self) -> AuthMode:
        """Return the auth rail this adapter instance uses for limit records."""

        return AuthMode.KEYED

    @property
    def dispatch_runner(self) -> object | None:
        """Return the retrying runner that dispatches this adapter's sends.

        The telemetry wrapper installs a per-send capacity observer on such a
        runner, so an internal HTTP retry is charged as its own upstream
        attempt. Adapters without a runner dispatch exactly once.
        """

        runner = getattr(self, "_runner", None)
        if runner is None:
            return None
        from polyweb.infrastructure.resilience import ResilientRunner

        return runner if isinstance(runner, ResilientRunner) else None

    async def usage_snapshot(self, request: UsageSyncRequest) -> NativeUsageSnapshot | None:
        """Return a native usage observation, or None when the provider exposes none."""

        return None

    async def aclose(self) -> None:
        """Release any underlying client or network resources owned by this adapter."""

        return None


def parse_error_record(index: int) -> dict[str, object]:
    """Return the safe record for one rejected search result item.

    The record holds no raw payload, URL, key, query, or validation text, so a
    rejected item can never leak response content into usage metadata.
    """

    return {
        "index": index,
        "code": "invalid_response",
        "message": "malformed search result item",
    }
