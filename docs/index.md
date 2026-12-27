---
template: home.html
title: Hot reload for MCP servers
description: >-
  Edit an MCP tool, reload the server and call it again in the same Claude Code session. No client restart. Open source, installs with one command.
hide:
  - navigation
  - toc
---

## Hot reload for MCP servers

Your agent edits an MCP tool, but the client still runs the old code.
Kitsune makes the server restart a tool call, so the agent tests its own fix
and the client picks up the new schema.

<ol class="ks-loop" markdown>
<li markdown>**Call.** Berlin: 59°C. Wrong.</li>
<li markdown>**Fix.** The agent edits the code.</li>
<li markdown>**Reload.** `reload("dev")`</li>
<li markdown>**Call again.** Berlin: 15°C. Same session.</li>
</ol>

[Try it](hot-reload.md){ .md-button }

## What it does

<div class="ks-uses" markdown>

<div markdown>
### Hot reload your server

`connect`, edit, `reload`, call. The server restarts, the client doesn't.

[Tutorial](hot-reload.md)
</div>

<div markdown>
### Borrow any server

Community servers from 6 registries. Mount one tool, use it, drop it.

[Quickstart](quickstart.md)
</div>

<div markdown>
### Run community code safely

Packages found directly on npm, PyPI or GitHub run in a locked-down Docker container. Without Docker, Kitsune refuses to start them unless you opt out. Hot reload for your own server never needs Docker.

[Safety](safety.md)
</div>

</div>

## Skip it if…

- you only use 1–3 trusted servers. Configure them directly.
- you want to save tokens. Clients with tool deferral (e.g. Claude Code's Tool Search)
  already keep configured servers cheap; without deferral Kitsune itself costs ~1,900 per turn.
- you need sub-second first calls. A cold mount takes 1–15 s.

Runs in any MCP client. New tools appear natively in clients that refresh
their tool list (tested: Claude Code, Claude Desktop); elsewhere `call()`
reaches them. See [compatibility](compatibility.md).
