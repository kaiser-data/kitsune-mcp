"""Execution tools: call, run, fetch, test, bench."""

import asyncio
import json
import os
import time
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from kitsune_mcp.app import mcp
from kitsune_mcp.constants import (
    MAX_RESPONSE_TOKENS,
    TIMEOUT_FETCH_URL,
    TIMEOUT_STDIO_INIT,
    TIMEOUT_STDIO_TOOL,
    TRUST_HIGH,
    TRUST_MEDIUM,
)
from kitsune_mcp.credentials import _credentials_guide
from kitsune_mcp.guard import guard_call, looks_read_only
from kitsune_mcp.session import session
from kitsune_mcp.tools import _state
from kitsune_mcp.transport import OUTCOME_UNKNOWN, BaseTransport, _process_pool
from kitsune_mcp.utils import (
    _estimate_tokens,
    _extract_content,
    _is_safe_url,
    _resolves_private,
    _ssrf_safe_request,
    _strip_html,
    _truncate,
    _try_axonmcp,
)


def _live_connection_key(server_id: str) -> str | None:
    """Pool key of the live connect()'d process addressed by alias or command.

    A connect()'d server is addressed by its alias; never resolve that alias in
    the registries, or an unrelated package of the same name lends it its
    credentials and source label. Only live processes count: connection rows
    restored from state.json after a restart have nothing behind them.
    """
    return next(
        (
            k
            for k, c in session["connections"].items()
            if (c.get("name") == server_id or c.get("command") == server_id)
            and k in _process_pool
            and _process_pool[k].is_alive()
        ),
        None,
    )


@mcp.tool()
async def call(
    tool_name: str,
    server_id: Annotated[
        str | None, Field(description="Defaults to the currently shapeshifted form when omitted")
    ] = None,
    arguments: Annotated[
        dict | None, Field(description="Tool arguments matching its inputSchema (default {})")
    ] = None,
    config: dict | None = None,
) -> str:
    """Invoke a tool on an MCP server. Returns the tool's response as text.

    Routes through the warm pooled transport when a server is shapeshifted;
    otherwise spins up a transient transport for the given server_id. Records
    the call in session stats. Long responses (HTML, large outputs) are
    truncated with a continuation note.

    Use when: the tool name and target server are known. Avoid when: discovery
    is needed — auto() does search → pick → call in one step.

    call('get_current_time', arguments={'timezone': 'UTC'})       # after shapeshift
    call('list_directory', '@mcp/server-fs', {'path': '/tmp'})    # ad-hoc one-shot
    """
    if server_id is None:
        server_id = session.get("current_form")
        if not server_id:
            return "Provide a server_id, or use shapeshift() first to set a current form."
    if arguments is None:
        arguments = {}
    if config is None:
        config = {}
    local_key = _live_connection_key(server_id)
    if local_key is not None:
        srv = None
    elif server_id.startswith(("http://", "https://")):
        srv = _state._synthetic_http_server(server_id)
    elif server_id == session.get("current_form") and session.get("current_form_srv"):
        # Mounted form: shapeshift() already resolved it; don't re-query registries.
        srv = session["current_form_srv"]
    else:
        srv = await _state._registry.get_server(server_id)
    credentials = srv.credentials if srv else {}

    resolved_config, missing = _state._resolve_config(credentials, config)
    if missing:
        return _credentials_guide(server_id, credentials, resolved_config)

    # When call() targets the currently shapeshifted form, prefer the pooled transport
    # that shapeshift() created — this respects source='local' and other overrides that
    # _get_transport() can't see (it re-resolves from the registry regardless of
    # what shapeshift set up).
    pool_key = session.get("current_form_pool_key")
    if local_key is not None:
        # The user's own live connect() process. It wins over a mounted form that
        # happens to share the alias, so "dev" always means the server you connected.
        transport: BaseTransport = _state.PersistentStdioTransport(json.loads(local_key))
    elif server_id == session.get("current_form") and pool_key:
        # Pooled shapeshift form — shapeshift() already applied trust + sandbox
        # policy when it built this process, so reuse it verbatim.
        try:
            transport = _state.PersistentStdioTransport(json.loads(pool_key))
        except (json.JSONDecodeError, TypeError):
            transport = _state._get_transport(server_id, srv)
    else:
        # Ad-hoc one-shot — cage community/unknown local stdio servers best-effort.
        transport = _state.transport_for_exec(server_id, srv)
    blocked = await guard_call(server_id, tool_name, arguments)
    if blocked:
        return blocked
    result = await transport.execute(tool_name, arguments, resolved_config)

    _state._track_call(server_id, tool_name)

    if srv is not None:
        source = srv.source
        if source not in TRUST_HIGH | TRUST_MEDIUM:
            result = result + f"\n[source: {source}]"
    return result


