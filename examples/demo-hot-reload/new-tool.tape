Output new-tool.mp4

Set Shell "zsh"
Set FontSize 24
Set Width 1200
Set Height 760
Set Padding 24
Set Theme "Catppuccin Mocha"
Set TypingSpeed 25ms
Set WindowBar Colorful

Hide
Type "cd ~/my-weather-mcp && unset CLAUDECODE CLAUDE_PID CLAUDE_EFFORT ${(k)parameters[(I)CLAUDE_CODE_*]} && clear"
Enter
Type `claude() { command claude --strict-mcp-config --mcp-config ~/.kitsune-demo-mcp.json --setting-sources project --permission-mode acceptEdits --allowedTools mcp__kitsune Read Edit --disallowedTools Bash "$@"; } && clear`
Enter
Sleep 500ms
Type "claude"
Enter
# Accept the folder-trust prompt if it shows; on an empty input box Enter does nothing.
Sleep 8s
Enter
Wait+Screen@60s /Try "/
Sleep 1s
Show

Type `Use kitsune: connect("uv run weather_server.py", name="dev") and shapeshift("dev"). Then add a list_cities tool to the server, reload("dev") and call list_cities as a native tool, not through call(). Answer in one short line.`
Sleep 800ms
Enter

Wait+Screen@480s /Berlin, Tokyo, New York, Sydney/
Sleep 8s

Hide
Ctrl+C
Ctrl+C
Sleep 1s
