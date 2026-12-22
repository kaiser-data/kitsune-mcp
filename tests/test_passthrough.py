"""Mounted tools pass schemas, arguments and results through unchanged (Codex P1).

A real mcp SDK server runs on localhost; its tools are mounted through
Kitsune's shapeshift registration, and an MCP client session talks to
Kitsune itself, so everything below is what a real client would see.
"""

import base64
import socket
import threading
import time
from contextlib import asynccontextmanager
from typing import Literal

import anyio
import pytest
from mcp import ClientSession
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.memory import create_client_server_memory_streams
from pydantic import BaseModel

import kitsune_mcp.transport as tp
from kitsune_mcp import oauth
from kitsune_mcp.app import mcp as kitsune
from kitsune_mcp.shapeshift import _make_proxy_tool, _register_proxy_tools
from kitsune_mcp.transport import HTTPSSETransport

mcpserver = pytest.importorskip("mcp.server.mcpserver")
uvicorn = pytest.importorskip("uvicorn")

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class Filters(BaseModel):
    language: Literal["en", "de"] = "en"
    tags: list[str] = []


class Hit(BaseModel):
    title: str
    score: float


class Echoed(BaseModel):
    value: str | None
    was_null: bool


def _downstream():
    m = mcpserver.MCPServer("downstream")

    @m.tool(description="Search documents.")
    def find_docs(
        query: str,
        mode: Literal["fast", "deep"] = "fast",
        limit: int | None = None,
        filters: Filters | None = None,
    ) -> Hit:
        lang = filters.language if filters else "none"
        return Hit(title=f"{query}/{mode}/{limit}/{lang}", score=0.5)

    @m.tool()
    def echo(value: str | None = "default") -> Echoed:
        return Echoed(value=value, was_null=value is None)

    @m.tool()
    def fail() -> str:
        raise ToolError("downstream exploded")

    @m.tool()
    def picture() -> mcpserver.Image:
        return mcpserver.Image(data=PNG, format="png")

    @m.tool()
    def code() -> str:
        return "def f():\n\n\n    return  1   \n"

    return m


@asynccontextmanager
async def _open_client():
    server = kitsune._lowlevel_server
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(server.run, *server_streams, server.create_initialization_options())
            try:
                async with ClientSession(*client_streams) as client:
                    await client.initialize()
                    yield client
            finally:
                tasks.cancel_scope.cancel()


@pytest.fixture
async def mounted(tmp_path, monkeypatch):
    """Downstream server mounted into Kitsune; yields (open_client, downstream tool list).

    The client session is opened inside each test: its task group must be
    entered and left in the same task, which a yielding fixture cannot do.
    """
    import kitsune_mcp.utils as utils

    monkeypatch.setattr(oauth, "_KITSUNE_DIR", tmp_path / "oauth")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(
        uvicorn.Config(_downstream().streamable_http_app(), port=port, log_level="error")
    )
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.02)
    utils._http_client = None
    transport = HTTPSSETransport(f"http://127.0.0.1:{port}/mcp")
    tools = await transport.list_tools()
    names, failed = _register_proxy_tools("fixture", tools, transport, {})
    assert failed == [] and set(names) == {"find_docs", "echo", "fail", "picture", "code"}
    try:
        yield (
            _open_client,
            {t["name"]: t for t in tools},
        )
    finally:
        for n in names:
            kitsune.remove_tool(n)
        await tp.close_http_sessions()
        if utils._http_client is not None:
            await utils._http_client.aclose()
        utils._http_client = None
        srv.should_exit = True
        thread.join(timeout=10)


async def test_schemas_are_advertised_unchanged(mounted):
    open_client, downstream = mounted
    async with open_client() as client:
        listed = {t.name: t for t in (await client.list_tools()).tools}
        found = listed["find_docs"]
        assert found.input_schema == downstream["find_docs"]["inputSchema"]
        # The parts the old type-mapping lost:
        props = found.input_schema["properties"]
        assert props["mode"]["enum"] == ["fast", "deep"]
        assert {"type": "null"} in props["limit"]["anyOf"]
        assert "$defs" in found.input_schema and "Filters" in found.input_schema["$defs"]
        assert found.output_schema == downstream["find_docs"]["outputSchema"]


async def test_nested_enum_and_nullable_arguments_reach_the_server(mounted):
    open_client, _ = mounted
    async with open_client() as client:
        r = await client.call_tool(
            "find_docs",
            {"query": "q", "mode": "deep", "limit": None, "filters": {"language": "de"}},
        )
        assert not r.is_error
        assert r.structured_content == {"title": "q/deep/None/de", "score": 0.5}