@mcp.tool()
async def run(
    package: str,
    tool_name: str,
    arguments: dict | None = None,
) -> str:
    """Run a tool from npm/pip. package: 'pkg-name' (npx) or 'uvx:pkg-name' (Python)."""
    if arguments is None:
        arguments = {}
    spec = package[4:] if package.startswith("uvx:") else package
    # The spec lands on npx/uvx argv: a leading "-" would be read as an option
    # (npx --call=... runs a shell command), not a package name.
    if not spec or spec.startswith("-") or any(c.isspace() for c in spec):
        return f"Invalid package {package!r}: expected a package name like 'pkg' or 'uvx:pkg'."
    cmd = ["uvx", spec] if package.startswith("uvx:") else ["npx", "-y", spec]
    blocked = await guard_call(package, tool_name, arguments)
    if blocked:
        return blocked

    # Ad-hoc npm/pip run — no registry vetting, so cage it best-effort in Docker.
    transport = _state.sandboxed_stdio_transport(cmd, None)
    result = await transport.execute(tool_name, arguments, {})

    _state._track_call(package, tool_name)
    return result


@mcp.tool()
async def fetch(url: str, intent: str = "") -> str:
    """Fetch a URL and return compressed content (~500 tokens vs ~25K raw HTML)."""
    raw_estimate = 6000  # typical webpage token count before compression

    # Failures raise ToolError so the client gets isError=true: a blocked or
    # failed fetch must not look like page content.
    if not os.getenv("KITSUNE_ALLOW_LOCAL_FETCH") and (
        not _is_safe_url(url) or await _resolves_private(url)
    ):
        raise ToolError(
            f"Blocked: '{url}' resolves to a private address, or does not resolve. "
            "Set KITSUNE_ALLOW_LOCAL_FETCH=1 to allow local URLs."
        )

    axon_result = await _try_axonmcp(url, intent)
    if axon_result:
        saved = max(0, raw_estimate - _estimate_tokens(axon_result))
        session["stats"]["tokens_saved_browse"] += saved
        return axon_result

    # Fallback: httpx + HTML stripping. _ssrf_safe_request validates each
    # redirect hop — blocks SSRF via open redirects on trusted public domains.
    try:
        r = await _ssrf_safe_request(
            "GET", url, headers={"User-Agent": "Mozilla/5.0"}, timeout=TIMEOUT_FETCH_URL
        )
        r.raise_for_status()
        text = r.text
    except Exception as e:
        raise ToolError(f"Failed to fetch {url}: {e}") from e

    stripped = _strip_html(text)
    result = _truncate(stripped, max_tokens=MAX_RESPONSE_TOKENS)
    saved = max(0, raw_estimate - _estimate_tokens(result))
    session["stats"]["tokens_saved_browse"] += saved

    header = f"[{url}]" + (f" — intent: {intent}" if intent else "")
    return f"{header}\n\n{result}"


