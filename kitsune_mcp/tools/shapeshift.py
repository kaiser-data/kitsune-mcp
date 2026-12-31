"""Shapeshift tools: shapeshift, shiftback, craft, connect, release."""

import asyncio
import contextlib
import dataclasses
import inspect as _inspect
import json
import os
import shlex
import shutil
import time

import httpx
from mcp.server.mcpserver import Context

from kitsune_mcp._fastmcp_compat import notify_lists_changed
from kitsune_mcp.app import _registry_lock, mcp
from kitsune_mcp.constants import (
    TIMEOUT_PROMPT_LIST,
    TIMEOUT_RESOURCE_LIST,
    TRUST_HIGH,
    TRUST_LOW,
    TRUST_MEDIUM,
)
from kitsune_mcp.credentials import _credentials_guide, _credentials_ready
from kitsune_mcp.guard import guard_call
from kitsune_mcp.probe import _format_setup_guide
from kitsune_mcp.session import _save_state, session
from kitsune_mcp.shapeshift import _json_type_to_py
from kitsune_mcp.tools import _state
from kitsune_mcp.transport import (
    BaseTransport,
    _drop_pool_entry,
    _kill_process_tree,
    _process_pool,
)
from kitsune_mcp.utils import _estimate_tokens, _is_safe_url, _ssrf_safe_request


def _schemas_missing_required(schemas: list) -> bool:
    """True if the registry listing looks thin: some tool declares `properties`
    but no tool declares a `required` array.

    Some registry listings return `inputSchema` with `type`/`properties`
    but omit `required` entirely. That leaves both the registered proxy schema
    and the call-example hint unable to tell which params are mandatory — so the
    hint shows `arguments={}` and the model under-fills required params. A live
    `list_tools()` recovers the full schema. The false-positive case (a server
    whose tools genuinely have zero required params) just triggers a harmless
    refetch that confirms the same thing.
    """
    has_props = False
    for ts in schemas:
        if not isinstance(ts, dict):
            continue
        isc = ts.get("inputSchema") or {}
        if isc.get("required"):
            return False
        if isc.get("properties"):
            has_props = True
    return has_props


def _nothing_registrable(
    server_id: str, tool_schemas: list, transport, config: dict, tools: list[str] | None
) -> str | None:
    """Failure message if no tool of the new server could be registered, else None.

    Checked before the current form is shed, so the failure leaves it mounted.
    """
    only = set(tools) if tools else None
    if _state._registrable_tools(
        server_id, tool_schemas, transport, config, _state._BASE_TOOL_NAMES, only
    ):
        return None
    hint = (
        f" None of tools={sorted(only)} exist there; "
        f"available: {', '.join(t.get('name', '?') for t in tool_schemas[:12])}."
        if only
        else ""
    )
    return (
        f"❌ shapeshift failed: no tools could be registered from '{server_id}'.{hint} "
        "Your current server is still mounted."
    )


