"""Kitsune must advertise listChanged, or clients drop its list-changed notifications.

Spec-following clients (Claude Code among them) ignore notifications/tools/list_changed
from a server whose initialize result says tools.listChanged is false. Then a
shapeshifted server's tools never appear natively and only call() works.
"""

import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

_REPO = Path(__file__).resolve().parent.parent


def test_initialization_options_advertise_list_changed():
    from kitsune_mcp.app import mcp

    caps = mcp._lowlevel_server.create_initialization_options().capabilities
    assert caps.tools is not None and caps.tools.list_changed is True
    assert caps.resources is not None and caps.resources.list_changed is True
    assert caps.prompts is not None and caps.prompts.list_changed is True


def test_modern_protocol_capabilities_advertise_list_changed():
    from kitsune_mcp.app import mcp

    caps = mcp._lowlevel_server.get_capabilities(protocol_version=MODERN_PROTOCOL_VERSIONS[-1])
    assert caps.tools is not None and caps.tools.list_changed is True


@pytest.mark.asyncio
async def test_stdio_initialize_result_advertises_tools_list_changed():
    params = StdioServerParameters(
        command=sys.executable, args=[str(_REPO / "server.py")], cwd=str(_REPO)
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
    assert init.capabilities.tools is not None
    assert init.capabilities.tools.list_changed is True


@pytest.mark.asyncio
async def test_notify_reaches_session_and_subscription_bus():
    from unittest.mock import AsyncMock, MagicMock

    from mcp.shared.subscriptions import PromptsListChanged, ToolsListChanged

    from kitsune_mcp._fastmcp_compat import notify_lists_changed

    ctx = MagicMock()
    ctx.session.send_tool_list_changed = AsyncMock()
    ctx.session.send_prompt_list_changed = AsyncMock()
    ctx.session.send_resource_list_changed = AsyncMock()
    server = MagicMock()
    server._subscriptions.publish = AsyncMock()

    await notify_lists_changed(server, ctx, prompts=True)

    ctx.session.send_tool_list_changed.assert_awaited_once()
    ctx.session.send_prompt_list_changed.assert_awaited_once()
    ctx.session.send_resource_list_changed.assert_not_awaited()
    published = [type(c.args[0]) for c in server._subscriptions.publish.await_args_list]
    assert published == [ToolsListChanged, PromptsListChanged]


@pytest.mark.asyncio
async def test_notify_survives_a_failing_session():
    from unittest.mock import AsyncMock, MagicMock

    from kitsune_mcp._fastmcp_compat import notify_lists_changed

    ctx = MagicMock()
    ctx.session.send_tool_list_changed = AsyncMock(side_effect=RuntimeError("closed"))
    server = MagicMock()
    server._subscriptions.publish = AsyncMock()

    await notify_lists_changed(server, ctx)

    server._subscriptions.publish.assert_awaited_once()