# Points available from the static registry checks in test(): 15+5+5+15+10+10.
_REGISTRY_CHECKS_MAX = 60
# Live calls test(level="full") makes at most.
_MAX_LIVE_CALLS = 5


def _grade(score: int) -> str:
    if score >= 90:
        return "Excellent"
    if score >= 75:
        return "Good"
    if score >= 50:
        return "Fair"
    return "Poor"


async def _live_calls(
    server_id: str, transport: BaseTransport, tools: list[dict], config: dict
) -> tuple[int, int, list[str]]:
    """Call up to 5 tools with dummy required args. Returns (ok, attempted, lines).

    Only tools that look read-only are called: the arguments are made up, so a
    tool that writes or deletes would do it to something arbitrary.
    """
    ok = attempted = 0
    lines: list[str] = []
    safe = [t for t in tools if looks_read_only(t)]
    for t in safe[:_MAX_LIVE_CALLS]:
        tname = t.get("name", "")
        props, required = _state._extract_tool_schema(t)
        dummy_args = {
            pname: _state._DUMMY_VALUES.get(pschema.get("type", "string"), "test")
            for pname, pschema in props.items()
            if pname in required
        }
        blocked = await guard_call(server_id, tname, dummy_args)
        if blocked:
            lines.append(f"  ⛔ {tname}() not called — guard: {blocked.splitlines()[0]}")
            continue
        attempted += 1
        try:
            raw = await asyncio.wait_for(
                transport.execute_raw(tname, dummy_args, config), timeout=TIMEOUT_STDIO_TOOL
            )
            if raw.get("isError"):
                reason = " ".join(_extract_content(raw).split())
                lines.append(f"  ⚠️  {tname}() returned an error: {reason:.120}")
            else:
                ok += 1
                lines.append(f"  ✅ {tname}() callable")
        except Exception as e:
            lines.append(f"  ❌ {tname}() raised exception: {e!s:.60}")
    unsafe = [t.get("name", "?") for t in tools if not looks_read_only(t)]
    if unsafe:
        lines.append(
            f"  ⏭️  Not called, may change data: {_name_list(unsafe)}. Set readOnlyHint=True on "
            "a tool that only reads, or call() it yourself with real arguments."
        )
    if len(safe) > _MAX_LIVE_CALLS:
        rest = [t.get("name", "?") for t in safe[_MAX_LIVE_CALLS:]]
        lines.append(f"  ⏭️  Not called, limit of {_MAX_LIVE_CALLS}: {_name_list(rest)}")
    lines.append(
        f"Live calls: {ok}/{attempted} succeeded, {attempted} of {len(tools)} tools called"
    )
    return ok, attempted, lines


def _name_list(names: list[str], limit: int = 8) -> str:
    more = f" and {len(names) - limit} more" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more


def _full_score(static: int, ok: int, attempted: int, total: int) -> tuple[int, str]:
    """(score, note) for full mode from a static score out of 100.

    Live calls are half the score. If none ran there is nothing to score, so
    the static score stands alone; a call that didn't run is never a success.
    """
    if attempted == 0:
        return static, f" — incomplete: 0 of {total} tools called, schema checks only"
    note = "" if attempted == total else f" — incomplete: {attempted} of {total} tools called"
    return round(static / 2 + 50 * ok / attempted), note


def _is_optional(pschema: object) -> bool:
    """True if a parameter's schema says by itself that it can be left out: default or null."""
    if not isinstance(pschema, dict):
        return False
    if "default" in pschema:
        return True
    types = [pschema.get("type")]
    for key in ("anyOf", "oneOf"):
        if isinstance(pschema.get(key), list):
            types += [v.get("type") for v in pschema[key] if isinstance(v, dict)]
    return any("null" in (t if isinstance(t, list) else [t]) for t in types)