async def _commit_shapeshift(
    server_id: str,
    transport: BaseTransport,
    tool_schemas: list,
    resolved_config: dict,
    tools: list[str] | None,
    ctx: Context | None,
    pool_key: str | None,
    trust_note: str,
    lean_eligible: bool = False,
    srv=None,
) -> str:
    """Register tools/resources/prompts, update session, notify client, return output string.

    Called by both the pool-connection path and the registry path of shapeshift() so
    neither path has to duplicate the ~70-line registration + output block.
    """
    only = set(tools) if tools else None
    registered, reg_failures = _state._register_proxy_tools(
        server_id, tool_schemas, transport, resolved_config, _state._BASE_TOOL_NAMES, only
    )
    if not registered:
        return f"❌ shapeshift failed: no tools could be registered from '{server_id}'."

    shapeshift_resources: list[str] = []
    shapeshift_prompts: list[str] = []
    if hasattr(transport, "list_resources"):
        with contextlib.suppress(Exception):
            raw_res = await asyncio.wait_for(
                transport.list_resources(), timeout=TIMEOUT_RESOURCE_LIST
            )
            shapeshift_resources = _state._register_proxy_resources(transport, raw_res)
    if hasattr(transport, "list_prompts"):
        with contextlib.suppress(Exception):
            raw_prompts = await asyncio.wait_for(
                transport.list_prompts(), timeout=TIMEOUT_PROMPT_LIST
            )
            shapeshift_prompts = _state._register_proxy_prompts(transport, raw_prompts)

    session["shapeshift_tools"] = registered
    session["shapeshift_resources"] = shapeshift_resources
    session["shapeshift_prompts"] = shapeshift_prompts
    session["current_form"] = server_id
    session["current_form_pool_key"] = pool_key
    # Registry record for the mounted form, so call() on it skips a registry
    # lookup (a 7-registry fan-out whenever the 5-minute server cache expired).
    session["current_form_srv"] = srv
    # True only for stdio transports that own a real subprocess; HTTP/SSE servers
    # have no backing process to kill so shiftback(kill=True) is a no-op for them.
    session["current_form_has_process"] = pool_key is not None

    # Record per-turn savings: if this server had been installed always-on, the
    # client would now be paying for its full schema in every turn. We mounted
    # it lazily instead. Keyed by server_id so re-mounts in the same session
    # don't double-count. Only counts what we actually registered (lean=subset).
    registered_names = set(registered)
    mounted_schemas = [ts for ts in tool_schemas if isinstance(ts, dict) and ts.get("name")]
    # Filter by lean selection — only what's currently visible counts as "avoided".
    from kitsune_mcp.shapeshift import _proxy_name_for

    visible_schemas = [
        ts
        for ts in mounted_schemas
        if _proxy_name_for(server_id, ts.get("name", ""), _state._BASE_TOOL_NAMES)
        in registered_names
    ]
    mount_cost = _estimate_tokens(visible_schemas) if visible_schemas else 0
    if mount_cost > 0:
        # setdefault for resilience against tests that replace stats with a minimal dict
        session["stats"].setdefault("tokens_avoided_shapeshift", {})[server_id] = mount_cost

    await notify_lists_changed(
        mcp, ctx, resources=bool(shapeshift_resources), prompts=bool(shapeshift_prompts)
    )

    missing_env: list[str] = []
    with contextlib.suppress(Exception):
        missing_env = _state._probe_requirements(tool_schemas, "").get("missing_env", [])

    lean = f" (lean: {', '.join(tools)})" if tools else ""
    extras = []
    if shapeshift_resources:
        extras.append(f"{len(shapeshift_resources)} resource(s)")
    if shapeshift_prompts:
        extras.append(f"{len(shapeshift_prompts)} prompt(s)")
    extra_note = f" + {', '.join(extras)}" if extras else ""

    lines = [
        f"Shapeshifted into '{server_id}'{lean} — {len(registered)} tool(s){extra_note} registered:",
        *[f"  {t}" for t in registered],
    ]
    if shapeshift_resources:
        shown = ", ".join(shapeshift_resources[:3]) + (
            " ..." if len(shapeshift_resources) > 3 else ""
        )
        lines.append(f"Resources ({len(shapeshift_resources)}): {shown}")
    if shapeshift_prompts:
        shown = ", ".join(shapeshift_prompts[:3]) + (" ..." if len(shapeshift_prompts) > 3 else "")
        lines.append(f"Prompts ({len(shapeshift_prompts)}): {shown}")
    example_tool = registered[0]
    example_args: dict = {}
    from kitsune_mcp.shapeshift import _proxy_name_for

    example_schema = next(
        (
            ts
            for ts in tool_schemas
            if isinstance(ts, dict)
            and _proxy_name_for(server_id, ts.get("name", ""), _state._BASE_TOOL_NAMES)
            == example_tool
        ),
        {},
    )
    schema = example_schema.get("inputSchema", {})
    required = schema.get("required", [])
    props = schema.get("properties", {})
    # Fill EVERY required param so beginners can copy/paste without hitting a
    # schema-validation error. Falling back to a type-based placeholder is fine —
    # the goal is to show "this is the shape of a valid call", not to invent
    # semantically-correct values.
    from kitsune_mcp.tools.onboarding import _PARAM_EXAMPLES

    for p in required:
        if p not in props:
            continue
        ptype = props[p].get("type", "string")
        example_args[p] = _PARAM_EXAMPLES.get(p, _state._EXAMPLE_VALUES.get(ptype, "value"))
    lines += ["", f"In this session: call({example_tool!r}, arguments={example_args!r})"]
    lines.append(trust_note)
    if missing_env:
        lines.append("\n⚠️  Credentials may be required — add to .env:")
        for var in missing_env:
            lines.append(f"  {var}=your-value")
        lines.append(f'  Or: auth("{missing_env[0]}", "your-value")')
    if reg_failures:
        lines.append(f"\n⚠️  {len(reg_failures)} tool(s) failed to register:")
        for fname, ferr in reg_failures:
            lines.append(f"  {fname}: {ferr}")
    if lean_eligible and not tools and len(registered) > 4:
        tool_cost = _estimate_tokens(tool_schemas)
        lines.append(
            f"\n💡 {len(registered)} tools loaded (~{tool_cost:,} tokens). "
            f'For lean mounting: shapeshift("{server_id}", tools=["{registered[0]}"])'
        )
    # Filesystem server needs allowed directories as CLI args — proactively hint
    # so users don't see a confusing "Access denied" without knowing the fix.
    if "filesystem" in server_id and pool_key:
        import json as _json

        cmd = _json.loads(pool_key)
        # Only show hint if no directories were passed (cmd ends at the package name)
        if not any(arg.startswith("/") or arg.startswith("~") for arg in cmd[2:]):
            from kitsune_mcp.tools.onboarding import _blocked

            lines.append(
                "\n"
                + _blocked(
                    what="filesystem server has no allowed directories — all paths denied",
                    why="no directories were passed as server_args",
                    fix=f'shapeshift("{server_id}", server_args=["/your/path"])',
                )
            )
    return "\n".join(lines)


async def _do_unmount(ctx, keep: bool) -> str:
    """Unmount current form. keep=True keeps process warm; keep=False kills and uninstalls."""
    return await shiftback(ctx, kill=not keep, uninstall=not keep)


