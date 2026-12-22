"""test("full"), reload() and mounting tell a developer the truth about their server.

Found in an external review of 0.28.4 and reproduced: full mode called a tool
named delete_record with a dummy id, read "No errors detected" as a failure and
gave full marks when nothing was called; reload() dropped a tools=[...]
selection; mounted descriptions were cut at 120 characters.
"""

import importlib
import json
import shlex
import sys

import pytest

import server  # noqa: F401  registers Kitsune's tools
from kitsune_mcp.app import mcp
from kitsune_mcp.session import session

ex = importlib.import_module("kitsune_mcp.tools.exec")
ss = importlib.import_module("kitsune_mcp.tools.shapeshift")

LONG = (
    "Check a file for problems. " + "Run lint() first. " * 10 + "Never use it on production data."
)

_SERVER = """
import pathlib
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

mcp = MCPServer("fidelity")
LOG = pathlib.Path(__file__).with_name("calls.log")

def note(name):
    with LOG.open("a") as f:
        f.write(name + "\\n")

{tools}
mcp.run()
"""

_TOOLS = {
    "get_report": f"""
@mcp.tool(description={LONG!r})
def get_report() -> str:
    note("get_report")
    return "No errors detected"
""",
    "get_secret": """
@mcp.tool(description="Read a secret that needs permission")
def get_secret() -> str:
    note("get_secret")
    raise ToolError("Permission denied")
""",
    "delete_record": """
@mcp.tool(description="Delete a customer record for good")
def delete_record(record_id: str) -> str:
    note("delete_record")
    return "done"
""",
    "summarize": """
@mcp.tool(description="Summarize the last report", annotations=ToolAnnotations(readOnlyHint=True))
def summarize() -> str:
    note("summarize")
    return "all good"
""",
    "get_and_reset": """
@mcp.tool(description="Read the counter, then clear it", annotations=ToolAnnotations(readOnlyHint=False))
def get_and_reset() -> str:
    note("get_and_reset")
    return "0"
""",
}


def _write(path, *names):
    path.write_text(_SERVER.format(tools="\n".join(_TOOLS[n] for n in names)))


@pytest.fixture
async def dev(tmp_path):
    """dev(*tool_names) writes a real server and connects it as 'fidelity-dev'."""
    path = tmp_path / "srv.py"

    async def start(*names):
        _write(path, *names)
        out = await ss.connect(shlex.join([sys.executable, str(path)]), name="fidelity-dev")
        assert out.startswith("Connected:"), out
        return path

    yield start
    await ss.shapeshift("", None)
    await ss.release("fidelity-dev")
    for key in [k for k, c in session["connections"].items() if c.get("name") == "fidelity-dev"]:
        session["connections"].pop(key)


def _called(path):
    log = path.with_name("calls.log")
    return log.read_text().split() if log.exists() else []


def _score(out):
    return int(out.split("Score: ", 1)[1].split("/100", 1)[0])


# --- test(level="full") ------------------------------------------------------


async def test_full_calls_only_tools_that_look_read_only(dev):
    path = await dev("get_report", "delete_record", "summarize", "get_and_reset")
    out = await ex.test("fidelity-dev", "full")
    assert sorted(_called(path)) == ["get_report", "summarize"]
    assert "2 of 4 tools" in out
    assert "delete_record" in out and "get_and_reset" in out  # named as not called


async def test_full_uses_is_error_not_the_words_in_the_result(dev):
    await dev("get_report", "get_secret")
    out = await ex.test("fidelity-dev", "full")
    assert "✅ get_report()" in out  # says "No errors detected"
    assert "✅ get_secret()" not in out  # "Permission denied", isError
    assert "Permission denied" in out


async def test_full_gives_no_credit_for_calls_that_never_ran(dev):
    await dev("delete_record")
    basic = await ex.test("fidelity-dev")
    full = await ex.test("fidelity-dev", "full")
    assert _score(full) == _score(basic)
    assert "incomplete" in full.splitlines()[0]