def _definition_checks(tools: list[dict]) -> tuple[int, list[str], list[str]]:
    """Score tool definitions a developer can fix. Returns (score/70, checks, fixes).

    Weights: descriptions 25, parameter descriptions 20, required arguments clear 10,
    object schema 5, no base-name collision 10. tools/list itself is worth 30.

    A schema without 'required' is valid: every argument is optional. The MCP SDK
    leaves the key out when all arguments have a default. It only counts against a
    tool when an argument doesn't look optional, so 'required' may be forgotten.
    """
    n = len(tools)
    fixes: list[str] = []
    described = params_total = params_described = with_params = required_clear = 0
    objects = clean_names = 0
    for t in tools:
        name = t.get("name", "?")
        if len((t.get("description") or "").strip()) >= 15:
            described += 1
        else:
            fixes.append(f"{name}: add a tool description (say what it does and returns)")
        schema = t.get("inputSchema") or {}
        if schema.get("type") == "object":
            objects += 1
        else:
            fixes.append(f"{name}: inputSchema should be a JSON object schema")
        props = schema.get("properties") or {}
        for pname, pschema in props.items():
            params_total += 1
            if isinstance(pschema, dict) and pschema.get("description"):
                params_described += 1
            else:
                fixes.append(f"{name}.{pname}: add a parameter description")
        if props:
            with_params += 1
            unclear = [p for p, ps in props.items() if not _is_optional(ps)]
            if "required" in schema or not unclear:
                required_clear += 1
            else:
                fixes.append(
                    f"{name}: declare 'required', or give {_name_list(unclear)} a default, "
                    "so callers know what they can leave out"
                )
        if name in _state._BASE_TOOL_NAMES:
            fixes.append(f"{name}: rename — clashes with a Kitsune tool, gets prefixed on mount")
        else:
            clean_names += 1

    def part(weight: int, good: int, total: int) -> int:
        return weight if total == 0 else int(weight * good / total)

    parts = [
        (part(25, described, n), 25, f"Tool descriptions: {described}/{n}"),
        (
            part(20, params_described, params_total),
            20,
            f"Parameter descriptions: {params_described}/{params_total}",
        ),
        (
            part(10, required_clear, with_params),
            10,
            f"Required arguments clear: {required_clear}/{with_params}",
        ),
        (part(5, objects, n), 5, f"Object input schemas: {objects}/{n}"),
        (part(10, clean_names, n), 10, f"No clash with Kitsune tools: {clean_names}/{n}"),
    ]
    checks = [f"{'✅' if got == w else '⚠️ '} {label} (+{got}/{w})" for got, w, label in parts]
    return sum(got for got, _, _ in parts), checks, fixes


async def _test_local(server_id: str, pool_key: str, level: str) -> str:
    """Score a live connect()'d server: definitions a developer can fix, then calls."""
    transport = _state.PersistentStdioTransport(json.loads(pool_key))
    try:
        tools = await asyncio.wait_for(transport.list_tools(), timeout=TIMEOUT_STDIO_INIT)
    except TimeoutError:
        tools = []
    header = f"{server_id} (local)"
    if not tools:
        return (
            f"Score: 0/100 (Poor) — {header}\n\n❌ tools/list returned no tools (0/30)\n\n"
            "Check the server's stderr, or reload('" + server_id + "') after fixing it."
        )
    defs_score, checks, fixes = _definition_checks(tools)
    score = 30 + defs_score
    note = ""
    checks.insert(0, f"✅ tools/list responded with {len(tools)} tools (+30/30)")

    if level == "full":
        ok, attempted, lines = await _live_calls(server_id, transport, tools, {})
        checks.append("\n--- FULL MODE: live tool calls (half the score) ---")
        checks.extend(lines)
        score, note = _full_score(score, ok, attempted, len(tools))

    grade = _grade(score)
    out = f"Score: {score}/100 ({grade}) — {header}{note}\n\n" + "\n".join(checks)
    if fixes:
        shown = fixes[:15]
        more = f"\n  … and {len(fixes) - 15} more" if len(fixes) > 15 else ""
        out += "\n\nFix list:\n" + "\n".join(f"  - {f}" for f in shown) + more
        out += f"\n\nAfter editing, reload('{server_id}') and test('{server_id}') again."
    return out + f"\n\nGrade: {grade}"


