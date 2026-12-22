"""test() on a registry server stays on its 0–100 scale.

Before: the static checks added up to 60 and full mode added up to 50 for live
calls, so a good server scored 110/100 in full mode and at most 60/100 (Fair)
in basic mode. Now the static checks are scaled to the whole score in basic
mode and to half of it in full mode, like test() on a connect()'d server.
"""

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


def _tool(name):
    return {
        "name": name,
        "description": f"{name} does one clear thing.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    }


def _server(n_tools):
    from kitsune_mcp.registry import ServerInfo

    return ServerInfo(
        id="good-server",
        name="good-server",
        description="A server with a proper description",
        source="official",
        transport="stdio",
        url="",
        install_cmd=["npx", "-y", "good-server"],
        credentials={},
        tools=[_tool(f"get_{i}") for i in range(n_tools)],
        token_cost=0,
    )


def _score(out: str) -> int:
    return int(out.split("Score: ", 1)[1].split("/100", 1)[0])


async def _run(level, n_tools=5, is_error=False):
    from kitsune_mcp.tools.exec import test as quality_test

    transport = AsyncMock()
    transport.execute_raw = AsyncMock(
        return_value={"content": [{"type": "text", "text": "x"}], "isError": is_error}
    )
    with (
        patch("kitsune_mcp.tools._state._registry") as reg,
        patch("kitsune_mcp.tools._state.transport_for_exec", return_value=transport),
        patch("kitsune_mcp.tools.exec.guard_call", AsyncMock(return_value=None)),
    ):
        reg.get_server = AsyncMock(return_value=_server(n_tools))
        return await quality_test("good-server", level=level)


@pytest.mark.asyncio
async def test_full_mode_never_exceeds_100():
    out = await _run("full")
    assert _score(out) == 100, out
    assert "(Excellent)" in out


@pytest.mark.asyncio
async def test_basic_mode_perfect_server_scores_100():
    out = await _run("basic")
    assert _score(out) == 100, out


@pytest.mark.asyncio
async def test_full_mode_small_server_is_not_penalised_for_tool_count():
    out = await _run("full", n_tools=2)
    assert _score(out) == 100, out


@pytest.mark.asyncio
async def test_full_mode_failing_calls_cost_half_the_score():
    out = await _run("full", is_error=True)
    assert _score(out) == 50, out