async def test_explicit_null_is_forwarded_not_dropped(mounted):
    open_client, _ = mounted
    async with open_client() as client:
        r = await client.call_tool("echo", {"value": None})
        assert r.structured_content == {"value": None, "was_null": True}
        r = await client.call_tool("echo", {})
        assert r.structured_content == {"value": "default", "was_null": False}


async def test_invalid_arguments_are_rejected_against_the_real_schema(mounted):
    open_client, _ = mounted
    async with open_client() as client:
        r = await client.call_tool("find_docs", {"query": "q", "mode": "sideways"})
        assert r.is_error
        # Names the argument and the allowed values. Don't look for the rejected
        # value itself: mcp 2.4.0 stopped echoing input in validation errors.
        assert "mode" in r.content[0].text
        assert "'fast' or 'deep'" in r.content[0].text


async def test_downstream_error_keeps_is_error(mounted):
    open_client, _ = mounted
    async with open_client() as client:
        r = await client.call_tool("fail", {})
        assert r.is_error is True
        assert "downstream exploded" in r.content[0].text


async def test_image_content_is_relayed(mounted):
    open_client, _ = mounted
    async with open_client() as client:
        r = await client.call_tool("picture", {})
        assert r.content[0].type == "image"
        assert base64.b64decode(r.content[0].data) == PNG


async def test_whitespace_in_text_is_preserved(mounted):
    open_client, _ = mounted
    async with open_client() as client:
        r = await client.call_tool("code", {})
        assert r.content[0].text == "def f():\n\n\n    return  1   \n"


# ---------------------------------------------------------------------------
# Unit-level edge cases
# ---------------------------------------------------------------------------


class _Recorder(tp.BaseTransport):
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def execute(self, tool, args, config):  # pragma: no cover - not used
        return ""

    async def call_tool(self, tool, args, config):
        self.calls.append((tool, args))
        return self.result


async def test_unusable_schema_falls_back_to_permissive():
    schema = {"name": "t", "inputSchema": {"type": "object", "properties": {"a": {"type": 5}}}}
    tool = _make_proxy_tool("s", schema, _Recorder({"content": []}), {})
    assert tool.parameters == {"type": "object"}


async def test_kitsune_failure_becomes_is_error():
    t = _Recorder("⚠️  outcome unknown")
    tool = _make_proxy_tool("s", {"name": "t", "inputSchema": {"type": "object"}}, t, {})
    r = await tool.run({})
    assert r.is_error and "outcome unknown" in r.content[0].text


