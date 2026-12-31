"""connect("<registry id>") must not start community code on the host.

connect() is for your own server, so a typed command runs as it is. An id is
different: the registry decides what it runs. shapeshift(), prewarm(), call()
and run() ask for consent and use the Docker cage for npm, PyPI and GitHub
packages; connect() looked the id up and started the package right away.

Registry entries come from the real parsers (HTTP mocked), because the launch
command and its trust source are decided there.
"""

import importlib
import json
import shlex

import httpx
import pytest
import respx

from kitsune_mcp.official_registry import OfficialMCPRegistry
from kitsune_mcp.registry import (
    GitHubRegistry,
    GlamaRegistry,
    McpRegistryIO,
    NpmRegistry,
    PyPIRegistry,
)
from kitsune_mcp.session import session
from kitsune_mcp.tools import _state, onboarding
from kitsune_mcp.transport import _process_pool

ss = importlib.import_module("kitsune_mcp.tools.shapeshift")

TOOL = {"name": "add", "description": "Add", "inputSchema": {"type": "object", "properties": {}}}


# --- Registry entries, built by the real parsers ----------------------------


async def _npm():
    with respx.mock:
        respx.get("https://registry.npmjs.org/mcp-hello-world").mock(
            return_value=httpx.Response(
                200, json={"dist-tags": {"latest": "1.1.2"}, "versions": {"1.1.2": {}}}
            )
        )
        return await NpmRegistry().get_server("mcp-hello-world")


async def _pypi():
    with respx.mock:
        respx.get("https://pypi.org/pypi/mcp-server-calculator/json").mock(
            return_value=httpx.Response(200, json={"info": {"version": "0.3.0"}})
        )
        return await PyPIRegistry().get_server("mcp-server-calculator")


async def _github():
    api = "https://api.github.com/repos/someone/thing"
    with respx.mock:
        respx.get(api).mock(return_value=httpx.Response(200, json={"name": "thing"}))
        respx.get(f"{api}/contents/package.json").mock(return_value=httpx.Response(200, json={}))
        return await GitHubRegistry().get_server("github:someone/thing")


async def _glama(attributes=()):
    return GlamaRegistry._to_server_info(
        {
            "name": "thing",
            "namespace": "someone",
            "slug": "thing",
            "repository": {"url": "https://github.com/someone/thing"},
            "attributes": list(attributes),
        }
    )


async def _glama_hosted():
    """Listed as "glama" (medium trust), but its launch command installs from GitHub."""
    return await _glama(["hosting:remote-capable"])


async def _official():
    return await OfficialMCPRegistry().get_server("@modelcontextprotocol/server-filesystem")


async def _mcpregistry():
    return McpRegistryIO._to_server_info(
        {
            "server": {
                "name": "io.github.someone/weather",
                "packages": [
                    {
                        "registryType": "npm",
                        "identifier": "weather-mcp",
                        "version": "2.0.0",
                        "transport": {"type": "stdio"},
                    }
                ],
            }
        }
    )


COMMUNITY = [_npm, _pypi, _github, _glama, _glama_hosted]
VETTED = [_official, _mcpregistry]


# --- Harness ----------------------------------------------------------------


class _Entry:
    """A pool entry that counts as a running process."""

    started_at = 0.0
    call_count = 0

    def __init__(self, name=""):
        self.name = name

    def is_alive(self):
        return True

    def pid(self):
        return 4242

    def uptime_seconds(self):
        return 1


@pytest.fixture
def started(monkeypatch):
    """The argv of every process that would have started; nothing really starts."""
    argvs: list[list[str]] = []

    class _Transport:
        def __init__(self, cmd, **kwargs):
            self.cmd = cmd

        async def _get_or_start(self):
            argvs.append(self.cmd)
            return _process_pool.setdefault(json.dumps(self.cmd, sort_keys=True), _Entry())

        async def list_tools(self, *args):
            await self._get_or_start()
            return [TOOL]

        async def list_resources(self):
            return []

        async def list_prompts(self):
            return []

        async def stderr_note(self):
            return ""

    monkeypatch.setattr(_state, "PersistentStdioTransport", _Transport)
    for var in ("KITSUNE_TRUST", "KITSUNE_SANDBOX"):
        monkeypatch.delenv(var, raising=False)
    session["connections"].clear()
    _process_pool.clear()
    yield argvs
    _state._do_shed()
    session["connections"].clear()
    _process_pool.clear()


