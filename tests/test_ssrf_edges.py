"""SSRF guard edge cases the other suites skip.

conftest's autouse `_public_dns` replaces utils._resolve_host, so the real
function is captured at import time (before any fixture runs).
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpcore
import httpx
import pytest

from kitsune_mcp import utils

_REAL_RESOLVE_HOST = utils._resolve_host


def _backend():
    inner = MagicMock()
    inner.connect_tcp = AsyncMock(return_value="stream")
    inner.connect_unix_socket = AsyncMock(return_value="stream")
    return utils._PublicOnlyBackend(inner), inner


async def _no_dns(host):
    raise AssertionError("literal IPs must not be resolved")


# --- connection pinning ------------------------------------------------------


async def test_public_literal_ip_connects_without_dns(monkeypatch):
    monkeypatch.setattr(utils, "_resolve_host", _no_dns)
    backend, inner = _backend()
    assert await backend.connect_tcp("93.184.215.14", 443) == "stream"
    assert inner.connect_tcp.await_args.args[:2] == ("93.184.215.14", 443)


async def test_unparseable_resolver_answer_is_refused(monkeypatch):
    async def garbage(host):
        return ["not-an-ip"]

    monkeypatch.setattr(utils, "_resolve_host", garbage)
    backend, inner = _backend()
    with pytest.raises(httpcore.ConnectError, match="not a public address"):
        await backend.connect_tcp("weird.example", 443)
    inner.connect_tcp.assert_not_called()


async def test_unix_socket_is_refused():
    backend, inner = _backend()
    with pytest.raises(httpcore.ConnectError, match="unix sockets"):
        await backend.connect_unix_socket("/var/run/docker.sock")
    inner.connect_unix_socket.assert_not_awaited()


# --- pre-request check -------------------------------------------------------


async def test_resolves_private_leaves_literal_ips_to_is_safe_url(monkeypatch):
    monkeypatch.setattr(utils, "_resolve_host", _no_dns)
    assert await utils._resolves_private("https://93.184.215.14/x") is False


async def test_resolves_private_treats_unparseable_answer_as_private(monkeypatch):
    async def garbage(host):
        return ["not-an-ip"]

    monkeypatch.setattr(utils, "_resolve_host", garbage)
    assert await utils._resolves_private("https://weird.example/x") is True


@pytest.mark.parametrize("exc", [OSError("no network"), UnicodeError("bad label")])
async def test_resolve_host_failure_means_no_addresses(monkeypatch, exc):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(side_effect=exc))
    assert await _REAL_RESOLVE_HOST("example.com") == []


async def test_resolve_host_returns_each_address(monkeypatch):
    loop = asyncio.get_running_loop()
    infos = [
        (2, 1, 6, "", ("93.184.215.14", 0)),
        (30, 1, 6, "", ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", 0, 0, 0)),
    ]
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=infos))
    assert await _REAL_RESOLVE_HOST("example.com") == [
        "93.184.215.14",
        "2606:2800:21f:cb07:6820:80da:af6b:8b2c",
    ]


# --- redirect walk -----------------------------------------------------------


async def test_redirect_loop_stops_after_ten_hops(respx_mock):
    route = respx_mock.get("https://loop.example/a").mock(
        return_value=httpx.Response(302, headers={"Location": "https://loop.example/a"})
    )
    with pytest.raises(ValueError, match="exceeded 10 redirects"):
        await utils._ssrf_safe_request("GET", "https://loop.example/a")
    assert route.call_count == 10
