"""Private SDK registration helpers.

MCPServer has public remove_tool and remove_prompt, but no remove_resource and
no way to add a pre-built Tool, so those two still reach into its managers.
"""

import contextlib
from typing import Any

from mcp.server.lowlevel.server import NotificationOptions
from mcp.shared.subscriptions import PromptsListChanged, ResourcesListChanged, ToolsListChanged

# Kitsune's tool, resource and prompt lists change at runtime (shapeshift, reload,
# craft). Clients that follow the spec ignore list-changed notifications unless
# initialize says listChanged: true, and MCPServer has no option to say so.
_LIST_CHANGED = NotificationOptions(
    prompts_changed=True, resources_changed=True, tools_changed=True
)


def _assert_internals(mcp: Any) -> None:
    """Verify MCPServer still has the private fields we depend on."""
    rm = getattr(mcp, "_resource_manager", None)
    if rm is None or not hasattr(rm, "_resources"):
        raise RuntimeError(
            "MCPServer internals changed: _resource_manager._resources missing. "
            "Update kitsune_mcp/_fastmcp_compat.py."
        )
    low = getattr(mcp, "_lowlevel_server", None)
    if low is None or not hasattr(low, "create_initialization_options"):
        raise RuntimeError(
            "MCPServer internals changed: _lowlevel_server.create_initialization_options missing. "
            "Update kitsune_mcp/_fastmcp_compat.py."
        )
    if getattr(mcp, "_subscriptions", None) is None:
        raise RuntimeError(
            "MCPServer internals changed: _subscriptions missing. Update kitsune_mcp/_fastmcp_compat.py."
        )


def advertise_list_changed(mcp: Any) -> None:
    """Make initialize advertise listChanged for tools, resources and prompts."""
    low = mcp._lowlevel_server
    original = low.create_initialization_options

    def create_initialization_options(
        notification_options: Any = None, *args: Any, **kwargs: Any
    ) -> Any:
        return original(notification_options or _LIST_CHANGED, *args, **kwargs)

    low.create_initialization_options = create_initialization_options


async def notify_lists_changed(
    mcp: Any, ctx: Any, *, tools: bool = True, resources: bool = False, prompts: bool = False
) -> None:
    """Tell the client its lists changed, on both protocol eras.

    Handshake-era clients get notifications on the session; 2026-07-28+ clients
    only hear them through subscriptions/listen, which reads the server's bus.
    Failures are swallowed: a missed notification must not fail the tool call.
    """
    session = getattr(ctx, "session", None) if ctx is not None else None
    bus = getattr(mcp, "_subscriptions", None)
    sends = [
        (tools, "send_tool_list_changed", ToolsListChanged),
        (resources, "send_resource_list_changed", ResourcesListChanged),
        (prompts, "send_prompt_list_changed", PromptsListChanged),
    ]
    for wanted, method, event in sends:
        if not wanted:
            continue
        if session is not None:
            with contextlib.suppress(Exception):
                await getattr(session, method)()
        if bus is not None:
            with contextlib.suppress(Exception):
                await bus.publish(event())


def remove_resource(mcp: Any, uri: str) -> bool:
    """Unregister a resource by URI. Returns True if it was present."""
    rm = getattr(mcp, "_resource_manager", None)
    if rm is None:
        return False
    return rm._resources.pop(uri, None) is not None


def add_tool_object(mcp: Any, tool: Any) -> bool:
    """Register a pre-built Tool (MCPServer only builds them from functions).

    Returns False if a tool with that name exists, matching add_tool(), which
    keeps the existing one.
    """
    tm = getattr(mcp, "_tool_manager", None)
    if tm is None or not hasattr(tm, "_tools"):
        raise RuntimeError(
            "MCPServer internals changed: _tool_manager._tools missing. "
            "Update kitsune_mcp/_fastmcp_compat.py."
        )
    if tool.name in tm._tools:
        return False
    tm._tools[tool.name] = tool
    return True
