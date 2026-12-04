"""Branches of call(), fetch() and _live_calls() the other suites skip."""

import sys

import pytest

from kitsune_mcp.constants import TRUST_LOW, TRUST_MEDIUM
from kitsune_mcp.registry import ServerInfo
from kitsune_mcp.session import session


def _ex():
    import kitsune_mcp.tools.exec  # noqa: F401

    return sys.modules["kitsune_mcp.tools.exec"]


class _Transport:
    def __init__(self, result="ok", exc=None):
        self.result, self.exc, self.calls = result, exc, []

    async def execute(self, tool_name, arguments, config):
        self.calls.append((tool_name, arguments, config))
        if self.exc:
            raise self.exc
        return self.result


async def _allow(*a, **k):
    return None


def _srv(source="official", credentials=None):
    return ServerInfo(
        id="pkg",
        name="pkg",
        description="",
        source=source,
        transport="stdio",
        install_cmd=["npx", "-y", "pkg"],
        credentials=credentials or {},
    )


@pytest.fixture
def ex(monkeypatch):
    mod = _ex()
    monkeypatch.setattr(mod, "guard_call", _allow)
    monkeypatch.setitem(session, "current_form", None)
    monkeypatch.setitem(session, "current_form_srv", None)
    monkeypatch.setitem(session, "current_form_pool_key", None)
    return mod


def _registry_returns(monkeypatch, mod, srv):
    async def get_server(sid):
        return srv

    monkeypatch.setattr(mod._state._registry, "get_server", get_server)


def _exec_transport(monkeypatch, mod, transport, note=""):
    monkeypatch.setattr(mod._state, "transport_for_exec", lambda sid, srv: (transport, note))


# --- call() ------------------------------------------------------------------


async def test_call_without_server_or_form_asks_for_one(ex):
    out = await ex.call("tool")
    assert "Provide a server_id" in out


async def test_call_without_server_uses_current_form(ex, monkeypatch):
    t = _Transport()
    monkeypatch.setitem(session, "current_form", "pkg")
    monkeypatch.setitem(session, "current_form_srv", _srv())
    _exec_transport(monkeypatch, ex, t)
    assert await ex.call("tool") == "ok"
    assert t.calls == [("tool", {}, {})]


@pytest.mark.parametrize("source", sorted(TRUST_LOW))
async def test_call_tags_results_from_low_trust_sources(ex, monkeypatch, source):
    _registry_returns(monkeypatch, ex, _srv(source=source))
    _exec_transport(monkeypatch, ex, _Transport())
    out = await ex.call("tool", "pkg", {"a": 1})
    assert out.endswith(f"[source: {source}]")


@pytest.mark.parametrize("source", ["official", *sorted(TRUST_MEDIUM)])
async def test_call_does_not_tag_trusted_results(ex, monkeypatch, source):
    _registry_returns(monkeypatch, ex, _srv(source=source))
    _exec_transport(monkeypatch, ex, _Transport())
    assert await ex.call("tool", "pkg") == "ok"


async def test_call_appends_sandbox_note(ex, monkeypatch):
    _registry_returns(monkeypatch, ex, _srv())
    _exec_transport(monkeypatch, ex, _Transport(), note="\n[caged]")
    assert await ex.call("tool", "pkg") == "ok\n[caged]"


async def test_call_with_missing_credentials_returns_guide_and_does_not_run(ex, monkeypatch):
    monkeypatch.delenv("KITSUNE_TEST_API_KEY", raising=False)
    _registry_returns(monkeypatch, ex, _srv(credentials={"KITSUNE_TEST_API_KEY": "the key"}))

    def _no_transport(*a, **k):
        raise AssertionError("no transport without credentials")

    monkeypatch.setattr(ex._state, "transport_for_exec", _no_transport)
    out = await ex.call("tool", "pkg")
    assert "KITSUNE_TEST_API_KEY" in out


async def test_call_on_form_with_corrupt_pool_key_falls_back(ex, monkeypatch):
    t = _Transport()
    monkeypatch.setitem(session, "current_form", "pkg")
    monkeypatch.setitem(session, "current_form_srv", _srv())
    monkeypatch.setitem(session, "current_form_pool_key", "{not json")
    monkeypatch.setattr(ex._state, "_get_transport", lambda sid, srv: t)
    assert await ex.call("tool", "pkg") == "ok"
    assert t.calls


async def test_call_blocked_by_guard_does_not_run(ex, monkeypatch):
    t = _Transport()
    _registry_returns(monkeypatch, ex, _srv())
    _exec_transport(monkeypatch, ex, t)

    async def _block(*a, **k):
        return "⛔ blocked by guard"

    monkeypatch.setattr(ex, "guard_call", _block)
    assert await ex.call("tool", "pkg") == "⛔ blocked by guard"
    assert t.calls == []


# --- fetch() -----------------------------------------------------------------


async def test_fetch_prefers_axon_result(ex, monkeypatch):
    async def _axon(url, intent):
        return "compressed page"

    async def _no_http(*a, **k):
        raise AssertionError("httpx fallback must not run")

    monkeypatch.setattr(ex, "_try_axonmcp", _axon)
    monkeypatch.setattr(ex, "_ssrf_safe_request", _no_http)
    before = session["stats"]["tokens_saved_browse"]
    assert await ex.fetch("https://example.com/") == "compressed page"
    assert session["stats"]["tokens_saved_browse"] > before


# --- _live_calls() -----------------------------------------------------------


async def test_live_calls_skips_guarded_tools_and_reports_exceptions(ex, monkeypatch):
    async def _guard(server_id, tname, args):
        return "denied\nmore detail" if tname == "danger" else None

    monkeypatch.setattr(ex, "guard_call", _guard)
    tools = [{"name": "danger", "inputSchema": {}}, {"name": "boom", "inputSchema": {}}]
    ok, attempted, lines = await ex._live_calls(
        "pkg", _Transport(exc=RuntimeError("kaput")), tools, {}
    )
    assert (ok, attempted) == (0, 1)
    assert "⛔ danger() not called — guard: denied" in lines[0]
    assert "❌ boom() raised exception: kaput" in lines[1]