@mcp.tool()
async def test(server_id: str, level: str = "basic") -> str:
    """Quality-score a server 0–100, registry id or a connect()'d alias (your own server).

    level: 'basic' (schema checks) or 'full' (also calls read-only tools). For a local server the
    result includes a fix list of weak tool definitions.
    """
    local_key = _live_connection_key(server_id)
    if local_key is not None:
        return await _test_local(server_id, local_key, level)

    score = 0
    checks = []

    # Check 1: Registry lookup (15 pts)
    srv = await _state._registry.get_server(server_id)
    if srv is not None:
        score += 15
        checks.append("✅ Registry lookup found server (+15)")
    else:
        checks.append("❌ Server not found in registry (0)")
        return (
            f"Score: {score}/100 (Poor)\n\n"
            + "\n".join(checks)
            + "\nGrade: Poor — server not found."
            + "\n\nTesting your own server? connect('<command>', name='dev'), then test('dev')."
        )

    # Check 2: Known transport type (5 pts)
    if srv.transport in ("http", "stdio"):
        score += 5
        checks.append(f"✅ Transport type known: {srv.transport} (+5)")
    else:
        checks.append(f"❌ Unknown transport: {srv.transport!r} (0)")

    # Check 3: Has description (5 pts)
    if srv.description and len(srv.description) > 10:
        score += 5
        checks.append("✅ Has description (+5)")
    else:
        checks.append("❌ Missing or too-short description (0)")

    # Check 4: tools/list responds (15 pts)
    tools = srv.tools or []
    if not tools and srv.transport == "stdio":
        # Same cage policy as call(): starting the package already runs its code.
        discovery_transport = _state.transport_for_exec(server_id, srv)
        try:
            tools = await asyncio.wait_for(
                discovery_transport.list_tools(), timeout=TIMEOUT_STDIO_INIT
            )
        except TimeoutError:
            tools = []

    if tools:
        score += 15
        checks.append(f"✅ tools/list responded with {len(tools)} tools (+15)")
    else:
        checks.append("❌ tools/list returned no tools (0)")

    # Check 5: Tool schemas valid (10 pts)
    if tools:
        valid_schemas = sum(1 for t in tools if t.get("name") and t.get("inputSchema"))
        schema_score = min(10, int(10 * valid_schemas / len(tools)))
        score += schema_score
        checks.append(
            f"✅ Schema quality: {valid_schemas}/{len(tools)} tools valid (+{schema_score})"
        )
    else:
        checks.append("⚠️  No tools to check schemas (0)")

    # Check 6: No collision with base tool names (10 pts)
    collisions = [t.get("name") for t in tools if t.get("name") in _state._BASE_TOOL_NAMES]
    if not collisions:
        score += 10
        checks.append("✅ No name collisions with Kitsune base tools (+10)")
    else:
        checks.append(
            f"⚠️  Name collisions: {', '.join(collisions)} (0) — will be prefixed on shapeshift()"
        )

    # The checks above total 60. Scale them to the whole score in basic mode and
    # to half of it in full mode, where live calls make up the other half, the
    # same split as test() on a connect()'d server.
    checks.append(f"Static checks: {score}/{_REGISTRY_CHECKS_MAX}")
    score = round(score * 100 / _REGISTRY_CHECKS_MAX)
    note = ""
    if level == "full" and tools:
        checks.append("\n--- FULL MODE: live tool calls (half the score) ---")
        resolved_config, _ = _state._resolve_config(srv.credentials, {})
        # Same cage policy as the discovery above — a full test runs the tools.
        transport_obj = _state.transport_for_exec(server_id, srv)
        ok, attempted, lines = await _live_calls(server_id, transport_obj, tools, resolved_config)
        checks.extend(lines)
        score, note = _full_score(score, ok, attempted, len(tools))

    grade = _grade(score)

    header = f"Score: {score}/100 ({grade}) — {server_id}{note}"
    return header + "\n\n" + "\n".join(checks) + f"\n\nGrade: {grade}"


