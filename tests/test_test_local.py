"""test() scores the server you are building, not just registry packages.

Before: test('dev') on a connect()'d local server answered "Server not found in
registry — Poor", which contradicts the pitch (an agent testing the MCP server it is
building). Now a live connect() alias is scored on what a developer can fix: tool
descriptions, parameter descriptions, schema shape and name collisions, with a
per-tool fix list.
"""

import json
import os
import sys
from typing import Annotated
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import Field

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from tests.conftest import make_mock_process  # noqa: E402

GOOD_TOOL = {
    "name": "get_forecast",
    "description": "Return the 3-day weather forecast for a city.",
    "inputSchema": {
        "type": "object",
        "properties": {"city": {"type": "string", "description": "City name, e.g. 'Berlin'"}},
        "required": ["city"],
    },
}
BAD_TOOL = {
    "name": "do_it",
    "description": "",
    "inputSchema": {"type": "object", "properties": {"x": {"type": "string"}}},
}


@pytest.fixture
def dev_connection():
    """A live connect('uv run server.py', name='dev') as connect() leaves it."""
    from kitsune_mcp.session import session
    from kitsune_mcp.transport import _PoolEntry, _process_pool

    install_cmd = ["uv", "run", "server.py"]
    pool_key = json.dumps(install_cmd, sort_keys=True)
    entry = _PoolEntry(proc=make_mock_process(), install_cmd=install_cmd, started_at=0.0)
    entry.name = "dev"
    _process_pool[pool_key] = entry
    session["connections"][pool_key] = {"name": "dev", "command": "uv run server.py"}
    yield pool_key
    _process_pool.pop(pool_key, None)
    session["connections"].pop(pool_key, None)


def _tools(*tools):
    return patch(
        "kitsune_mcp.transport.PersistentStdioTransport.list_tools",
        AsyncMock(return_value=list(tools)),
    )


def _no_registry():
    return patch(
        "kitsune_mcp.tools._state._registry.get_server",
        AsyncMock(side_effect=AssertionError("a connect() alias must not hit registries")),
    )


@pytest.mark.asyncio
async def test_connected_server_is_scored_not_rejected(dev_connection):
    from kitsune_mcp.tools import exec as exec_mod

    with _tools(GOOD_TOOL), _no_registry():
        out = await exec_mod.test("dev")
    assert "not found in registry" not in out
    assert out.startswith("Score: 100/100 (Excellent) — dev (local)")


@pytest.mark.asyncio
async def test_weak_definitions_lower_score_and_name_the_fix(dev_connection):
    from kitsune_mcp.tools import exec as exec_mod

    with _tools(GOOD_TOOL, BAD_TOOL), _no_registry():
        out = await exec_mod.test("dev")
    score = int(out.split("/100")[0].removeprefix("Score: "))
    assert score < 90
    assert "do_it: add a tool description" in out
    assert "do_it.x: add a parameter description" in out
    assert "do_it: declare 'required'" in out
    assert "get_forecast" not in out.split("Fix list:")[1]


async def _sdk_tool(fn):
    """The definition the real MCP SDK generates for *fn*, as tools/list sends it."""
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("t")
    server.tool()(fn)
    (tool,) = await server.list_tools()
    return tool.model_dump(by_alias=True, exclude_none=True)


