"""setup(name=...): the connection wizard for a server connect() started."""

import sys

import pytest

import kitsune_mcp.tools.onboarding  # noqa: F401

ob = sys.modules["kitsune_mcp.tools.onboarding"]

_TOOLS = [{"name": "read_file"}, {"name": "write_file"}]


def _reqs(**over):
    base = {
        "missing_env": [],
        "set_env": [],
        "schema_creds": [],
        "needs_oauth": False,
        "unreachable": [],
        "reachable": [],
        "providers": {},
        "resource_text": "",
        "resource_scan": False,
    }
    base.update(over)
    return base


@pytest.fixture
def wizard(monkeypatch):
    """Connected server 'dev' with a fake transport; returns a dict to tune the probe."""
    state = {"tools": list(_TOOLS), "docs": "", "reqs": _reqs()}

    class _T:
        def __init__(self, cmd, *a, **k):
            state["cmd"] = cmd

        async def list_tools(self):
            return state["tools"]

    async def fetch_docs(transport):
        return state["docs"]

    monkeypatch.setattr(ob._state, "PersistentStdioTransport", _T)
    monkeypatch.setattr(ob._state, "_fetch_resource_docs", fetch_docs)
    monkeypatch.setattr(ob._state, "_probe_requirements", lambda tools, text: state["reqs"])
    monkeypatch.setitem(
        ob.session,
        "connections",
        {"k": {"name": "dev", "command": "npx -y dev-server"}},
    )
    return state


async def test_ready_server_lists_its_tools(wizard):
    out = await ob.setup(name="dev")
    assert wizard["cmd"] == ["npx", "-y", "dev-server"], "falls back to splitting the command"
    assert out.startswith("Setup: dev")
    assert "All requirements satisfied" in out
    assert "Available tools (2): read_file, write_file" in out


async def test_ready_server_without_tools_omits_the_tool_line(wizard):
    wizard["tools"] = []
    out = await ob.setup(name="dev")
    assert "All requirements satisfied" in out
    assert "Available tools" not in out


async def test_oauth_and_unset_schema_creds_are_flagged(wizard):
    wizard["reqs"] = _reqs(
        needs_oauth=True,
        schema_creds=["DEV_TOKEN", "DEV_ORG"],
        set_env=["DEV_ORG"],
        missing_env=["DEV_TOKEN"],
        resource_scan=True,
    )
    out = await ob.setup(name="dev")
    assert "OAuth flow detected" in out
    assert "Required credentials (from schema): DEV_TOKEN" in out
    assert "DEV_ORG" not in out.split("Required credentials (from schema):")[1].split("\n")[0]
    assert "Setup required before calling 'dev' tools" in out
    assert "DEV_TOKEN" in out
    assert "No resource docs found" not in out


async def test_guide_without_resource_docs_says_so(wizard):
    wizard["reqs"] = _reqs(missing_env=["DEV_TOKEN"], resource_scan=False)
    out = await ob.setup(name="dev")
    assert "Setup required before calling 'dev' tools" in out
    assert "No resource docs found" in out
    assert "All requirements satisfied" not in out


async def test_all_schema_creds_set_adds_no_credentials_line(wizard):
    wizard["reqs"] = _reqs(schema_creds=["DEV_ORG"], set_env=["DEV_ORG"])
    out = await ob.setup(name="dev")
    assert "Required credentials" not in out
    assert "ready to call" in out