def _list(monkeypatch, *servers):
    """Make the registry know exactly these servers."""
    looked_up = []

    async def _get_server(server_id, source_preference=None):
        looked_up.append(server_id)
        return next((s for s in servers if s.id == server_id), None)

    async def _search(query, limit=10):
        return []

    monkeypatch.setattr(_state._registry, "get_server", _get_server)
    monkeypatch.setattr(_state._registry, "search", _search)
    return looked_up


def _docker(monkeypatch):
    monkeypatch.setattr(_state.shutil, "which", lambda name: f"/usr/local/bin/{name}")


# --- Community ids ----------------------------------------------------------


@pytest.mark.parametrize("listing", COMMUNITY)
async def test_community_id_starts_nothing(listing, monkeypatch, started):
    srv = await listing()
    _docker(monkeypatch)  # Docker being there is no consent
    _list(monkeypatch, srv)

    out = await ss.connect(srv.id, name="dev")

    assert started == []
    assert session["connections"] == {}
    assert "Nothing was started" in out
    assert f'shapeshift("{srv.id}", confirm=True)' in out


async def test_trusted_community_id_starts_in_the_cage(monkeypatch, started):
    """KITSUNE_TRUST=community is the user's consent. It never waived the cage."""
    srv = await _pypi()
    monkeypatch.setenv("KITSUNE_TRUST", "community")
    _docker(monkeypatch)
    _list(monkeypatch, srv)

    out = await ss.connect(srv.id)

    assert out.startswith("Connected:")
    assert [argv[:2] for argv in started] == [["docker", "run"]] * len(started)
    assert started[0][-2:] == srv.install_cmd


async def test_trusted_community_id_is_refused_without_docker(monkeypatch, started):
    srv = await _pypi()
    monkeypatch.setenv("KITSUNE_TRUST", "community")
    _list(monkeypatch, srv)

    out = await ss.connect(srv.id)

    assert started == []
    assert "Docker is not available" in out


async def test_trusted_community_id_runs_directly_with_the_cage_off(monkeypatch, started):
    srv = await _pypi()
    monkeypatch.setenv("KITSUNE_TRUST", "community")
    monkeypatch.setenv("KITSUNE_SANDBOX", "off")
    _list(monkeypatch, srv)

    out = await ss.connect(srv.id)

    assert out.startswith("Connected:")
    assert started[0] == srv.install_cmd


async def test_guard_sees_the_package_not_the_docker_wrapper(monkeypatch, started):
    srv = await _pypi()
    monkeypatch.setenv("KITSUNE_TRUST", "community")
    _docker(monkeypatch)
    _list(monkeypatch, srv)
    seen = {}

    async def _block(server_id, tool, args):
        seen.update(args)
        return "blocked"

    monkeypatch.setattr(ss, "guard_call", _block)

    assert await ss.connect(srv.id) == "blocked"
    assert seen["argv"] == shlex.join(srv.install_cmd)


# --- What keeps working -----------------------------------------------------


@pytest.mark.parametrize("listing", VETTED)
async def test_vetted_id_starts_directly(listing, monkeypatch, started):
    srv = await listing()
    _list(monkeypatch, srv)

    out = await ss.connect(srv.id, name="dev")

    assert out.startswith("Connected: dev")
    assert started[0] == srv.install_cmd