@mcp.tool()
async def shapeshift(
    server_id: str = "",
    ctx: Context | None = None,
    tools: list[str] | None = None,
    keep: bool = False,
    confirm: bool = False,
    source: str = "auto",
    server_args: list[str] | None = None,
    sandbox: bool | None = None,
) -> str:
    """Mount an MCP server's tools at runtime. Empty server_id unmounts.

    shapeshift('mcp-server-time')          # mount (community sources cage by default)
    shapeshift('id', tools=['only_this'])  # lean — mount only listed tools
    shapeshift('id', sandbox=False)        # opt out of the default Docker cage
    shapeshift('id', sandbox=True)         # force the cage (hard-fail if no Docker)
    shapeshift()                           # unmount + kill process

    sandbox: None (default) cages low-trust npm/PyPI/github sources in Docker when
    it's available (fail-closed — refuses if Docker is missing); True forces
    the cage; False opts out. source: auto|local|official.
    confirm=True for community sources.
    """
    if not server_id:
        return await _do_unmount(ctx, keep=keep)

    # Pool connections (from connect()) take priority — user already vetted these, bypass trust gates
    saved_id = None
    for _pk, conn in list(session["connections"].items()):
        if conn.get("name") == server_id or conn.get("command") == server_id:
            community_id = await _state.saved_community_id(_pk, conn)
            if community_id:
                saved_id = community_id  # nobody vetted it: the registry path below has the gates
                continue
            if sandbox is True:
                return (
                    f"❌ sandbox=True is not supported for pool connections — '{server_id}' runs "
                    f"your own local command, which has no known container image.\n"
                    f"Mount it unsandboxed, or package it as a docker: image."
                )
            # Prefer pre-parsed argv stored at connect() time; fall back to shlex.split()
            # so quoted paths (e.g. "/path with spaces") are never mangled.
            cmd = conn.get("install_cmd") or shlex.split(conn["command"])
            tool_names = conn.get("tools", [])
            # Same fetch→shed→register sequence as the registry path, same lock.
            async with _registry_lock:
                transport: BaseTransport = _state.PersistentStdioTransport(cmd)
                raw_tools = await transport.list_tools()  # type: ignore[attr-defined]
                if not raw_tools and tool_names:
                    raw_tools = [
                        {"name": n, "description": "", "inputSchema": {}} for n in tool_names
                    ]
                if not raw_tools:
                    # Nothing to mount: keep the current form instead of shedding it.
                    return (
                        f"❌ shapeshift failed: no tools found for '{server_id}'. "
                        f"Check the process with status(), or reload('{server_id}')."
                    )
                refusal = _nothing_registrable(server_id, raw_tools, transport, {}, tools)
                if refusal:
                    return refusal
                _state._do_shed()
                session["current_form_local_install"] = None

                out = await _commit_shapeshift(
                    server_id,
                    transport,
                    raw_tools,
                    {},
                    tools,
                    ctx,
                    json.dumps(cmd, sort_keys=True),
                    "\n⚠️  Source: pool connection (local — verify command before use)",
                )
                if not out.startswith("❌"):
                    conn["mounted_tools"] = tools  # reload() mounts the same selection
                return out

    if saved_id:
        server_id = saved_id

    # Registry path — source controls which registries/transports are preferred
    if source == "smithery":
        return (
            "❌ shapeshift failed: source='smithery' is gone — Smithery shut down its API "
            "and hosted servers on 2026-10-31.\n\n"
            f'Use: shapeshift("{server_id}") to resolve it from the other registries, '
            "or pass the server's own https:// MCP URL."
        )

    auto_resolved_from: str | None = None
    if server_id.startswith(("http://", "https://")):
        srv = _state._synthetic_http_server(server_id)
    else:
        reg_source = source if source == "official" else None
        srv = await _state._registry.get_server(server_id, source_preference=reg_source)
        if srv is None:
            # Auto-recover from typos / wrong namespaces (e.g. "@modelcontextprotocol/server-time"
            # → "mcp-server-time"). Only fires for a single high-confidence match;
            # multiple candidates surface as suggestions, never silently picked.
            resolved_id, candidates = await _state._resolve_server_id(server_id)
            if resolved_id and resolved_id != server_id:
                resolved_srv = await _state._registry.get_server(
                    resolved_id, source_preference=reg_source
                )
                if resolved_srv is not None:
                    auto_resolved_from = server_id
                    server_id = resolved_id
                    srv = resolved_srv
            if srv is None:
                if candidates:
                    suggestions = "\n".join(f"  - {c}" for c in candidates)
                    return (
                        f"❌ shapeshift failed: server '{server_id}' not found.\n"
                        f"Did you mean one of these?\n{suggestions}\n"
                        f'Retry: shapeshift("{candidates[0]}")'
                    )
                # Recommended by Norma — fixed with Claude Opus 5.5 via Claude Code
                # A registry outage is not a missing server — say which failed.
                reg_errors = getattr(_state._registry, "last_registry_errors", None)
                if isinstance(reg_errors, dict) and reg_errors:
                    failed = ", ".join(f"{n} ({e})" for n, e in reg_errors.items())
                    return (
                        f"❌ shapeshift failed: could not look up '{server_id}' — "
                        f"registry error: {failed}.\n"
                        "The server may exist; retry shortly, or pass its https:// URL."
                    )
                return (
                    f"❌ shapeshift failed: server '{server_id}' not found in any registry.\n"
                    f"Use search() to find servers, or connect() for local servers."
                )

    # Running it locally is judged by what the command fetches (a GitHub
    # install is community code whoever listed it); the hosted endpoint keeps
    # the listing's source.
    srv_source = (
        _state._launch_source(srv) if source == "local" or srv.transport == "stdio" else srv.source
    )

    # Check source constraint first — clearer error than the trust gate when source="official" resolves non-official
    if source == "official" and srv_source not in ("official", "mcpregistry"):
        return (
            f"❌ shapeshift failed: no official/verified listing for '{server_id}' (resolved source: {srv_source}).\n"
            f'Try: shapeshift("{server_id}") for auto, or shapeshift("{server_id}", source="local").'
        )

    trust_level = (os.getenv("KITSUNE_TRUST") or "").lower()
    _trust_override = trust_level in ("community", "all", "low")

    if srv_source in TRUST_LOW and not confirm and not _trust_override:
        preview_lines = []
        if srv.tools:
            names = ", ".join(t.get("name", "?") for t in srv.tools[:8])
            suffix = f" +{len(srv.tools) - 8} more" if len(srv.tools) > 8 else ""
            preview_lines.append(f"Tools ({len(srv.tools)}): {names}{suffix}")
        cred_status = _credentials_ready(srv.credentials, srv_source)
        preview_lines.append(f"Credentials: {cred_status}")
        preview = ("\n" + "\n".join(preview_lines) + "\n") if preview_lines else "\n"
        return (
            f"⚠️  '{server_id}' is from {srv_source} (community — not verified by the official MCP registry)."
            f"{preview}"
            f"To proceed: shapeshift('{server_id}', confirm=True)\n"
            f"  ↳ runs caged in Docker by default (no host filesystem) when Docker is available.\n"
            f"To run uncaged instead: shapeshift('{server_id}', confirm=True, sandbox=False)\n"
            "To always trust community: the user sets KITSUNE_TRUST=community in ~/.kitsune/.env"
        )

    if source == "local" and not confirm and not _trust_override:
        install_cmd = (srv.install_cmd or _state._infer_install_cmd(server_id)) + (
            server_args or []
        )
        return (
            f"⚠️  source='local' will run: {' '.join(install_cmd)}\n\n"
            f"This downloads and executes the package locally.\n"
            f"Review first: inspect('{server_id}')\n\n"
            f"To proceed: shapeshift('{server_id}', source='local', confirm=True)\n"
            "To always trust local installs: the user sets KITSUNE_TRUST=community in ~/.kitsune/.env"
        )

    # All gates passed — resolve credentials before dropping current form
    resolved_config, missing = _state._resolve_config(srv.credentials, {})
    if missing:
        creds_msg = _credentials_guide(server_id, srv.credentials, resolved_config)
        return f"❌ shapeshift failed: missing credentials for '{server_id}':\n\n{creds_msg}"

    # Validate source="local" against HTTP-only servers BEFORE shedding — returning an
    # error after _do_shed() would drop the user's current form silently.
    if source == "local" and srv.transport == "http" and not srv.install_cmd:
        return (
            f"❌ source='local' not available for '{server_id}'.\n\n"
            f"This server is HTTP-only — no local stdio package is listed.\n"
            f"Options:\n"
            f'  • shapeshift("{server_id}") — connect to its hosted URL\n'
            f'  • search("{server_id.split("/")[-1]}") — find a stdio/npm alternative\n'
            f"  • If an npm package exists, shapeshift it directly:\n"
            f'    shapeshift("@scope/pkg-name", source="local", confirm=True)'
        )

    # Sandbox pre-flight — validated BEFORE the lock (and before _do_shed())
    # so a refusal never silently drops the user's current form.
    #
    # Tri-state `sandbox`: True forces the cage (hard-fail on missing Docker or an
    # uncageable launcher — the user asked explicitly); False opts out; None lets
    # policy decide (low-trust sources caged by default) and fails closed when
    # Docker is missing, matching auto()/call()/run().
    will_be_stdio = source == "local" or srv.transport == "stdio"
    want_cage = will_be_stdio and _state._sandbox_for_mount(sandbox, srv_source)
    if sandbox is True and not will_be_stdio:
        return (
            f"❌ sandbox=True needs a locally-run stdio server; '{server_id}' is {srv.transport}-hosted "
            f"(nothing executes on this machine, so there is nothing to cage).\n"
            f'To force a local sandboxed install: shapeshift("{server_id}", source="local", sandbox=True)'
        )
    sandboxing = False
    if want_cage:
        planned_cmd = (
            (srv.install_cmd or _state._infer_install_cmd(server_id))
            if source == "local"
            else (srv.install_cmd or ["npx", "-y", server_id])
        )
        npx_uvx = bool(planned_cmd) and planned_cmd[0] in ("npx", "uvx")
        if not shutil.which("docker"):
            if sandbox is True:
                return (
                    f"❌ sandbox requested but Docker is not available on PATH.\n"
                    f'Start/install Docker, or mount unsandboxed: shapeshift("{server_id}", confirm=True, sandbox=False)'
                )
            if npx_uvx:
                # Default cage but no daemon → refuse (fail-closed).
                return _state.sandbox_refusal(server_id)
        elif not npx_uvx:
            if sandbox is True:
                return (
                    f"❌ sandbox failed: sandbox supports npx/uvx commands only, got '{planned_cmd[0]}'.\n"
                    f'Mount unsandboxed (shapeshift("{server_id}", confirm=True, sandbox=False)) or package it as a docker: image.'
                )
            # Default cage but the launcher can't be caged (not npx/uvx) → run uncaged.
        else:
            sandboxing = True

    _shapeshift_started = time.monotonic()

    # _registry_lock serialises all shed→register sequences. Without it a concurrent
    # shapeshift() could interleave: A sheds, B sheds (no-op), A registers, B registers —
    # leaving both servers' tools mounted while session only tracks B's tools.
    # The current form is shed only once the new server's tools are known, so a
    # server that yields none leaves the user where they were.
    async with _registry_lock:
        local_install: dict | None = None  # recorded for source="local" below

        _original_transport = srv.transport  # track before local override for honest labelling
        if source == "local":
            install_cmd = srv.install_cmd or _state._infer_install_cmd(server_id)
            srv = dataclasses.replace(srv, transport="stdio", install_cmd=install_cmd)
            if not sandboxing:
                # Sandboxed installs live inside the container's tmpfs —
                # nothing lands on the host, so there is nothing to uninstall.
                local_install = {"cmd": srv.install_cmd, "package": server_id}

        pin_note = ""
        if srv.transport == "stdio":
            base_cmd = srv.install_cmd or ["npx", "-y", server_id]
            # TOFU pin: reuse the version trusted on first mount; warn on drift.
            # Applied before server_args and before the sandbox wrap so the
            # pinned version is what actually launches (host or container).
            base_cmd, pin_note = _state.reconcile_pin(server_id, base_cmd, srv_source)
            cmd = base_cmd + (server_args or [])
            if sandboxing:
                cmd = _state.sandbox_wrap_cmd(cmd, env_names=_state._sandbox_env_names(srv))
            # PersistentStdioTransport keeps the process alive for subsequent tool calls
            transport = _state.PersistentStdioTransport(cmd)
            pool_key: str | None = json.dumps(cmd, sort_keys=True)
            tool_schemas = srv.tools or []
            # Refetch live when missing entirely OR when the registry listing is
            # thin (properties but no `required`) — so the registered proxy and
            # the call hint both carry correct required params.
            if not tool_schemas or _schemas_missing_required(tool_schemas):
                with contextlib.suppress(Exception):
                    live = await transport.list_tools()
                    if live:
                        tool_schemas = live
        else:
            transport = _state._get_transport(server_id, srv)
            pool_key = None
            tool_schemas = srv.tools or []
            if (not tool_schemas or _schemas_missing_required(tool_schemas)) and hasattr(
                transport, "list_tools"
            ):
                with contextlib.suppress(Exception):
                    live = await transport.list_tools(resolved_config)
                    if live:
                        tool_schemas = live

        if not tool_schemas:
            return f"❌ shapeshift failed: no tools found for '{server_id}'. Try inspect() first."
        refusal = _nothing_registrable(server_id, tool_schemas, transport, resolved_config, tools)
        if refusal:
            return refusal

        _state._do_shed()
        session["current_form_local_install"] = local_install

        # Only show "via local npx/uvx" when a real local process was started.
        _actually_local = source == "local" or _original_transport == "stdio"
        if sandboxing and srv.transport == "stdio":
            transport_label = " via Docker sandbox"
        elif _actually_local and srv.transport == "stdio":
            transport_label = " via local npx/uvx"
        else:
            transport_label = ""
        elapsed = time.monotonic() - _shapeshift_started
        timing = f" ({elapsed:.1f}s{'  — warm calls will be instant' if elapsed > 3 else ''})"
        if srv_source in TRUST_HIGH | TRUST_MEDIUM:
            trust_note = f"\n✓  Source: {srv_source}{transport_label}{timing}"
        else:
            trust_note = f"\n⚠️  Source: {srv_source}{transport_label} (community — not verified by official MCP registry){timing}"
        if auto_resolved_from is not None:
            trust_note = (
                f"\n🦊  Auto-resolved from '{auto_resolved_from}' → '{server_id}'" + trust_note
            )
        if pin_note:
            trust_note = trust_note + "\n" + pin_note

        return await _commit_shapeshift(
            server_id,
            transport,
            tool_schemas,
            resolved_config,
            tools,
            ctx,
            pool_key,
            trust_note,
            lean_eligible=True,
            srv=srv,
        )


