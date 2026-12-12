"""search() routes registry= to the right registry; status() labels connection health.

Covers branches of kitsune_mcp/tools/discovery.py that the suite did not reach:
each registry value, the Smithery shutdown notice, the empty result, and the
dead / busy / unresponsive / responsive labels for persistent connections.
"""

import importlib

import pytest

from kitsune_mcp.registry import ServerInfo
from kitsune_mcp.session import session
from kitsune_mcp.transport import _PoolEntry, _process_pool

from .conftest import make_mock_process

disc = importlib.import_module("kitsune_mcp.tools.discovery")


def _srv(sid: str) -> ServerInfo:
    return ServerInfo(
        id=sid,
        name=sid,
        description="desc",
        source="official",
        transport="stdio",
        url="",
        install_cmd=["npx", "-y", sid],
        credentials={},
        tools=[],
        token_cost=0,
    )


class _FakeRegistry:
    def __init__(self, label: str, results=True):
        self.label = label
        self.results = results
        self.queries = []

    async def search(self, query, limit):
        self.queries.append((query, limit))
        return [_srv(f"{self.label}-server")] if self.results else []


def _registry_classes():
    from kitsune_mcp.official_registry import OfficialMCPRegistry
    from kitsune_mcp.registry import GlamaRegistry, McpRegistryIO

    return {
        "npm": disc._state.NpmRegistry,
        "pypi": disc._state.PyPIRegistry,
        "official": OfficialMCPRegistry,
        "mcpregistry": McpRegistryIO,
        "glama": GlamaRegistry,
    }


@pytest.fixture
def fake_registries(monkeypatch):
    fakes = {name: _FakeRegistry(name) for name in _registry_classes()}
    scoped = {cls: fakes[name] for name, cls in _registry_classes().items()}
    monkeypatch.setattr(disc, "_SCOPED_REGISTRIES", scoped)
    all_reg = _FakeRegistry("all")
    monkeypatch.setattr(disc._state, "_registry", all_reg)
    return fakes, all_reg


@pytest.mark.parametrize("name", ["npm", "pypi", "official", "mcpregistry", "glama"])
async def test_search_uses_the_named_registry_only(fake_registries, name):
    fakes, all_reg = fake_registries
    out = await disc.search("weather", registry=name, limit=3)
    assert f"{name}-server" in out
    assert fakes[name].queries == [("weather", 3)]
    assert all_reg.queries == []
    assert all(f.queries == [] for n, f in fakes.items() if n != name)


async def test_search_default_uses_all_registries(fake_registries):
    fakes, all_reg = fake_registries
    out = await disc.search("weather")
    assert "all-server" in out
    assert all_reg.queries and all(f.queries == [] for f in fakes.values())


async def test_search_smithery_explains_the_shutdown_without_searching(fake_registries):
    fakes, all_reg = fake_registries
    out = await disc.search("weather", registry="smithery")
    assert "Smithery shut down" in out
    assert all_reg.queries == [] and all(f.queries == [] for f in fakes.values())


async def test_search_with_no_results_suggests_another_query(monkeypatch):
    monkeypatch.setattr(disc._state, "_registry", _FakeRegistry("all", results=False))
    out = await disc.search("nothing-matches")
    assert out.startswith("No servers found for 'nothing-matches'")


# --- status(): persistent connection health ----------------------------------


@pytest.fixture
def pool(monkeypatch):
    added = []

    def add(name, *, alive=True, busy=False, ping=True):
        proc = make_mock_process(returncode=None if alive else 1)
        entry = _PoolEntry(proc=proc, install_cmd=["x", name], started_at=0.0)
        entry.name = name
        if busy:
            # A call in flight holds the lock; status() must not ping behind it.
            entry.lock._locked = True  # noqa: SLF001 - simulate a held asyncio.Lock
        key = f'["x", "{name}"]'
        _process_pool[key] = entry
        added.append((key, entry, ping))
        return entry

    async def fake_ping(entry):
        for _, e, ping in added:
            if e is entry:
                if ping is None:
                    raise AssertionError("busy connection must not be pinged")
                return ping
        return False

    monkeypatch.setattr(disc, "_ping", fake_ping)
    yield add
    for key, _, _ in added:
        _process_pool.pop(key, None)
        session["connections"].pop(key, None)


async def test_status_labels_connection_health(pool):
    pool("ok", ping=True)
    pool("stuck", ping=False)
    pool("gone", alive=False, ping=False)
    pool("working", busy=True, ping=None)
    out = await disc.status()
    assert "PERSISTENT CONNECTIONS (4)" in out
    lines = {ln.strip().split(" ", 1)[0]: ln for ln in out.splitlines()}
    assert "alive+responsive" in lines["ok"]
    assert "alive+unresponsive" in lines["stuck"]
    assert "dead" in lines["gone"]
    assert "alive+busy" in lines["working"]


async def test_status_survives_a_ping_that_raises(pool, monkeypatch):
    pool("flaky")

    async def boom(entry):
        raise TimeoutError

    monkeypatch.setattr(disc, "_ping", boom)
    out = await disc.status()
    assert "alive+unresponsive" in out