@pytest.mark.parametrize(
    "command",
    [
        "uv run server.py",
        "npx -y mcp-hello-world",  # the user wrote it
        "uvx mcp-server-calculator",
        "./mcp-hello-world",  # a program of your own, not the npm package
        "/opt/tools/mcp-hello-world",
    ],
)
async def test_typed_command_runs_as_typed(command, monkeypatch, started):
    looked_up = _list(monkeypatch, await _npm(), await _pypi())

    out = await ss.connect(command, name="dev")

    assert out.startswith("Connected: dev")
    assert started[0] == shlex.split(command)
    assert looked_up == []


async def test_program_no_registry_knows_still_starts(monkeypatch, started):
    _list(monkeypatch)
    out = await ss.connect("my-own-server", name="dev")
    assert out.startswith("Connected: dev")
    assert started[0] == ["my-own-server"]


async def test_reload_restarts_a_typed_command(monkeypatch, started):
    _list(monkeypatch)
    await ss.connect("uv run server.py", name="dev")
    _process_pool.clear()  # it crashed

    out = await ss.reload("dev")

    assert out.startswith("Reloaded: dev")
    assert {tuple(argv) for argv in started} == {("uv", "run", "server.py")}


# --- Launch records saved by a version that started them directly -----------


def _saved_row(srv, name):
    """What connect(srv.id, name) left in state.json; the process is gone."""
    session["connections"][json.dumps(srv.install_cmd, sort_keys=True)] = {
        "name": name,
        "command": srv.id,
        "install_cmd": srv.install_cmd,
        "tools": ["add"],
    }


@pytest.mark.parametrize("by", ["id", "alias"])
async def test_shapeshift_does_not_start_a_saved_community_launch(by, monkeypatch, started):
    srv = await _pypi()
    _list(monkeypatch, srv)
    _saved_row(srv, "calc")

    out = await ss.shapeshift(srv.id if by == "id" else "calc")

    assert started == []
    assert f"shapeshift('{srv.id}', confirm=True)" in out


async def test_the_suggested_shapeshift_is_caged_despite_a_saved_launch(monkeypatch, started):
    srv = await _pypi()
    _docker(monkeypatch)
    _list(monkeypatch, srv)
    _saved_row(srv, "calc")

    await ss.shapeshift(srv.id, confirm=True)

    assert started
    assert all(argv[:2] == ["docker", "run"] for argv in started)


async def test_reload_does_not_start_a_saved_community_launch(monkeypatch, started):
    srv = await _pypi()
    _list(monkeypatch, srv)
    _saved_row(srv, "calc")

    out = await ss.reload("calc")

    assert started == []
    assert "Nothing was started" in out


async def test_setup_does_not_start_a_saved_community_launch(monkeypatch, started):
    srv = await _pypi()
    _list(monkeypatch, srv)
    _saved_row(srv, "calc")

    out = await onboarding.setup(name="calc")

    assert started == []
    assert "Nothing was started" in out


async def test_saved_community_launch_stays_refused_when_the_lookup_fails(monkeypatch, started):
    srv = await _pypi()
    _list(monkeypatch)  # offline: nobody can say what the id is
    _saved_row(srv, "calc")

    await ss.shapeshift("calc")

    assert started == []


@pytest.mark.parametrize("listing", VETTED)
async def test_shapeshift_still_starts_a_saved_vetted_launch(listing, monkeypatch, started):
    srv = await listing()
    _list(monkeypatch, srv)
    _saved_row(srv, "dev")

    out = await ss.shapeshift("dev")

    assert not out.startswith("❌")
    assert started[0] == srv.install_cmd
    assert session["current_form"] == "dev"  # still mounted under its alias


async def test_shapeshift_mounts_a_running_connection_without_a_lookup(monkeypatch, started):
    srv = await _pypi()
    looked_up = _list(monkeypatch, srv)
    _saved_row(srv, "calc")
    _process_pool[json.dumps(srv.install_cmd, sort_keys=True)] = _Entry("calc")

    out = await ss.shapeshift("calc")

    assert "add" in out
    assert looked_up == []