async def test_partial_coverage_is_marked_incomplete(dev):
    await dev("get_report", "delete_record")
    assert "incomplete" in (await ex.test("fidelity-dev", "full")).splitlines()[0]


async def test_all_tools_called_is_not_marked_incomplete(dev):
    await dev("get_report", "summarize")
    assert "incomplete" not in await ex.test("fidelity-dev", "full")


# --- reload() ----------------------------------------------------------------


async def test_reload_keeps_the_mounted_selection(dev):
    path = await dev("get_report", "summarize")
    await ss.shapeshift("fidelity-dev", None, tools=["get_report"])
    _write(path, "get_report", "summarize", "delete_record")
    out = await ss.reload("fidelity-dev", None)
    assert session["shapeshift_tools"] == ["get_report"]
    assert "delete_record" in out  # new, not mounted: say so


async def test_reload_reports_a_selected_tool_that_is_gone(dev):
    path = await dev("get_report", "summarize")
    await ss.shapeshift("fidelity-dev", None, tools=["get_report", "summarize"])
    _write(path, "get_report")
    out = await ss.reload("fidelity-dev", None)
    assert session["shapeshift_tools"] == ["get_report"]
    assert "No longer on the server: summarize" in out


async def test_selection_survives_a_reload_where_every_selected_tool_was_gone(dev):
    path = await dev("get_report", "summarize")
    await ss.shapeshift("fidelity-dev", None, tools=["summarize"])
    _write(path, "get_report")
    assert "remount failed" in await ss.reload("fidelity-dev", None)
    _write(path, "get_report", "summarize")
    await ss.reload("fidelity-dev", None)
    assert session["shapeshift_tools"] == ["summarize"]


async def test_mounting_everything_clears_the_selection(dev):
    await dev("get_report", "summarize")
    await ss.shapeshift("fidelity-dev", None, tools=["get_report"])
    await ss.shapeshift("fidelity-dev", None)
    out = await ss.reload("fidelity-dev", None)
    assert sorted(session["shapeshift_tools"]) == ["get_report", "summarize"]
    assert "Not mounted" not in out


# --- descriptions ------------------------------------------------------------


async def test_mounted_description_is_the_servers_own(dev):
    await dev("get_report")
    await ss.shapeshift("fidelity-dev", None)
    tool = next(t for t in await mcp.list_tools() if t.name == "get_report")
    assert tool.description == LONG


def test_resource_and_prompt_descriptions_are_not_cut(monkeypatch):
    sh = importlib.import_module("kitsune_mcp.shapeshift")
    seen = {}
    monkeypatch.setattr(sh.mcp, "add_resource", lambda r: seen.update(resource=r.description))
    monkeypatch.setattr(sh.mcp, "add_prompt", lambda p: seen.update(prompt=p.description))
    sh._register_proxy_resources(None, [{"uri": "memo://x", "name": "x", "description": LONG}])
    sh._register_proxy_prompts(None, [{"name": "p", "description": LONG}])
    assert seen == {"resource": LONG, "prompt": LONG}


# --- bench() -----------------------------------------------------------------


async def test_bench_counts_a_result_that_mentions_errors_as_success(monkeypatch):
    from kitsune_mcp.registry import ServerInfo

    class _T:
        async def execute_raw(self, tool, args, config):
            return {"content": [{"type": "text", "text": json.dumps({"error_count": 0})}]}

    async def get_server(_sid):
        return ServerInfo(id="s", name="s", description="", source="official", transport="stdio")

    monkeypatch.setattr(ex._state._registry, "get_server", get_server)
    monkeypatch.setattr(ex._state, "transport_for_exec", lambda *a, **k: _T())
    out = await ex.bench("s", "get_stats", {}, iterations=3)
    assert "(3/3 succeeded)" in out