@pytest.mark.asyncio
async def test_sdk_tool_with_only_optional_arguments_gets_full_marks(dev_connection):
    """The SDK leaves 'required' out when every argument has a default."""
    from kitsune_mcp.tools import exec as exec_mod

    def list_cities(
        country: Annotated[str, Field(description="ISO country code")] = "DE",
        prefix: Annotated[str | None, Field(description="First letters of the name")] = None,
    ) -> str:
        """List the cities this server has weather for."""
        return ""

    tool = await _sdk_tool(list_cities)
    assert "required" not in tool["inputSchema"]
    with _tools(tool), _no_registry():
        out = await exec_mod.test("dev")
    assert out.startswith("Score: 100/100 (Excellent)")
    assert "Fix list:" not in out


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "default": "DE"},
        {"type": "string", "default": None},
        {"type": ["string", "null"]},
        {"type": "null"},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"oneOf": [{"type": "null"}, {"type": "integer"}]},
    ],
)
def test_optional_argument_needs_no_required_key(schema):
    from kitsune_mcp.tools.exec import _definition_checks

    tool = {
        "name": "list_cities",
        "description": "List the cities this server knows.",
        "inputSchema": {
            "type": "object",
            "properties": {"country": {**schema, "description": "ISO country code"}},
        },
    }
    assert _definition_checks([tool])[0::2] == (70, [])


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        {"anyOf": "null"},  # malformed: must not crash the score
        True,
    ],
)
def test_unclear_argument_without_required_key_is_flagged_by_name(schema):
    """One argument with a default doesn't make the other one clear."""
    from kitsune_mcp.tools.exec import _definition_checks

    tool = {
        "name": "forecast",
        "description": "Return the weather forecast for a city.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "default": 3, "description": "Days ahead"},
                "city": schema,
            },
        },
    }
    _, checks, fixes = _definition_checks([tool])
    (hint,) = [f for f in fixes if "required" in f]
    assert hint.startswith("forecast: ") and "city" in hint and "days" not in hint
    assert any("(+0/10)" in c for c in checks)


@pytest.mark.asyncio
async def test_collision_with_base_tool_is_flagged(dev_connection):
    from kitsune_mcp.tools import exec as exec_mod

    clash = dict(GOOD_TOOL, name="call")
    with _tools(clash), _no_registry():
        out = await exec_mod.test("dev")
    assert "call: rename" in out


@pytest.mark.asyncio
async def test_no_tools_is_poor(dev_connection):
    from kitsune_mcp.tools import exec as exec_mod

    with _tools(), _no_registry():
        out = await exec_mod.test("dev")
    assert out.startswith("Score: 0/100 (Poor)")
    assert "tools/list returned no tools" in out


@pytest.mark.asyncio
async def test_full_mode_calls_tools_on_the_connected_process(dev_connection):
    from kitsune_mcp.tools import exec as exec_mod

    execute = AsyncMock(return_value={"content": [{"type": "text", "text": "sunny"}]})
    with (
        _tools(GOOD_TOOL),
        _no_registry(),
        patch("kitsune_mcp.transport.PersistentStdioTransport.execute_raw", execute),
    ):
        out = await exec_mod.test("dev", level="full")
    execute.assert_awaited_once()
    assert execute.await_args.args[:2] == ("get_forecast", {"city": "test"})
    assert "get_forecast() callable" in out
    assert out.startswith("Score: 100/100")


@pytest.mark.asyncio
async def test_full_mode_failing_tool_halves_score(dev_connection):
    from kitsune_mcp.tools import exec as exec_mod

    execute = AsyncMock(
        return_value={"content": [{"type": "text", "text": "boom"}], "isError": True}
    )
    with (
        _tools(GOOD_TOOL),
        _no_registry(),
        patch("kitsune_mcp.transport.PersistentStdioTransport.execute_raw", execute),
    ):
        out = await exec_mod.test("dev", level="full")
    assert out.startswith("Score: 50/100")


@pytest.mark.asyncio
async def test_dead_connection_falls_back_to_registry(dev_connection):
    """A connection row restored from state.json has no process: don't score it."""
    from kitsune_mcp.tools import exec as exec_mod
    from kitsune_mcp.transport import _process_pool

    _process_pool.pop(dev_connection)
    with patch("kitsune_mcp.tools._state._registry.get_server", AsyncMock(return_value=None)):
        out = await exec_mod.test("dev")
    assert "not found in registry" in out
    assert "connect(" in out  # the miss explains how to test a local server
