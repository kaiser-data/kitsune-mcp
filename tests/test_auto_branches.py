"""Branch coverage for auto(): key handling, server pick, tool pick, arg inference, guard."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kitsune_mcp.registry import ServerInfo


def _schema(name, desc="", required=None, props=None):
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": props or {},
            "required": required or [],
        },
    }


def _srv(id_, tools=None, credentials=None, description=""):
    return ServerInfo(
        id=id_,
        name=id_,
        description=description,
        source="mcpregistry",
        transport="http",
        url=f"https://{id_}.example/mcp",
        install_cmd=[],
        credentials=credentials or {},
        tools=tools
        if tools is not None
        else [_schema("search", props={"query": {"type": "string"}})],
    )


def _ok(text):
    return {"content": [{"type": "text", "text": text}]}


async def _auto(servers, outcomes=None, search=None, guard=None, **kwargs):
    """Run auto() against a mocked registry; returns (result, calls)."""
    outcomes = outcomes or {}
    calls: list[tuple[str, str, dict]] = []
    by_id = {s.id: s for s in servers}

    def make_transport(server_id, srv):
        t = MagicMock()

        async def call_tool(tool, args, config):
            calls.append((server_id, tool, args))
            return outcomes.get(server_id, _ok(f"{server_id} ran"))

        t.call_tool = call_tool
        return t

    with (
        patch("kitsune_mcp.tools._state._registry") as reg,
        patch("kitsune_mcp.tools._state.shutil.which", return_value=None),
        patch("kitsune_mcp.tools._state._get_transport", side_effect=make_transport),
        patch(
            "kitsune_mcp.tools.onboarding.guard_call",
            AsyncMock(return_value=guard),
        ),
    ):
        reg.search = AsyncMock(side_effect=search or (lambda q, limit=5: servers))
        reg.get_server = AsyncMock(side_effect=lambda sid, source_preference=None: by_id.get(sid))
        reg.last_registry_errors = {}
        from kitsune_mcp.tools import auto

        result = await auto(**kwargs)
    return result, calls


class TestAutoKeys:
    async def test_invalid_key_value_is_rejected_before_anything_runs(self):
        result, calls = await _auto([_srv("a")], task="web search", keys={"A_TOKEN": "x\ny"})
        assert "line break" in result
        assert calls == []

    async def test_failed_env_write_is_reported_not_hidden(self, monkeypatch):
        monkeypatch.delenv("A_TOKEN", raising=False)
        with patch("kitsune_mcp.tools.onboarding._save_to_env", return_value=False) as save:
            result, calls = await _auto(
                [_srv("a")],
                task="web search",
                arguments={"query": "x"},
                server_hint="a",
                keys={"a_token": "secret-value"},
            )
        save.assert_called_once_with("A_TOKEN", "secret-value")
        assert calls, "the call should still run with the session-only key"
        assert "Not saved to .env" in result
        assert "A_TOKEN" in result
        assert "secret-value" not in result

    async def test_failed_env_write_is_reported_on_a_blocked_result_too(self):
        with patch("kitsune_mcp.tools.onboarding._save_to_env", return_value=False):
            result, _ = await _auto([], task="web search", keys={"A_TOKEN": "secret-value"})
        assert "No servers found" in result
        assert "Not saved to .env" in result

    async def test_successful_env_write_adds_no_warning(self):
        with patch("kitsune_mcp.tools.onboarding._save_to_env", return_value=True):
            result, _ = await _auto(
                [_srv("a")],
                task="web search",
                arguments={"query": "x"},
                server_hint="a",
                keys={"A_TOKEN": "secret-value"},
            )
        assert "Not saved" not in result
        assert result == "a ran"


class TestAutoServerPick:
    @pytest.mark.usefixtures("sandbox_off")
    async def test_unknown_server_hint_is_used_verbatim(self):
        result, calls = await _auto([], task="x", tool_name="t", server_hint="nowhere")
        assert calls == [("nowhere", "t", {})]

    async def test_falls_back_to_raw_task_when_keywords_find_nothing(self):
        seen: list[str] = []
        srv = _srv("a")

        def search(q, limit=5):
            seen.append(q)
            return [srv] if len(seen) > 1 else []

        result, calls = await _auto(
            [srv], search=search, task="please tell me the weather", arguments={"query": "x"}
        )
        assert len(seen) == 2 and seen[1] == "please tell me the weather"
        assert calls and calls[0][0] == "a"

    async def test_missing_credentials_block_with_retry_line(self, monkeypatch):
        monkeypatch.delenv("A_API_KEY", raising=False)
        srv = _srv("a", credentials={"aApiKey": "API key from a.example"})
        result, calls = await _auto([srv], task="x", server_hint="a")
        assert calls == []
        assert "needs credentials" in result
        assert "A_API_KEY" in result
        assert 'server_hint="a"' in result


class TestAutoToolPick:
    async def test_best_scoring_tool_is_chosen(self):
        tools = [
            _schema("list_files", "list a directory"),
            _schema(
                "get_weather", "current weather for a city", ["city"], {"city": {"type": "string"}}
            ),
        ]
        result, calls = await _auto(
            [_srv("w", tools=tools)], task="weather", server_hint="w", arguments={"city": "Oslo"}
        )
        assert calls == [("w", "get_weather", {"city": "Oslo"})]

    async def test_no_matching_tool_lists_them(self):
        tools = [_schema("alpha", "first"), _schema("beta", "second")]
        result, calls = await _auto([_srv("w", tools=tools)], task="zzz", server_hint="w")
        assert calls == []
        assert "Available tools" in result
        assert "alpha — first" in result and "beta — second" in result


class TestAutoArgInference:
    async def test_adapter_arguments_are_used(self):
        adapter = MagicMock()
        adapter.infer_args.return_value = {"owner": "acme", "repo": "api"}
        tool = _schema("list_issues", required=["owner", "repo"])
        with patch("kitsune_mcp.tools.onboarding.get_adapter", return_value=adapter):
            _, calls = await _auto(
                [_srv("gh", tools=[tool])], task="list issues on acme/api", server_hint="gh"
            )
        assert calls == [("gh", "list_issues", {"owner": "acme", "repo": "api"})]

    async def test_uninferable_required_param_returns_hint(self):
        tool = _schema("read_file", required=["path"], props={"path": {"type": "string"}})
        with (
            patch("kitsune_mcp.tools.onboarding.get_adapter", return_value=None),
            patch("kitsune_mcp.tools.onboarding.get_adapter_for_category", return_value=None),
        ):
            result, calls = await _auto([_srv("fs", tools=[tool])], task="do it", server_hint="fs")
        assert calls == []
        assert "path" in result


class TestAutoGuardAndFallback:
    async def test_guard_block_stops_the_call(self):
        result, calls = await _auto(
            [_srv("a")],
            guard="Blocked by guard",
            task="web search",
            arguments={"query": "x"},
            server_hint="a",
        )
        assert result == "Blocked by guard"
        assert calls == []

    async def test_fallback_stops_when_next_server_lacks_the_tool(self, monkeypatch):
        monkeypatch.delenv("B_TOKEN", raising=False)
        a = _srv("a", description="web search")
        b = _srv(
            "b",
            tools=[_schema("lookup", props={"query": {"type": "string"}})],
            description="web search",
        )
        result, calls = await _auto(
            [a, b],
            outcomes={"a": {**_ok("HTTP 401 Unauthorized"), "isError": True}},
            task="web search",
            arguments={"query": "x"},
        )
        assert [c[0] for c in calls] == ["a"]
        assert "auto() tried a/search" in result
        assert "different tool names" in result


@pytest.fixture(autouse=True)
def _no_env_writes(monkeypatch, tmp_path):
    """Never touch the real ~/.kitsune/.env."""
    import kitsune_mcp.credentials as creds

    monkeypatch.setattr(creds, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(creds, "_KITSUNE_HOME", tmp_path)
