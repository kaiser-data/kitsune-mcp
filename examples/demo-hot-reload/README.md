# Demo: your agent debugs its own MCP tool

A 30-second recording for the top of the main README. One prompt from you;
Claude calls the tool, sees a wrong answer, fixes the code, runs `reload("dev")`,
and calls it again. Nobody restarts anything.

`weather_server.py` has one planted bug: it returns Fahrenheit labelled as
Celsius, so Berlin comes back at **59°C**. Fixed, it says **15°C**.

## Before you record

1. Kitsune is in your Claude Code config:
   `claude mcp add -s user kitsune -- uvx kitsune-mcp`
2. Reset the bug (needed before every take):
   `git checkout -- examples/demo-hot-reload/weather_server.py`
3. Warm the uv cache so the first connect isn't slow on camera:
   `uv run examples/demo-hot-reload/weather_server.py < /dev/null`
4. Start Claude Code from the repo root in a clean session (`claude`), with a
   large font, a dark theme, and nothing else on screen.

## Shot list

| # | On screen | Time |
|---|---|---|
| 1 | Editor: `weather_server.py`, the `_to_celsius` line visible | 3 s |
| 2 | You type the prompt below | 4 s |
| 3 | Claude: `connect` → `shapeshift("dev")` → `call` → **`Berlin: 59°C`** | 6 s |
| 4 | Claude: "59°C is not plausible for Berlin, the value looks like Fahrenheit", edits `_to_celsius` | 6 s |
| 5 | Claude: `reload("dev")` → `call` → **`Berlin: 15°C`** | 6 s |
| 6 | End card: *Your agent just debugged its own tool. No restart.* + install line | 4 s |

The prompt, in one go:

```text
Use kitsune: connect("uv run examples/demo-hot-reload/weather_server.py", name="dev"), then call
get_weather for Berlin before reading any code. If it looks wrong, fix the code, reload("dev")
and check again. Answer in one short line.
```

Keep the scrollback on screen at step 5, so the viewer sees it is the same session.

## Recording

```bash
asciinema rec demo.cast          # record the Claude Code session
agg --speed 1.5 demo.cast demo.gif   # trim idle time, aim for < 5 MB
```

Or use a screen recording and export MP4; GitHub plays an MP4 dragged into
the README editor. Cut the model's thinking pauses and the cold start; keep
the two tool results (59°C and 15°C) on screen for at least a second each.

## If a take goes wrong

- **Claude fixes the number by hand instead of the code:** say "fix it in the server code".
- **`Already connected: dev`:** a previous take is still running; `release("dev")` first.
- **Berlin already shows 15°C:** you forgot step 2 of the setup.

## Re-recording with vhs

`demo.tape` is the script behind `docs/demo-hot-reload.gif`. It expects a copy of
`weather_server.py` in `~/my-weather-mcp/` (outside any repo, so no CLAUDE.md
leaks in) and `~/.kitsune-demo-mcp.json` with
`{"mcpServers": {"kitsune": {"command": "uvx", "args": ["kitsune-mcp@0.22.3"]}}}`.
For the recording, strip the module docstring and the `# BUG` comment from the
copy (keep the `# /// script` block), so Claude has to find the bug by calling
the tool. Trust the folder once by hand, then run `vhs demo.tape` and convert:

```bash
ffmpeg -i demo.mp4 -vf "fps=10,scale=1000:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle" -loop 0 docs/demo-hot-reload.gif
```

## Second demo: a new tool appears

`new-tool.tape` is the script behind `docs/demo-new-tool.gif`. A bug fix can
also be shown with a plain JSON-RPC script. A new tool showing up in the
client's own tool list cannot. This demo starts from the **fixed** server: put
a copy of `weather_server.py` with the conversion fixed and no docstring in
`~/my-weather-mcp/`, with the same `~/.kitsune-demo-mcp.json` as above
(pin it to `kitsune-mcp@0.28.3` or later: older versions advertise
`listChanged: false`, and Claude Code never shows the new tool). Claude adds a `list_cities` tool,
runs `reload("dev")`, and calls `list_cities` as a native MCP tool, not
through `call()`. The tape accepts the folder-trust prompt by itself. It
starts Claude Code with `--permission-mode acceptEdits` (no auto-mode dialog)
and `--disallowedTools Bash`: `~/CLAUDE.md` still loads for a folder under your
home, and any instruction there to run a command stops the take on a
permission prompt.

Claude Code folds both MCP calls into "Called kitsune"; the model's last line
names the native call.

```bash
vhs new-tool.tape
ffmpeg -i new-tool.mp4 -vf "fps=10,scale=1000:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle" -loop 0 ../../docs/demo-new-tool.gif
```

Reset between takes by deleting the tool from the copy (or recopying the file).