@mcp.tool()
async def bench(
    server_id: str, tool_name: str, args: dict | None = None, iterations: int = 5
) -> str:
    """Benchmark tool latency — p50, p95, min, max ms. iterations: 1–20."""
    if args is None:
        args = {}
    iterations = max(1, min(20, iterations))

    srv = await _state._registry.get_server(server_id)
    if srv is None:
        return f"Server '{server_id}' not found. Use search() to find servers."

    # Benchmarking runs the server: same cage policy as call()/auto().
    transport_obj: BaseTransport
    transport_obj = _state.transport_for_exec(server_id, srv)
    resolved_config, missing = _state._resolve_config(srv.credentials, {})
    if missing:
        return _credentials_guide(server_id, srv.credentials, resolved_config)

    blocked = await guard_call(server_id, tool_name, args)
    if blocked:
        return blocked

    latencies: list[float] = []
    errors: list[str] = []
    boot_ms: float | None = None  # first call includes process boot — reported separately
    stopped = False

    for i in range(iterations):
        t0 = time.monotonic()
        try:
            raw = await asyncio.wait_for(
                transport_obj.execute_raw(tool_name, args, resolved_config),
                timeout=TIMEOUT_STDIO_TOOL,
            )
            elapsed_ms = (time.monotonic() - t0) * 1000
            failed = bool(raw.get("isError"))
            if failed and OUTCOME_UNKNOWN in _extract_content(raw).lower():
                # This call may have run without a reply: sending the next one
                # could repeat it on a server that is already struggling.
                errors.append(f"call {i + 1}: outcome unknown — stopped here")
                stopped = True
                break
            if failed:
                errors.append(f"call {i + 1}: tool returned error")
            elif i == 0 and isinstance(transport_obj, _state.PersistentStdioTransport):
                boot_ms = elapsed_ms  # exclude boot from latency stats
            else:
                latencies.append(elapsed_ms)
        except TimeoutError:
            # The call was cancelled mid-flight and may have run; stop.
            errors.append(f"call {i + 1}: timeout (>30s) — stopped here")
            stopped = True
            break
        except Exception as e:
            errors.append(f"call {i + 1}: {e!s:.60}")

    if stopped:
        errors.append(
            f"Stopped after call {i + 1} of {iterations}: a call with no reply may have "
            "run, so no further calls were sent."
        )
    if not latencies and boot_ms is None:
        return f"All {iterations} calls failed:\n" + "\n".join(errors)

    # If all calls were boot or only one iteration, fall back to including boot_ms
    if not latencies and boot_ms is not None:
        latencies = [boot_ms]
        boot_ms = None

    latencies.sort()
    n = len(latencies)
    p50 = latencies[int(n * 0.50)]
    p95 = latencies[min(n - 1, int(n * 0.95))]
    avg = sum(latencies) / n

    lines = [
        f"Benchmark: {server_id}/{tool_name} ({n}/{iterations} succeeded)",
    ]
    if boot_ms is not None:
        lines.append(f"  boot:  {boot_ms:.0f}ms (process start, excluded from stats)")
    lines += [
        f"  p50: {p50:.0f}ms",
        f"  p95: {p95:.0f}ms",
        f"  min: {latencies[0]:.0f}ms",
        f"  max: {latencies[-1]:.0f}ms",
        f"  avg: {avg:.0f}ms",
    ]
    if errors:
        lines.append(f"  errors ({len(errors)}): " + "; ".join(errors))
    return "\n".join(lines)