async def test_paths_are_not_rewritten_for_remote_servers(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    t = _Recorder({"content": []})
    tool = _make_proxy_tool("s", {"name": "t", "inputSchema": {"type": "object"}}, t, {})
    await tool.run({"path": str(link)})
    assert t.calls == [("t", {"path": str(link)})]


async def test_malformed_annotations_do_not_cost_the_tool():
    schema = {"name": "t", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": "x"}}
    tool = _make_proxy_tool("s", schema, _Recorder({"content": []}), {})
    assert tool.name == "t"


async def test_annotations_and_title_are_relayed():
    schema = {
        "name": "t",
        "title": "Nice Title",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    }
    tool = _make_proxy_tool("s", schema, _Recorder({"content": []}), {})
    assert tool.title == "Nice Title"
    assert tool.annotations.read_only_hint is True


async def test_name_collision_is_reported_not_hidden():
    from kitsune_mcp.shapeshift import _register_proxy_tools as reg

    tool = {"name": "dup_probe", "inputSchema": {"type": "object"}}
    first, _ = reg("a", [tool], _Recorder({"content": []}), {})
    try:
        names, failed = reg("b", [tool], _Recorder({"content": []}), {})
        assert names == [] and failed[0][0] == "dup_probe"
    finally:
        for n in first:
            kitsune.remove_tool(n)


class _LocalRecorder(tp.PersistentStdioTransport):
    """A local stdio transport with no process: records what would be sent."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    async def call_tool(self, tool, args, config):
        self.calls.append((tool, args))
        return self.result


async def test_paths_are_resolved_for_a_local_uncaged_server(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    t = _LocalRecorder({"content": []})
    tool = _make_proxy_tool("s", {"name": "t", "inputSchema": {"type": "object"}}, t, {})
    await tool.run({"path": str(link), "note": str(link)})
    # Only path-like keys are resolved; other strings pass through untouched.
    assert t.calls == [("t", {"path": str(real.resolve()), "note": str(link)})]


async def test_missing_path_target_is_left_alone(tmp_path):
    t = _LocalRecorder({"content": []})
    tool = _make_proxy_tool("s", {"name": "t", "inputSchema": {"type": "object"}}, t, {})
    missing = str(tmp_path / "nope" / ".." / "gone")
    await tool.run({"file_path": missing})
    assert t.calls == [("t", {"file_path": missing})]


def _schema(*props):
    return {
        "name": "t",
        "inputSchema": {"type": "object", "properties": {p: {"type": "string"} for p in props}},
    }


async def test_alias_is_remapped_when_schema_has_the_canonical_name():
    t = _Recorder({"content": []})
    tool = _make_proxy_tool("s", _schema("source", "target"), t, {})
    await tool.run({"from": "a", "to": "b"})
    assert t.calls == [("t", {"source": "a", "target": "b"})]


async def test_alias_never_overwrites_a_key_the_caller_sent():
    t = _Recorder({"content": []})
    tool = _make_proxy_tool("s", _schema("source"), t, {})
    await tool.run({"from": "alias", "source": "explicit"})
    assert t.calls == [("t", {"from": "alias", "source": "explicit"})]


async def test_alias_is_kept_when_schema_declares_it():
    t = _Recorder({"content": []})
    tool = _make_proxy_tool("s", _schema("from", "source"), t, {})
    await tool.run({"from": "a"})
    assert t.calls == [("t", {"from": "a"})]


async def test_alias_without_canonical_in_schema_is_forwarded_as_is():
    t = _Recorder({"content": []})
    tool = _make_proxy_tool("s", _schema("query"), t, {})
    await tool.run({"from": "a"})
    assert t.calls == [("t", {"from": "a"})]


async def test_non_object_schema_falls_back_to_permissive():
    schema = {"name": "t", "inputSchema": {"type": "array"}}
    tool = _make_proxy_tool("s", schema, _Recorder({"content": []}), {})
    assert tool.parameters == {"type": "object"}


async def test_guard_block_returns_is_error_and_does_not_call(monkeypatch):
    import kitsune_mcp.shapeshift as ss

    async def _deny(server_id, tool, args):
        return "⛔ denied by policy"

    monkeypatch.setattr(ss, "guard_call", _deny)
    t = _Recorder({"content": []})
    tool = _make_proxy_tool("s", {"name": "t", "inputSchema": {"type": "object"}}, t, {})
    r = await tool.run({})
    assert r.is_error and r.content[0].text == "⛔ denied by policy"
    assert t.calls == []


@pytest.mark.parametrize("is_error", [True, False])
async def test_malformed_result_is_relayed_as_text(is_error):
    raw = {"content": "not a list", "isError": is_error}
    tool = _make_proxy_tool(
        "s", {"name": "t", "inputSchema": {"type": "object"}}, _Recorder(raw), {}
    )
    r = await tool.run({})
    assert r.is_error is is_error
    assert len(r.content) == 1 and r.content[0].type == "text"


async def test_schema_without_type_gets_object_type_and_keeps_properties():
    # An MCP 2.x server rejects its own tools/list if any inputSchema lacks
    # "type", so one such downstream tool used to hide every Kitsune tool.
    raw = {"properties": {"q": {"type": "string"}}, "required": ["q"]}
    schema = {"name": "t", "inputSchema": raw}
    tool = _make_proxy_tool("s", schema, _Recorder({"content": []}), {})
    assert tool.parameters == {"type": "object", **raw}
    assert "type" not in raw  # the downstream schema dict is not mutated


async def test_tools_list_survives_a_downstream_schema_without_type():
    from kitsune_mcp.shapeshift import _make_proxy_tool as make

    tool = make(
        "s",
        {"name": "typeless_tool", "inputSchema": {"properties": {}}},
        _Recorder({"content": []}),
        {},
    )
    tools = kitsune._tool_manager._tools
    tools[tool.name] = tool
    try:
        server = kitsune._lowlevel_server
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    lambda: server.run(
                        server_streams[0], server_streams[1], server.create_initialization_options()
                    )
                )
                async with ClientSession(*client_streams) as c:
                    await c.initialize()
                    names = {t.name for t in (await c.list_tools()).tools}
                tg.cancel_scope.cancel()
        assert "typeless_tool" in names
    finally:
        tools.pop(tool.name, None)
