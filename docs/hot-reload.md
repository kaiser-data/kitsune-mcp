---
title: Hot reload an MCP server without restarting Claude Code
description: >-
  How to reload an MCP server after a code change without restarting Claude Code: connect, edit, reload, call again. Tutorial with a demo server.
---

# Hot reload an MCP server without restarting the client

Let your agent fix and re-test its own MCP tool, without restarting the
client. `reload()` restarts your server's process on the new code and
remounts its tools, so the client sees the new schema. In-memory state in
your server starts fresh on each reload.

![Claude Code connects the demo weather server through Kitsune, gets 59°C for Berlin, fixes the conversion, reloads and gets 15°C](https://raw.githubusercontent.com/kaiser-data/kitsune-mcp/main/docs/demo-hot-reload.gif)

## Setup

1. [Install Kitsune](installation.md).
2. Save [`weather_server.py`](https://github.com/kaiser-data/kitsune-mcp/blob/main/examples/demo-hot-reload/weather_server.py)
   in an empty folder. It has one bug: it reports Fahrenheit as Celsius.

## Run it

Open your client in that folder and send:

```text
Use kitsune: connect("uv run weather_server.py", name="dev"),
then call get_weather for Berlin. If it looks wrong, fix the code,
reload("dev") and check again.
```

The agent calls the tool (59°C), fixes the code, reloads, and calls again
(15°C).

## What happens

```python
connect("uv run weather_server.py", name="dev")  # start your server
shapeshift("dev")  # its tools appear in the client
call("get_weather", arguments={"city": "Berlin"})  # Berlin: 59°C

# the agent fixes _to_celsius()

reload("dev")  # restart on the new code
call("get_weather", arguments={"city": "Berlin"})  # Berlin: 15°C
release("dev")  # stop when done
```

## Beyond bug fixes

The Fahrenheit bug shows the loop. These three show what a JSON-RPC script
can't: what the client and the model actually see. Each one starts from the
fixed `weather_server.py`.

### Change the schema

```text
Add an optional `units` parameter to get_weather ("celsius" or "fahrenheit"),
reload("dev"), then get the temperature in Tokyo in Fahrenheit.
```

After `reload`, the client lists `get_weather` with the new parameter and the
model calls it natively: `Tokyo: 72°F`. Adding a whole new tool works the
same way, and it is easier to see on screen.

![Claude Code adds a list_cities tool to the demo server, calls reload("dev"), and calls list_cities as a native tool: Berlin, Tokyo, New York, Sydney](https://raw.githubusercontent.com/kaiser-data/kitsune-mcp/main/docs/demo-new-tool.gif)

Native refresh needs kitsune-mcp 0.28.3 or later; earlier versions told the
client its tool list never changes, so only `call()` reached new tools.

### Fix the error the agent sees

For a city it doesn't know, the demo returns a normal string, so the client
treats "No data for 'Paris'" as a success. Make it a real error:

```text
Make get_weather return an error for unknown cities, reload("dev"), call it
for Paris and check that the error message says what went wrong.
```

The obvious fix, `raise ValueError("No data for 'Paris' ...")`, reaches the
client as `Error executing tool get_weather` with the mcp 2.x SDK: the message
is lost. Raising `ToolError` from `mcp.server.mcpserver.exceptions` keeps it:
`Error executing tool get_weather: No data for 'Paris'. Known cities: …`.
A unit test of the function never sees the difference. The agent does.

### Tune tool descriptions

Give the server two tools whose descriptions overlap, for example
`get_weather` and `get_forecast`, and ask questions without naming a tool:

```text
Ask yourself five weather questions without naming a tool and note which tool
you pick. Then rewrite both descriptions so the choice is unambiguous,
reload("dev") and ask the same five again.
```

The model picks tools from the descriptions it receives, so this is the only
place the descriptions can be tested. Check several questions, not one: a
single right pick proves little.

### Run the schema checks

```text
Run test("dev") and work through the fix list. Reload and test again until
it is clean.
```

`test()` lists missing tool and parameter descriptions, arguments that are
neither in `required` nor visibly optional, and names that clash with
Kitsune's own tools. It checks schemas and whether
tools respond. It says nothing about whether a server is safe.

## Your own server

Swap the command. The loop stays the same.

```python
connect("uv run my-mcp-server", name="dev")  # Python package
connect("node build/index.js", name="dev")  # Node
```

Use `uv run`, not `uvx --from .`, for a Python package you're editing.
`uv run` installs the project in editable mode, so every `reload()` runs your
latest code. `uvx --from .` builds the project once and keeps serving that
cached build, so `reload()` would restart the old code; Kitsune warns when it
sees that command. If Kitsune runs from another directory, point uv at the
project: `uv run --directory /path/to/project my-mcp-server`.

## Troubleshooting

`Already connected: dev`
:   Use `reload("dev")`, or `release("dev")` first.

Tools don't appear in the client
:   Your client may ignore `tools/list_changed`. `call()` still works.
    [Check your client](compatibility.md).

Server crashes on start
:   `reload()` and `connect()` show the last lines of the server's stderr,
    usually the traceback. Fix it, then `reload("dev")`. The full output is in
    Kitsune's own stderr, which most clients write to a log file.

`reload()` still runs the old code
:   You probably launched with `uvx --from .`, which serves a cached build.
    `release("dev")`, then `connect("uv run my-mcp-server", name="dev")`.
