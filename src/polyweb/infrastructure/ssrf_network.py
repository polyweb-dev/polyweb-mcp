"""DNS-resolve and IP-pinned outbound network primitives for SSRF defense (Option B)."""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from ipaddress import ip_address
from typing import cast
from urllib.parse import urlsplit

import httpcore
import httpx

from polyweb.models import cache as cm

type _SockOpt = (
    tuple[int, int, int] | tuple[int, int, bytes | bytearray] | tuple[int, int, None, int]
)


def _validate_ips(raw_ips: Sequence[str], *, allow_private: bool) -> tuple[str, ...]:
    out: list[str] = []
    for raw in raw_ips:
        if "%" in raw:
            raise ValueError("scoped IP addresses are not allowed")
        if not (extracted := cm.extract_endpoint_ips(raw)):
            raise ValueError("resolved peer address is invalid")
        for addr in extracted:
            cm.check_endpoint_ip(addr, allow_private=allow_private)
        if (canon := str(ip_address(raw))) not in out:
            out.append(canon)
    if not out:
        raise ValueError("hostname did not resolve to any IP address")
    return tuple(out)


def _norm_host(host: str, *, allow_private: bool) -> tuple[str, tuple[str, ...] | None]:
    norm = host.strip().strip("[]").rstrip(".").lower()
    cm.check_endpoint_host(norm, allow_private=allow_private)
    if cm.extract_endpoint_ips(norm):
        return norm, _validate_ips((norm,), allow_private=allow_private)
    return norm, None


def resolve_and_validate_ips_sync(host: str, port: int, *, allow_private: bool) -> tuple[str, ...]:
    norm, lit = _norm_host(host, allow_private=allow_private)
    if lit is not None:
        return lit
    infos = socket.getaddrinfo(norm, port, type=socket.SOCK_STREAM)
    return _validate_ips([str(i[4][0]) for i in infos], allow_private=allow_private)


async def resolve_and_validate_ips(host: str, port: int, *, allow_private: bool) -> tuple[str, ...]:
    norm, lit = _norm_host(host, allow_private=allow_private)
    if lit is not None:
        return lit
    infos = await asyncio.get_running_loop().getaddrinfo(norm, port, type=socket.SOCK_STREAM)
    return _validate_ips([str(i[4][0]) for i in infos], allow_private=allow_private)


class PinnedAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """``httpcore`` backend that resolves DNS, validates all peer IPs, and dials the pinned IP."""

    def __init__(
        self, *, allow_private: bool, inner: httpcore.AsyncNetworkBackend | None = None
    ) -> None:
        self._allow_private = allow_private
        self._inner: httpcore.AsyncNetworkBackend = (
            inner
            if inner is not None
            else cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())
        )

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[_SockOpt] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            ips = await resolve_and_validate_ips(host, port, allow_private=self._allow_private)
        except (ValueError, OSError) as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        last: Exception | None = None
        for ip in ips:
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise last or httpcore.ConnectError("connection failed")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[_SockOpt] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def build_pinned_http_client(
    *,
    allow_private: bool,
    timeout: float,
    verify: ssl.SSLContext | bool = True,
    inner_backend: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(verify=verify, trust_env=False)
    ssl_ctx = httpx.create_ssl_context(verify=verify, trust_env=False)
    be = PinnedAsyncNetworkBackend(allow_private=allow_private, inner=inner_backend)
    transport._pool = httpcore.AsyncConnectionPool(ssl_context=ssl_ctx, network_backend=be)
    return httpx.AsyncClient(
        transport=transport, timeout=timeout, follow_redirects=False, trust_env=False
    )


@dataclass(frozen=True, slots=True)
class PinnedGrpcTarget:
    host: str
    ips: tuple[str, ...]
    port: int
    use_tls: bool
    ssl_target_name_override: str

    def channel_options(self) -> tuple[tuple[str, str], ...]:
        return (("grpc.ssl_target_name_override", self.ssl_target_name_override),)


async def resolve_pinned_grpc_target(url: str, *, allow_private: bool) -> PinnedGrpcTarget:
    p = urlsplit(url)
    tls = p.scheme.lower() == "https"
    port = p.port if p.port is not None else (443 if tls else 4317)
    if not (host := (p.hostname or "").strip().strip("[]")):
        raise ValueError("OTLP gRPC endpoint hostname is required")
    ips = await resolve_and_validate_ips(host, port, allow_private=allow_private)
    return PinnedGrpcTarget(host, ips, port, tls, host)
