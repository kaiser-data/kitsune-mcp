# Kitsune MCP — Real-Time Demo Script

Three acts, each showing something native Tool Search **cannot** do, because each
needs code executed at runtime, not just tool schemas deferred:

1. [**Developing an MCP server live**](#act-1) — edit → reload → test, no restart
2. [**Executing a long-tail server**](#act-2) — community package / hosted HTTP, nothing pre-installed
3. [**The guardrails holding**](#act-3) — running unknown code, with honest limits

Every block is a real tool call. Outputs are representative — abbreviated for the
screen, and the exact trust/error strings match Kitsune's real messages. Times
are for a screen recording; trim to taste.

> **Setup for the whole demo.** Every call below except Guard 3 runs on the **default install** —
> the dev loop trio (`connect`, `release`, `reload`) now ships in the lean profile,
> so no `KITSUNE_TOOLS=all` is needed. One config entry:
>
> ```json
> { "mcpServers": { "kitsune": { "command": "kitsune-mcp" } } }
> ```

---

## Act 1

### Real-time MCP development — the dev loop (≈ 45 s)

**The pain we're killing:** every edit to a work-in-progress MCP server normally
needs a client restart to take effect. Restart → lose session → re-establish
context → test one line → repeat.

**[SCREEN — split: editor left, agent session right]**

You're building `my-mcp-server`. It has a `summarize` tool that's returning junk.

```python
# Start the work-in-progress server as a pooled process, then mount its tools
connect("uv run my-mcp-server", name="dev")
shapeshift("dev")
```
```
Connected: dev (PID 40213)
Tools (3): search, fetch, summarize
⚠️  Source: pool connection (local — verify command before use)
```

```python
call("summarize", arguments={"url": "https://example.com"})
```
```
"Example Domain Example Domain Example Domain …"   ← bug: it's repeating
```

**[CUT to editor]** — fix the bug in `summarize()`, save.

**[BACK to session]** — one call reloads the edit. `reload()` kills the stale
process, starts fresh code, and remounts live — so the client sees the new
schemas without a restart, and there's no "connect handed back the old process"
trap:

```python
reload("dev")
```
```
Reloaded: dev (was PID 40213 — killed, restarted, remounted)

Connected: dev (PID 40271)          ← new PID = new code
Tools (3): search, fetch, summarize

Remounted:
Registered 3 tools: search, fetch, summarize
```

**CAPTION:** *One call: release → connect → remount. Never the stale-process trap.*

```python
call("summarize", arguments={"url": "https://example.com"})
```
```
"This domain is for use in illustrative examples in documents."   ← fixed
```

**TITLE CARD:** *Edit → reload → test. Same session. Zero restarts.*
*That's the dev loop.*

---

## Act 2

### Executing a long-tail server — community package & hosted HTTP (≈ 40 s)

**The pain we're killing:** you need a capability that lives in one of thousands of
servers you were never going to add to your config. Native deferral can't help —
the server isn't configured. Kitsune discovers and runs it on demand.

**[SCREEN — agent session]**

```python
# Search a specific registry
search("calculator", registry="pypi")
```
```
SERVERS — 'calculator' (3 found)

mcp-server-calculator | mcp-server-calculator — A Model Context Protocol server for calculating | pypi/stdio | ⚠️  community — may need creds | ready: high
calculator-mcp | calculator-mcp — MCP server that gives you calculator tools | pypi/stdio | ⚠️  community — may need creds | ready: high
mcp-calculator | mcp-calculator — Add your description here | pypi/stdio | ⚠️  community — may need creds | ready: high
```

Community source, so Kitsune asks for one explicit confirm before it executes
anything (see [Act 3](#act-3) for why). The package then starts in a hardened
Docker cage without access to your files, so Docker has to be running:

```python
shapeshift("mcp-server-calculator", confirm=True)
call("calculate", arguments={"expression": "sqrt(144) + 2^10"})
shapeshift()  # done — process released, tools dropped
```

**[CUT]** — now a **hosted** server at its own URL (HTTP, no local install):

```python
shapeshift("https://mcp.exa.ai/mcp")
call("web_search_exa", arguments={"query": "MCP registry growth 2026"})
shapeshift()
```

**CAPTION:** *A caged PyPI server and a remote hosted server — same three calls.
Neither was in your config. Neither needed a restart.*

**TITLE CARD:** *Thousands of servers. Summoned, used, released.*

---

## Act 3

### The guardrails holding — running unknown code, with limits (≈ 40 s)

**The point:** "run anything on demand" raises the obvious question — what stops a
malicious server? This act shows the guardrails refusing the unsafe path, and is
honest about where they stop: they reduce risk, they are not a full sandbox.

**[SCREEN — agent session]**

**Guard 1 — trust gate.** A package found directly on npm, PyPI or GitHub won't
run on a bare mount:

```python
shapeshift("mcp-server-calculator")
```
```
⚠️  'mcp-server-calculator' is from pypi (community — not verified by the official MCP registry).
Credentials: ⚠️  community — may need creds
To proceed: shapeshift('mcp-server-calculator', confirm=True)
  ↳ runs caged in Docker by default (no host filesystem) when Docker is available.
To run uncaged instead: shapeshift('mcp-server-calculator', confirm=True, sandbox=False)
To always trust community: the user sets KITSUNE_TRUST=community in ~/.kitsune/.env
```

The model can set `confirm=True` itself, so real approval belongs in your
client's tool-approval prompt. The official servers Kitsune curates and packages
from MCP Registry entries skip this gate, unless they install from GitHub.

**CAPTION:** *Community packages don't start without `confirm=True`.*

**Guard 2 — no shell.** Kitsune splits a command into arguments and starts the
program directly. A `;`, `|` or `$()` in an argument is plain text, not a second
command. A program name that contains one is refused:

```python
connect("uvx;echo some-server", name="odd")
```
```
Shell metacharacter in command: 'uvx;echo'
```
**CAPTION:** *No shell, so nothing to inject into. What the program itself does
is up to the program: `connect()` is for your own code.*

**Guard 3 — SSRF blocked.** Kitsune's own `fetch()` and the tools you `craft()`
(both need `KITSUNE_TOOLS=all`) can't reach your internal network. Requests are
HTTPS-only, and any host that resolves to a private, loopback, or otherwise
non-public address is refused — including on redirect hops, which are each
re-validated:

```python
fetch("https://10.0.0.5/admin")
```
```
Blocked: 'https://10.0.0.5/admin' resolves to a private address, or does not resolve.
Set KITSUNE_ALLOW_LOCAL_FETCH=1 to allow local URLs.
```

This covers Kitsune's requests, not those of a mounted server.

**CAPTION:** *No cloud-metadata theft, no localhost pivots — even via redirect.*

**Guard 4 — the Docker cage.** Not every server runs in it:

```
• npm, PyPI, GitHub    → Docker cage by default; refused if Docker is missing
                         (also everything Glama lists that runs locally)
                         docker run --rm -i --memory 512m --pids-limit 512
                         --cap-drop ALL --security-opt no-new-privileges
                         --read-only --tmpfs /tmp:…   (no host files; network stays on)
• curated official,    → runs with YOUR permissions — files, network, env
  MCP Registry package   (sandbox=True or KITSUNE_SANDBOX=all cages these too)
• hosted https:// URL  → nothing starts on your machine
• your own connect()   → a command you type runs with YOUR permissions, never caged
• versions             → npm/pypi pinned at resolution (npx pkg@1.2.3 / uvx pkg==1.2.3)
• pool                 → max 10 processes, idle ones evicted after 1h
• credentials          → ~/.kitsune/.env at mode 0600, warned-on before use
```

**TITLE CARD:** *Reach the whole ecosystem — with eyes open about the limits.*

> **For a demo, say the honest line:** community packages run in a cage, but the
> cage has network access, and servers outside it run with your permissions. Keep
> Docker installed, restrict credentials, and approve calls in your client. Don't
> run this unattended against production admin credentials.

---

## Closing (≈ 10 s)

```
pip install kitsune-mcp
```

**VOICEOVER:** *"Tool Search made your configured servers cheap. Kitsune makes
every server you *didn't* configure reachable — built live and run on demand,
with guardrails you understand. One config entry. No client restarts."*

---

*Commands reflect the real tool surface; see the
[tools reference](https://kaiser-data.github.io/kitsune-mcp/tools/).*