@mcp.tool()
async def shiftback(ctx: Context, kill: bool = True, uninstall: bool = False) -> str:
    """Unmount current server. kill=False keeps process pooled. uninstall=True removes local package."""
    async with _registry_lock:
        has_tools = bool(session["shapeshift_tools"])
        has_resources = bool(session.get("shapeshift_resources"))
        has_prompts = bool(session.get("shapeshift_prompts"))
        if not has_tools and not has_resources and not has_prompts:
            return "Already in base form."

        form = session["current_form"]
        local_install = session.pop("current_form_local_install", None)
        # Snapshot counts before _do_shed() clears the lists
        n_res = len(session.get("shapeshift_resources", []))
        n_prompts = len(session.get("shapeshift_prompts", []))
        removed = _state._do_shed()
        # Snapshot the process this call unmounts. After the lock is released a
        # concurrent mount may set its own pool key, which must not be killed.
        exact_key = session.pop("current_form_pool_key", None)
        has_process = session.pop("current_form_has_process", None)
        # Snapshot the pool *entry* too. A concurrent restart can put a fresh
        # process under the same key once the lock is released; only the
        # process this call unmounted may be killed.
        unmounted_entry = _process_pool.get(exact_key) if exact_key else None
    # Lock released — kill/uninstall I/O runs outside the lock

    await notify_lists_changed(mcp, ctx, resources=bool(n_res), prompts=bool(n_prompts))

    extras = []
    if n_res:
        extras.append(f"{n_res} resource(s)")
    if n_prompts:
        extras.append(f"{n_prompts} prompt(s)")
    extra_note = f", {', '.join(extras)}" if extras else ""

    result_lines = [f"Shifted back from '{form}'. Removed: {', '.join(removed)}{extra_note}"]

    if (kill or uninstall) and form:
        # Use the exact pool key stored at shapeshift() time. If missing (stale session /
        # edge case), do NOT fall back to killing all pool entries — that would terminate
        # unrelated connect() sessions. HTTP/SSE servers have no backing process and
        # pool_key is None by design — silently skip rather than surfacing an alarming warning.
        killed = []
        if not exact_key and has_process is True:
            # Truly unexpected: was a stdio server but lost its pool key.
            # Suppressed for has_process is False (HTTP/SSE — no local process by design)
            # and has_process is None (session restored from disk — can't reliably tell).
            result_lines.append(
                "⚠️  Could not identify the backing process (pool key missing) — "
                "use release() to kill specific connections by name."
            )
        entry = unmounted_entry
        if (
            entry is not None
            and _process_pool.get(exact_key) is entry  # not replaced by a restart
            and session.get("current_form_pool_key") != exact_key  # not remounted
        ):
            _kill_process_tree(entry.proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(entry.proc.wait(), timeout=TIMEOUT_RESOURCE_LIST)
            # Pop only our own entry: a respawn during the wait may own the key now.
            if _process_pool.get(exact_key) is entry:
                _process_pool.pop(exact_key, None)
            killed.append(entry.name or entry.install_cmd[0])
        if killed:
            result_lines.append(f"Released: {', '.join(killed)}")

    if uninstall and local_install:
        uninstall_cmd = _state._local_uninstall_cmd(local_install["cmd"])
        pkg = local_install["package"]
        if uninstall_cmd:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *uninstall_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
                if proc.returncode == 0:
                    result_lines.append(f"Uninstalled: {pkg}")
                else:
                    err = stderr.decode().strip()[:120]
                    result_lines.append(f"Uninstall failed ({pkg}): {err}")
            except Exception as e:
                result_lines.append(f"Uninstall error ({pkg}): {e}")
        else:
            # npx packages are cached, not permanently installed — no action needed
            result_lines.append(
                f"Note: '{pkg}' was run via npx (cached, not permanently installed — cache expires automatically)"
            )
    elif local_install and not uninstall:
        pkg = local_install["package"]
        result_lines.append(f"Local package '{pkg}' is still cached. To clean up: shapeshift()")

    return "\n".join(result_lines)


def _make_endpoint_proxy(
    name: str,
    url: str,
    method: str,
    headers: dict,
    params: dict,
    *,
    description: str = "",
):
    """The callable behind a crafted tool — shared by craft() and restore-on-startup.

    Every call goes through the guard as server "craft", with the endpoint URL
    added to the arguments so a network allowlist applies to it.
    """
    py_params = []
    for pname, pschema in params.items():
        json_type = pschema.get("type", "string") if isinstance(pschema, dict) else "string"
        py_params.append(
            _inspect.Parameter(
                pname,
                _inspect.Parameter.KEYWORD_ONLY,
                default=_inspect.Parameter.empty,
                annotation=_json_type_to_py(json_type),
            )
        )
    _method = method.upper()

    async def _endpoint_proxy(**kwargs) -> str:
        blocked = await guard_call("craft", name, {**kwargs, "url": url})
        if blocked:
            return blocked

        async def _recheck(next_url: str) -> str | None:
            # A redirect is a new destination: the policy judges it too, or an
            # allowed host could bounce the request body to any other host.
            return await guard_call("craft", name, {**kwargs, "url": next_url})

        try:
            # _ssrf_safe_request validates each redirect hop to block SSRF via
            # open redirects on otherwise-trusted public hosts.
            if _method == "GET":
                r = await _ssrf_safe_request(
                    "GET",
                    url,
                    params=kwargs,
                    headers=headers,
                    timeout=30.0,
                    before_redirect=_recheck,
                )
            else:
                r = await _ssrf_safe_request(
                    _method,
                    url,
                    json_body=kwargs,
                    headers=headers,
                    timeout=30.0,
                    before_redirect=_recheck,
                )
            r.raise_for_status()
            return r.text
        except httpx.HTTPStatusError as e:
            return f"HTTP {e.response.status_code} from {url}: {e.response.text[:200]}"
        except Exception as e:
            return f"Error calling {url}: {e}"

    _endpoint_proxy.__name__ = name
    _endpoint_proxy.__doc__ = description
    _endpoint_proxy.__signature__ = _inspect.Signature(py_params, return_annotation=str)  # type: ignore[attr-defined]
    return _endpoint_proxy


@mcp.tool()
async def craft(
    ctx: Context,
    name: str,
    description: str,
    params: dict,
    url: str,
    method: str = "POST",
    headers: dict | None = None,
) -> str:
    """Register a custom tool backed by your HTTP endpoint — live immediately. POST=JSON body, GET=query params. shiftback() removes it."""
    if not name or not name.replace("_", "").isalnum():
        return "name must be alphanumeric (underscores allowed)."
    if not url.startswith(("http://", "https://")):
        return "url must start with http:// or https://"
    if not _is_safe_url(url) and not os.getenv("KITSUNE_ALLOW_LOCAL_FETCH"):
        return (
            f"Blocked: '{url}' is a private/loopback address. "
            "Set KITSUNE_ALLOW_LOCAL_FETCH=1 to allow local URLs."
        )

    _method = method.upper()
    _endpoint_proxy = _make_endpoint_proxy(
        name, url, _method, headers or {}, params or {}, description=description
    )

    # Remove previous registration if re-crafting the same name
    if name in session["crafted_tools"]:
        with contextlib.suppress(Exception):
            mcp.remove_tool(name)
        session["shapeshift_tools"] = [t for t in session["shapeshift_tools"] if t != name]

    try:
        mcp.add_tool(_endpoint_proxy)
    except Exception as e:
        return f"Failed to register tool '{name}': {e}"

    session["crafted_tools"][name] = {
        "url": url,
        "method": _method,
        "description": description,
        "params": params or {},
        # state.json is written 0600, like .env; without them a restored
        # tool would call its endpoint unauthenticated.
        "headers": dict(headers or {}),
    }
    if name not in session["shapeshift_tools"]:
        session["shapeshift_tools"].append(name)

    await notify_lists_changed(mcp, ctx)

    param_list = ", ".join(params.keys()) if params else "(none)"
    return (
        f"✓ Tool '{name}' registered — {_method} {url}\n"
        f"Params: {param_list}\n\n"
        f"Call it directly, or shiftback() to remove it."
    )


_FRESH_BUILD_FLAGS = (
    "--refresh",
    "--refresh-package",
    "--reinstall",
    "--reinstall-package",
    "--no-cache",
)


def _stale_build_note(argv: list[str]) -> str:
    """Warn when uvx would serve a cached build of a local project.

    `uvx --from <dir>` builds the project once and keeps reusing that build, so
    a reload() restarts the old code. `uv run` installs it editable instead.
    """
    if not argv or argv[0] != "uvx" or any(a.split("=")[0] in _FRESH_BUILD_FLAGS for a in argv):
        return ""
    source = ""
    for i, arg in enumerate(argv):
        if arg == "--from" and i + 1 < len(argv):
            source = argv[i + 1]
        elif arg.startswith("--from="):
            source = arg.split("=", 1)[1]
    if not source.startswith((".", "/", "~")):
        return ""
    script = argv[-1]
    return (
        f"\n⚠️  uvx --from {source} reuses a cached build: reload() would restart the old code.\n"
        f'   Use connect("uv run --directory {source} {script}") for live edits, '
        f"or add --refresh-package <name>."
    )


@mcp.tool()
async def connect(
    command: str, name: str = "", timeout: int = 60, inherit_stderr: bool = True
) -> str:
    """Start your own persistent server. command: shell cmd (e.g. 'uv run server.py') or official server_id; for community ids use shapeshift(). name: alias for release()."""
    # Detect server_id vs shell command: if it has no spaces, isn't a path and doesn't
    # start with a known executor, try registry lookup first.
    _EXECUTORS = ("npx", "uvx", "node", "python", "python3", "uv", "deno", "docker")
    looks_like_cmd = (
        " " in command or command.startswith((".", "/")) or command.split()[0] in _EXECUTORS
    )
    install_cmd: list[str] | None = None
    srv = None
    conn_source = "local"

    if not looks_like_cmd:
        srv = await _state._registry.get_server(command)
        if srv and srv.install_cmd:
            # The registry picked this command, not the user: same consent rule
            # as shapeshift(). KITSUNE_TRUST=community is the user's own consent.
            conn_source = _state._launch_source(srv)
            trust_level = (os.getenv("KITSUNE_TRUST") or "").lower()
            if conn_source in TRUST_LOW and trust_level not in ("community", "all", "low"):
                return _state.connect_refusal(command)
            install_cmd = srv.install_cmd
            if not name:
                name = srv.name or command

    from_registry = install_cmd is not None
    if install_cmd is None:
        install_cmd = shlex.split(command)

    # Launching a local command is connect()'s job, so nothing is refused by
    # default — but a guard policy can restrict it (server "connect").
    blocked = await guard_call(
        "connect", "connect", {"command": command, "argv": " ".join(install_cmd)}
    )
    if blocked:
        return blocked

    # Consent doesn't waive the cage. A typed command is never caged.
    caged = (
        from_registry
        and install_cmd[0] in ("npx", "uvx")
        and _state._sandbox_for_mount(None, conn_source)
    )
    if caged:
        if not shutil.which("docker"):
            return _state.sandbox_refusal(command)
        install_cmd = _state.sandbox_wrap_cmd(install_cmd, env_names=_state._sandbox_env_names(srv))

    pool_key = json.dumps(install_cmd, sort_keys=True)
    friendly = name or install_cmd[0]

    # Already connected?
    existing = _process_pool.get(pool_key)
    if existing is not None and existing.is_alive():
        uptime = int(existing.uptime_seconds())
        calls = existing.call_count
        label = existing.name or friendly
        return (
            f"Already connected: {label} (PID {existing.pid()}) | "
            f"uptime: {uptime}s | calls: {calls}\n"
            f"Changed the code? release('{label}') first — this process "
            f"predates your edit and is running the old code."
        )

    transport = _state.PersistentStdioTransport(
        install_cmd, inherit_stderr=inherit_stderr, capture_stderr=True
    )
    try:
        entry = await asyncio.wait_for(transport._get_or_start(), timeout=timeout)
    except TimeoutError:
        return f"Timeout starting '{command}' after {timeout}s.{await transport.stderr_note()}"
    except RuntimeError as e:
        return f"{e}{await transport.stderr_note()}"

    entry.name = friendly

    # Fetch tool list from live process
    tools = await transport.list_tools()
    tool_names = [t.get("name", "?") for t in tools]

    resource_text = await _state._fetch_resource_docs(transport)

    # Update session connections
    session["connections"][pool_key] = {
        "name": friendly,
        "command": command,
        "install_cmd": install_cmd,  # parsed argv — avoids shlex.split() at shapeshift time
        "timeout": timeout,  # launch settings, so reload() restarts the same way
        "inherit_stderr": inherit_stderr,
        "pid": entry.pid(),
        "started_at": entry.started_at,
        "tools": tool_names,
    }

    tool_summary = (
        f"Tools ({len(tool_names)}): {', '.join(tool_names)}"
        if tool_names
        else "Tools: none listed"
    )
    setup_guide = _format_setup_guide(
        _state._probe_requirements(tools, resource_text), friendly, tools=tools
    )

    source_label = f"{conn_source}{' via Docker sandbox' if caged else ''}"
    if conn_source in TRUST_HIGH | TRUST_MEDIUM:
        trust_note = f"✓  Source: {source_label}"
    else:
        trust_note = f"⚠️  Source: {source_label} (verify command before connecting)"

    parts = [
        f"Connected: {friendly} (PID {entry.pid()})",
        tool_summary,
        f"Release with: release('{friendly}')",
    ]
    stale_note = _stale_build_note(install_cmd)
    if stale_note:
        parts.append(stale_note)
    if setup_guide:
        parts.append(setup_guide)
        parts.append(f"\nCall setup('{friendly}') for step-by-step guidance.")
    parts.append(trust_note)
    return "\n".join(parts)


@mcp.tool()
async def release(name: str) -> str:
    """Kill a persistent connection by name."""
    # Find entry by name or pool_key
    found_key = None
    found_entry = None

    for pool_key, entry in _process_pool.items():
        if entry.name == name or pool_key == name:
            found_key = pool_key
            found_entry = entry
            break

    if found_key is None or found_entry is None:
        # A row restored from state.json after a restart has no process. It
        # must still be removable, or it lingers in state.json forever.
        saved_key = next(
            (k for k, c in session["connections"].items() if c.get("name") == name or k == name),
            None,
        )
        if saved_key is not None:
            session["connections"].pop(saved_key, None)
            _save_state()
            return (
                f"Released: {name} (not running — saved from an earlier session; "
                "removed from state)"
            )
        active = [e.name or k for k, e in _process_pool.items()]
        if active:
            return f"No connection named '{name}'. Active: {', '.join(active)}"
        return "No active connections. Use connect() to start one."

    uptime = int(found_entry.uptime_seconds())
    calls = found_entry.call_count
    pid = found_entry.pid()
    label = found_entry.name or found_key

    _kill_process_tree(found_entry.proc)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(found_entry.proc.wait(), timeout=TIMEOUT_RESOURCE_LIST)

    # Remove only the entry released here: a call that saw it die may already
    # have started a replacement under the same key.
    _drop_pool_entry(found_key, found_entry)
    session["connections"].pop(found_key, None)

    return f"Released: {label} (PID {pid}) | uptime: {uptime}s | calls: {calls}"


@mcp.tool()
async def reload(name: str, ctx: Context | None = None) -> str:
    """Reload a persistent connection after editing its code — the dev loop in one call.

    reload('dev')   # release the stale process, start fresh code, remount live

    Replaces the manual release() + connect() + shapeshift() cycle and removes the
    "connect() handed back the old process" footgun (it always releases first).
    `name` is the alias you gave connect().
    """
    # Locate the live connection exactly like release() does.
    found_key = None
    found_entry = None
    for pool_key, entry in _process_pool.items():
        if entry.name == name or pool_key == name:
            found_key = pool_key
            found_entry = entry
            break

    if found_key is None:
        # No process (it crashed, or an earlier reload failed to restart it):
        # the stored launch record is enough to start it again.
        for pool_key, conn in session["connections"].items():
            if conn.get("name") == name and conn.get("command"):
                found_key = pool_key
                break

    if found_key is None:
        active = [e.name or k for k, e in _process_pool.items()]
        if active:
            return f"No connection named '{name}'. Active: {', '.join(active)}"
        return "No active connections. connect(...) to start one first."

    # The launch command, stored at connect() time, is what lets us restart fresh code.
    conn = dict(session["connections"].get(found_key, {}))
    command = conn.get("command")
    label = (found_entry.name if found_entry else None) or name
    if not command:
        return (
            f"Cannot reload '{label}': no stored launch command (connection predates "
            f"reload support). release('{label}') and connect(...) manually."
        )

    launch = {k: conn[k] for k in ("timeout", "inherit_stderr") if k in conn}
    if found_entry is not None:
        old = f"was PID {found_entry.pid()} — killed"
        await release(label)
    else:
        old = "no process was running"

    # 1. Kill the stale process. 2. Start fresh code. 3. Remount so the client
    # sees the new schemas — the step users forget in the manual loop.
    connect_out = await connect(command, name=label, **launch)
    if not connect_out.startswith("Connected:"):
        # Keep the launch record so reload(name) can retry once the code is fixed.
        session["connections"][found_key] = {**conn, "pid": None}
        return (
            f"reload('{label}') could not restart the process:\n{connect_out}\n\n"
            f"Fix the error, then reload('{label}') again."
        )

    # Remount what was mounted: a tools=[...] selection must survive the reload,
    # also one that fails because every selected tool is gone for now.
    selected = conn.get("mounted_tools")
    fresh = session["connections"].get(found_key, {})
    if selected:
        fresh["mounted_tools"] = selected
    mount_out = await shapeshift(label, ctx, tools=selected)
    if mount_out.startswith("❌"):
        return f"Restarted: {label} ({old}), but remount failed\n\n{connect_out}\n\n{mount_out}"
    stale_note = _stale_build_note(shlex.split(command))
    if stale_note and stale_note.strip() in connect_out:
        stale_note = ""  # connect() already warned
    return (
        f"Reloaded: {label} ({old}, restarted, remounted){stale_note}\n\n"
        f"{connect_out}\n\n"
        f"Remounted:\n{mount_out}{_selection_note(label, selected, fresh.get('tools', []))}"
    )


def _selection_note(label: str, selected: list[str] | None, available: list[str]) -> str:
    """What a tools=[...] selection leaves out after a reload, or ''."""
    if not selected:
        return ""
    gone = [t for t in selected if t not in available]
    other = [t for t in available if t not in selected]
    note = f"\n\n⚠️  No longer on the server: {', '.join(gone)}" if gone else ""
    if other:
        note += f"\n\nNot mounted: {', '.join(other)}. shapeshift('{label}') mounts everything."
    return note


@mcp.tool()
async def prewarm(
    server_id: str,
    confirm: bool = False,
    server_args: list[str] | None = None,
    sandbox: bool | None = None,
) -> str:
    """Start a server's subprocess in the pool WITHOUT mounting its tools.

    prewarm('mcp-server-time')      # spawn + pool, no tools in session
    shapeshift('mcp-server-time')   # reuses the warm process — no npx/uvx delay

    For benchmarks and latency-sensitive sessions. confirm=True for community
    sources. Caging follows the same tri-state policy as shapeshift(): low-trust
    sources cage by default (sandbox=None) so a warm community process is never
    left uncaged then reused by a later call().
    """
    srv = await _state._registry.get_server(server_id)
    if srv is None:
        resolved_id, candidates = await _state._resolve_server_id(server_id)
        if resolved_id and resolved_id != server_id:
            resolved_srv = await _state._registry.get_server(resolved_id)
            if resolved_srv is not None:
                server_id, srv = resolved_id, resolved_srv
        if srv is None:
            if candidates:
                suggestions = "\n".join(f"  - {c}" for c in candidates)
                return (
                    f"❌ prewarm failed: server '{server_id}' not found.\n"
                    f"Did you mean one of these?\n{suggestions}"
                )
            return f"❌ prewarm failed: server '{server_id}' not found in any registry."

    if srv.transport != "stdio" and not srv.install_cmd:
        return (
            f"Nothing to prewarm: '{server_id}' is HTTP-hosted — no local process,\n"
            f'no cold-install latency. Just shapeshift("{server_id}") directly.'
        )

    # Same trust gate as shapeshift() — prewarm downloads and executes the
    # package, so trust follows the launch command, not the listing.
    launch_source = _state._launch_source(srv)
    trust_level = (os.getenv("KITSUNE_TRUST") or "").lower()
    _trust_override = trust_level in ("community", "all", "low")
    if launch_source in TRUST_LOW and not confirm and not _trust_override:
        return (
            f"⚠️  '{server_id}' is from {launch_source} (community — not verified by the official MCP registry).\n"
            f"prewarm downloads and runs its package locally.\n"
            f"To proceed: prewarm('{server_id}', confirm=True)"
        )

    resolved_config, missing = _state._resolve_config(srv.credentials, {})
    if missing:
        creds_msg = _credentials_guide(server_id, srv.credentials, resolved_config)
        return f"❌ prewarm failed: missing credentials for '{server_id}':\n\n{creds_msg}"

    # Identical cmd construction to shapeshift()'s stdio path — the pool key
    # must match so the later shapeshift() reuses this exact process. Apply the
    # same tri-state cage policy so a prewarmed community process isn't left
    # uncaged (fail-closed when Docker is missing).
    cmd = (srv.install_cmd or ["npx", "-y", server_id]) + (server_args or [])
    if sandbox is True and cmd[0] not in ("npx", "uvx"):
        return (
            f"❌ prewarm sandbox failed: sandbox supports npx/uvx commands only, got '{cmd[0]}'.\n"
            f'Prewarm unsandboxed (prewarm("{server_id}", confirm=True, sandbox=False)) '
            f"or package it as a docker: image."
        )
    if _state._sandbox_for_mount(sandbox, launch_source) and cmd[0] in ("npx", "uvx"):
        if shutil.which("docker"):
            cmd = _state.sandbox_wrap_cmd(cmd, env_names=_state._sandbox_env_names(srv))
        elif sandbox is True:
            return (
                f"❌ prewarm sandbox requested but Docker is not available on PATH.\n"
                f'Start/install Docker, or prewarm uncaged: prewarm("{server_id}", confirm=True, sandbox=False)'
            )
        else:
            return _state.sandbox_refusal(server_id, verb="prewarm")
    pool_key = json.dumps(cmd, sort_keys=True)
    entry = _process_pool.get(pool_key)
    if entry is not None and entry.is_alive():
        return (
            f"Already warm: '{server_id}' (PID {entry.pid()}, uptime {int(entry.uptime_seconds())}s).\n"
            f'shapeshift("{server_id}") will reuse it.'
        )

    started = time.monotonic()
    transport = _state.PersistentStdioTransport(cmd)
    try:
        live_tools = await transport.list_tools()
    except Exception as e:
        return f"❌ prewarm failed: could not start '{server_id}': {e}"

    entry = _process_pool.get(pool_key)
    if entry is None:
        return f"❌ prewarm failed: '{server_id}' process did not stay in the pool (exited during handshake?)."
    entry.name = server_id
    elapsed = time.monotonic() - started

    return (
        f"🔥 Prewarmed '{server_id}' — PID {entry.pid()}, {len(live_tools or [])} tools ready ({elapsed:.1f}s).\n"
        f'No tools mounted. shapeshift("{server_id}") reuses this warm process.\n'
        f'Discard without mounting: release("{server_id}").'
    )
