"""Unit tests for Option B SSRF DNS-resolve + IP-pinning network primitives."""

from __future__ import annotations

import asyncio
import socket
from typing import Any, cast

import httpcore
import pytest

from polyweb.infrastructure import ssrf_network as sn


def _addrinfo(ip: str, port: int = 443) -> tuple[Any, ...]:
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if fam is socket.AF_INET6 else (ip, port)
    return (fam, socket.SOCK_STREAM, 6, "", sockaddr)


class _StubBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, *, fail_ips: set[str] | None = None) -> None:
        self.dialed: list[tuple[str, int]] = []
        self._fail_ips = fail_ips or set()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        del timeout, local_address, socket_options
        self.dialed.append((host, port))
        if host in self._fail_ips:
            raise httpcore.ConnectError(f"failed {host}")
        return cast(httpcore.AsyncNetworkStream, object())

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Any = None
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError("unix socket must not be called")

    async def sleep(self, seconds: float) -> None:
        del seconds


def test_resolve_and_validate_ips_sync_pins_public_and_blocks_dns_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sn.socket,
        "getaddrinfo",
        lambda host, port, **_kw: [_addrinfo("93.184.216.34", port)],
    )
    assert sn.resolve_and_validate_ips_sync("pg.example.com", 5432, allow_private=False) == (
        "93.184.216.34",
    )

    # DNS rebinding: public hostname resolving to a private or IMDS IP is rejected.
    for evil_ips in (
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["93.184.216.34", "10.0.0.5"],
        ["::ffff:169.254.169.254"],
    ):
        monkeypatch.setattr(
            sn.socket,
            "getaddrinfo",
            lambda _h, port, _ips=evil_ips, **_kw: [_addrinfo(ip, port) for ip in _ips],
        )
        with pytest.raises(ValueError) as exc_info:
            sn.resolve_and_validate_ips_sync("rebind.example.com", 5432, allow_private=False)
        assert "for cache endpoints" not in str(exc_info.value)

    # Even with allow_private=True, IMDS/link-local is always blocked.
    monkeypatch.setattr(
        sn.socket,
        "getaddrinfo",
        lambda _h, port, **_kw: [_addrinfo("169.254.169.254", port)],
    )
    with pytest.raises(ValueError):
        sn.resolve_and_validate_ips_sync("imds.example.com", 5432, allow_private=True)

    # Empty DNS result fails closed.
    monkeypatch.setattr(sn.socket, "getaddrinfo", lambda *_a, **_kw: [])
    with pytest.raises(ValueError, match="did not resolve"):
        sn.resolve_and_validate_ips_sync("empty.example.com", 5432, allow_private=False)


@pytest.mark.asyncio
async def test_pinned_async_network_backend_dials_validated_ip_and_blocks_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()

    async def _good_dns(_host: str, port: int, **_kw: object) -> list[tuple[Any, ...]]:
        return [_addrinfo("93.184.216.34", port), _addrinfo("93.184.216.35", port)]

    monkeypatch.setattr(loop, "getaddrinfo", _good_dns)
    stub = _StubBackend(fail_ips={"93.184.216.34"})
    backend = sn.PinnedAsyncNetworkBackend(allow_private=False, inner=stub)
    stream = await backend.connect_tcp("otlp.example.com", 443)
    assert stream is not None
    assert stub.dialed == [("93.184.216.34", 443), ("93.184.216.35", 443)]

    with pytest.raises(httpcore.ConnectError, match="Unix sockets"):
        await backend.connect_unix_socket("/var/run/docker.sock")

    # DNS rebinding to RFC1918 fails before dialing any socket.
    async def _evil_dns(_host: str, port: int, **_kw: object) -> list[tuple[Any, ...]]:
        return [_addrinfo("93.184.216.34", port), _addrinfo("192.168.1.10", port)]

    monkeypatch.setattr(loop, "getaddrinfo", _evil_dns)
    before = len(stub.dialed)
    with pytest.raises(httpcore.ConnectError) as exc_info:
        await backend.connect_tcp("evil.example.com", 443)
    assert len(stub.dialed) == before
    assert "for cache endpoints" not in str(exc_info.value)

    # build_pinned_http_client wires PinnedAsyncNetworkBackend into AsyncConnectionPool.
    async with sn.build_pinned_http_client(allow_private=False, timeout=5.0) as client:
        pool = getattr(client._transport, "_pool", None)
        assert isinstance(pool, httpcore.AsyncConnectionPool)
        assert isinstance(pool._network_backend, sn.PinnedAsyncNetworkBackend)


@pytest.mark.asyncio
async def test_resolve_pinned_grpc_target_preserves_ssl_target_name_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()

    async def _good_dns(_host: str, port: int, **_kw: object) -> list[tuple[Any, ...]]:
        return [_addrinfo("93.184.216.34", port)]

    monkeypatch.setattr(loop, "getaddrinfo", _good_dns)
    target = await sn.resolve_pinned_grpc_target(
        "https://grpc.example.com:4317", allow_private=False
    )
    assert target.host == "grpc.example.com"
    assert target.ips == ("93.184.216.34",)
    assert target.port == 4317
    assert target.use_tls is True
    assert target.ssl_target_name_override == "grpc.example.com"
    assert target.channel_options() == (("grpc.ssl_target_name_override", "grpc.example.com"),)
