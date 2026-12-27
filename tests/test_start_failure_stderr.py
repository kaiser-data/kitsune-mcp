"""A server that fails to start says why: connect()/reload() show the end of its stderr.

Before: "No initialize response from python", while the traceback went to the client's
log, where the agent that has to fix the server can't see it. These tests start real
processes, because the point is the pipe: it must never block a chatty server.
"""

import importlib
import shlex
import sys
import textwrap

import pytest

# Answers just enough MCP for connect() and call(), without importing the SDK.
_SERVER = textwrap.dedent(
    """
    import json, sys

    def noise(n):
        for i in range(n):
            print(f"log line {{i}} " + "x" * 80, file=sys.stderr)

    noise({noise})
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        if msg["method"] == "tools/call":
            noise({noise})
        tool = {{"name": "ping", "description": "Say pong.", "inputSchema": {{"type": "object"}}}}
        result = {{
            "initialize": {{
                "protocolVersion": "2025-06-18",
                "capabilities": {{}},
                "serverInfo": {{"name": "t", "version": "1"}},
            }},
            "tools/list": {{"tools": [tool]}},
            "tools/call": {{"content": [{{"type": "text", "text": "pong"}}]}},
        }}.get(msg["method"], {{}})
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": result}}), flush=True)
    """
)
_MORE_THAN_A_PIPE_HOLDS = 5000  # lines, about 500 KB; a pipe holds 64 KB


@pytest.fixture
async def dev(tmp_path):
    """(shapeshift module, server file, launch command); cleans up the 'dev' process."""
    from kitsune_mcp.session import session

    ss = importlib.import_module("kitsune_mcp.tools.shapeshift")
    path = tmp_path / "server.py"
    path.write_text(_SERVER.format(noise=0))
    yield ss, path, shlex.join([sys.executable, str(path)])
    await ss.release("dev")
    session["connections"].clear()


async def test_reload_shows_the_traceback_of_a_crashed_server(dev):
    ss, path, command = dev
    assert (await ss.connect(command, name="dev")).startswith("Connected:")
    path.write_text("import module_that_is_missing\n")

    out = await ss.reload("dev")

    assert "could not restart" in out
    assert "ModuleNotFoundError: No module named 'module_that_is_missing'" in out
    assert out.endswith("Fix the error, then reload('dev') again.")


async def test_connect_shows_it_too_and_keeps_the_output_short(dev):
    ss, path, command = dev
    path.write_text(
        "import sys\n"
        f"for i in range({_MORE_THAN_A_PIPE_HOLDS}): print(f'line {{i}}', 'y' * 500, file=sys.stderr)\n"
        "sys.exit('config.toml is missing')\n"
    )
    out = await ss.connect(command, name="dev")
    assert out.startswith("No initialize response")
    assert "config.toml is missing" in out
    assert f"line {_MORE_THAN_A_PIPE_HOLDS - 1} " in out
    assert len(out) < 5000


async def test_timeout_shows_what_the_server_was_waiting_for(dev):
    ss, path, command = dev
    path.write_text(
        "import sys, time\nprint('waiting for db:5432', file=sys.stderr, flush=True)\ntime.sleep(60)\n"
    )
    out = await ss.connect(command, name="dev", timeout=3)
    assert out.startswith("Timeout starting")
    assert "waiting for db:5432" in out


async def test_chatty_server_never_blocks_on_its_stderr(dev):
    ss, path, command = dev
    exec_mod = importlib.import_module("kitsune_mcp.tools.exec")
    path.write_text(_SERVER.format(noise=_MORE_THAN_A_PIPE_HOLDS))
    assert (await ss.connect(command, name="dev", timeout=20)).startswith("Connected:")
    assert "pong" in await exec_mod.call("ping", server_id="dev", arguments={})


async def test_server_output_still_reaches_kitsunes_own_stderr(dev, capfd):
    ss, path, command = dev
    path.write_text("raise SystemExit('still in the client log')\n")
    await ss.connect(command, name="dev")
    assert "still in the client log" in capfd.readouterr().err


async def test_inherit_stderr_false_shows_nothing(dev, capfd):
    ss, path, command = dev
    path.write_text("raise SystemExit('keep this private')\n")
    out = await ss.connect(command, name="dev", inherit_stderr=False)
    assert out.startswith("No initialize response")
    assert "keep this private" not in out + capfd.readouterr().err


async def test_secrets_from_the_environment_are_not_shown(dev, monkeypatch):
    ss, path, command = dev
    monkeypatch.setenv("WEATHER_API_KEY", "abc123-very-private")
    path.write_text(
        "import os\nraise SystemExit('401 for key ' + os.environ['WEATHER_API_KEY'] + ', giving up')\n"
    )
    out = await ss.connect(command, name="dev")
    assert "abc123-very-private" not in out
    assert "401 for key [redacted WEATHER_API_KEY], giving up" in out


@pytest.mark.parametrize(
    "line, shown",
    [
        ("db: postgres://admin:hunter2@db/x", "db: postgres://[redacted]@db/x"),
        ("sent Authorization: Bearer abc.def-123", "sent Authorization: Bearer [redacted]"),
        ("bad key sk-proj-abcdefghij0123456789", "bad key [redacted]"),
        ("token ghp_abcdefghijklmnopqrstuvwxyz0123456789", "token [redacted]"),
        ("\x1b[31mError:\x1b[0m port in use\x07", "Error: port in use"),
        # What a developer needs to see stays readable.
        ("KeyError: 'WEATHER_API_KEY'", "KeyError: 'WEATHER_API_KEY'"),
        ('    token = os.environ["API_TOKEN"]', '    token = os.environ["API_TOKEN"]'),
        ("see https://example.com/a@b", "see https://example.com/a@b"),
    ],
)
def test_excerpt_hides_credentials_and_keeps_the_error(line, shown):
    from kitsune_mcp.stderr_tail import excerpt

    assert excerpt(line) == shown


def test_excerpt_leaves_paths_and_short_values_alone(monkeypatch):
    from kitsune_mcp.stderr_tail import excerpt

    monkeypatch.setenv("PWD", "/home/me/project")
    monkeypatch.setenv("SORT_KEY", "name")
    assert excerpt('File "/home/me/project/s.py": name') == 'File "/home/me/project/s.py": name'
