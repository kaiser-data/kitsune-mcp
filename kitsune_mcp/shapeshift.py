import contextlib
import inspect as _inspect
import os
import re
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver.prompts.base import Prompt as _Prompt
from mcp.server.mcpserver.resources.types import FunctionResource as _FunctionResource
from mcp.server.mcpserver.tools.base import Tool as _Tool
from mcp.server.mcpserver.utilities.func_metadata import func_metadata as _func_metadata
from mcp.types import CallToolResult, TextContent
from pydantic import PrivateAttr, ValidationError

from kitsune_mcp._fastmcp_compat import (
    add_tool_object,
    remove_resource,
)
from kitsune_mcp.app import mcp
from kitsune_mcp.guard import guard_call
from kitsune_mcp.session import _save_state, session
from kitsune_mcp.transport import (
    BaseTransport,
    DockerTransport,
    PersistentStdioTransport,
)
from kitsune_mcp.utils import _extract_content

try:  # ships with the mcp SDK, whose server validates tool input with it
    import jsonschema as _jsonschema
except ImportError:  # pragma: no cover
    _jsonschema = None

# Common param name synonyms. Applied only when the key is absent from the
# tool schema — never overwrites a key the schema actually declares.
_PARAM_ALIASES: dict[str, str] = {
    "from": "source",
    "to": "target",
    "from_timezone": "source_timezone",
    "to_timezone": "target_timezone",
    "src": "source",
    "dst": "target",
    "dest": "target",
    "origin": "source",
    "destination": "target",
    "from_lang": "source_language",
    "to_lang": "target_language",
    "input_lang": "source_language",
    "output_lang": "target_language",
}

# Matches URI template parameters like {path} or {file_name}
_URI_TEMPLATE_RE = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")


def _json_type_to_py(json_type: str) -> type:
    """Convert JSON Schema type string to Python type."""
    mapping = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list,
        "object": dict,
    }
    return mapping.get(json_type, str)


def _prepare_args(transport: BaseTransport, schema_props: set, args: dict) -> dict:
    """Adjust arguments before forwarding; values themselves are never changed except paths.

    - Paths: on macOS, /tmp is a symlink to /private/tmp. Many local stdio
      servers realpath() their allowed directories but not request paths, so
      the comparison fails. Resolve path-like string arguments, but only for a
      local, uncaged process: it shares this machine's filesystem. A Docker or
      remote server has its own, and rewriting there would be wrong.
    - Aliases: remap a common synonym ("from" → "source") when the schema lacks
      the given key but has its canonical name, and the caller did not send it.
    """
    out = dict(args)
    local = isinstance(transport, PersistentStdioTransport) and not isinstance(
        transport, DockerTransport
    )
    if local:
        for k, v in list(out.items()):
            if isinstance(v, str) and "path" in k.lower():
                resolved = os.path.realpath(v)
                if resolved != v and os.path.exists(resolved):
                    out[k] = resolved
    if any(k in _PARAM_ALIASES and k not in schema_props for k in out):
        remapped = {}
        for k, v in out.items():
            if k not in schema_props and k in _PARAM_ALIASES:
                canonical = _PARAM_ALIASES[k]
                if canonical in schema_props and canonical not in out:
                    remapped[canonical] = v
                    continue
            remapped[k] = v
        out = remapped
    return out


def _input_schema(tool_schema: dict) -> dict:
    """The downstream inputSchema as advertised, if it is a usable object schema.

    The low-level server validates every call against the schema a tool
    advertises, so a schema jsonschema cannot use would make the tool
    uncallable. Such a tool gets a permissive object schema; the downstream
    server still validates its own arguments. A schema that omits "type" gets
    "type": "object" added: the server refuses its own tools/list reply when
    any tool lacks it, which would hide every tool from the client.
    """
    schema = tool_schema.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        return {"type": "object"}
    if "type" not in schema:
        schema = {"type": "object", **schema}
    if _jsonschema is not None:
        try:
            _jsonschema.validators.validator_for(schema).check_schema(schema)
        except _jsonschema.SchemaError:
            return {"type": "object"}
    return schema


async def _no_args() -> None:
    return None


class ProxyTool(_Tool):
    """A downstream tool mounted as is.

    Its inputSchema, outputSchema, title, annotations and _meta are advertised
    unchanged; arguments are forwarded as the client sent them (explicit nulls
    included); the result goes back as the server's CallToolResult, keeping
    isError, structuredContent, images, resource links and _meta.
    Downstream annotations are hints for the client, not permissions: Kitsune's
    guard policy still decides what may run.
    """

    _output_schema: dict | None = PrivateAttr(default=None)

    @property
    def output_schema(self) -> dict | None:
        return self._output_schema

    async def run(self, arguments: dict, context: Any = None, convert_result: bool = False) -> Any:
        return await self.fn(arguments)


def _make_proxy_tool(
    server_id: str,
    tool_schema: dict,
    transport: BaseTransport,
    config: dict,
    proxy_name: str | None = None,
) -> ProxyTool:
    original_name = tool_schema["name"]
    schema = _input_schema(tool_schema)
    schema_props = set((schema.get("properties") or {}).keys())

    async def forward(arguments: dict) -> CallToolResult:
        args = _prepare_args(transport, schema_props, dict(arguments or {}))
        blocked = await guard_call(server_id, original_name, args)
        if blocked:
            return CallToolResult(content=[TextContent(type="text", text=blocked)], is_error=True)
        raw = await transport.execute_raw(original_name, args, config)
        try:
            return CallToolResult.model_validate(raw)
        except ValidationError:
            # Not a valid CallToolResult: relay its text rather than fail the call.
            return CallToolResult(
                content=[TextContent(type="text", text=_extract_content(raw))],
                is_error=bool(raw.get("isError")) if isinstance(raw, dict) else True,
            )

    fields = _Tool.model_fields
    kwargs: dict[str, Any] = {
        "fn": forward,
        "name": proxy_name or original_name,
        "description": (tool_schema.get("description") or "")[:120],
        "parameters": schema,
        "fn_metadata": _func_metadata(_no_args),
        "is_async": True,
        "context_kwarg": None,
    }
    optional = {
        "title": tool_schema.get("title"),
        "annotations": tool_schema.get("annotations"),
        "meta": tool_schema.get("_meta"),
        "icons": tool_schema.get("icons"),
    }
    for key, value in optional.items():
        if key in fields and value is not None:
            kwargs[key] = value
    try:
        tool = ProxyTool(**kwargs)
    except ValidationError:
        # Malformed optional metadata (annotations, icons…) must not cost the tool.
        for key in optional:
            kwargs.pop(key, None)
        tool = ProxyTool(**kwargs)
    out_schema = tool_schema.get("outputSchema")
    tool._output_schema = out_schema if isinstance(out_schema, dict) else None
    return tool


def _make_proxy(
    server_id: str,
    tool_schema: dict,
    transport: BaseTransport,
    config: dict,
    proxy_name: str | None = None,
) -> Callable:
    """Create a proxy callable that forwards calls to a remote/local MCP tool.

    proxy_name: the name the tool will be registered as in MCPServer.
                Defaults to tool_schema["name"]. The transport always uses
                the original schema name when calling the remote server.
    """
    original_name = tool_schema["name"]
    fn_name = proxy_name or original_name
    props = (tool_schema.get("inputSchema") or {}).get("properties", {})
    required_set = set((tool_schema.get("inputSchema") or {}).get("required", []))

    params = []
    for pname, pschema in props.items():
        ptype = _json_type_to_py(pschema.get("type", "string"))
        default = _inspect.Parameter.empty if pname in required_set else None
        params.append(
            _inspect.Parameter(
                pname,
                _inspect.Parameter.KEYWORD_ONLY,
                default=default,
                annotation=ptype,
            )
        )

    async def proxy_fn(**kwargs) -> str:
        # Optional params get default=None in our signature so MCPServer/pydantic
        # accept calls that omit them. But forwarding `None` to the inner
        # MCP server fails its schema validation: JSON Schema rejects null for
        # typed params unless explicitly declared as ["type", "null"], which is
        # rare. Drop None-valued kwargs so the inner server applies its own
        # defaults instead of seeing a poison value.
        cleaned = {k: v for k, v in kwargs.items() if v is not None}
        cleaned = _prepare_args(transport, set(props.keys()), cleaned)
        blocked = await guard_call(server_id, original_name, cleaned)
        if blocked:
            return blocked
        return await transport.execute(original_name, cleaned, config)

    proxy_fn.__name__ = fn_name
    proxy_fn.__doc__ = (tool_schema.get("description") or "")[:120]
    proxy_fn.__signature__ = _inspect.Signature(params, return_annotation=str)  # type: ignore[attr-defined]
    return proxy_fn


def _do_shed() -> list[str]:
    """Remove all shapeshifted proxy tools, resources, and prompts.

    Returns list of removed tool names (resources/prompts cleaned up silently).
    """
    removed = []
    for tname in session["shapeshift_tools"]:
        try:
            mcp.remove_tool(tname)
            removed.append(tname)
        except Exception:
            pass
    session["shapeshift_tools"] = []
    # A crafted tool that is shed is gone for good: forget its definition too,
    # or it would come back, untracked, on the next start.
    crafted = session.get("crafted_tools", {})
    forgotten = [t for t in removed if t in crafted]
    for tname in forgotten:
        crafted.pop(tname, None)
    if forgotten:
        _save_state()

    for uri in session.get("shapeshift_resources", []):
        remove_resource(mcp, uri)
    session["shapeshift_resources"] = []

    for pname in session.get("shapeshift_prompts", []):
        with contextlib.suppress(ValueError):
            mcp.remove_prompt(pname)
    session["shapeshift_prompts"] = []

    session["current_form"] = None
    session["current_form_srv"] = None
    return removed


def _register_proxy_resources(transport: "BaseTransport", resources: list[dict]) -> list[str]:
    """Proxy static (non-template) resources from a transport.

    Returns normalized URI strings that were successfully registered.
    Template URIs (containing {param} placeholders) are skipped — they require
    parameter binding that is out of scope for basic proxying.
    """
    registered = []
    for res in resources:
        uri = res.get("uri", "")
        if not uri or _URI_TEMPLATE_RE.search(uri):
            continue
        name = res.get("name") or uri
        description = (res.get("description") or "")[:120]
        mime_type = res.get("mimeType") or "text/plain"
        _uri, _t = uri, transport

        async def _proxy(
            _u=_uri, _tr=_t
        ) -> str:  # no type annotations — validate_call would reject BaseTransport
            try:
                return await _tr.read_resource(_u)
            except Exception as e:
                return f"[Resource unavailable: {e}]"

        _proxy.__name__ = name
        try:
            r = _FunctionResource.from_function(
                fn=_proxy,
                uri=_uri,
                name=name,
                description=description,
                mime_type=mime_type,
            )
            mcp.add_resource(r)
            registered.append(str(r.uri))
        except Exception:
            pass
    return registered


def _make_prompt_proxy(transport: "BaseTransport", name: str):
    """Build one prompt proxy. A factory, so each proxy binds its own name:
    a closure defined in the registration loop would call the last prompt."""

    async def _proxy(**kwargs) -> str:
        messages = await transport.get_prompt(name, kwargs)  # type: ignore[attr-defined]
        return "\n---\n".join(
            f"[{m.get('role', 'user')}]: {m.get('content', {}).get('text', '')}"
            for m in messages
            if isinstance(m, dict)
        )

    return _proxy


def _register_proxy_prompts(transport: "BaseTransport", prompts: list[dict]) -> list[str]:
    """Proxy prompts from a transport.

    Returns list of registered prompt names.
    Builds a proper __signature__ so MCPServer sees the correct argument list.
    """
    registered = []
    for prompt_schema in prompts:
        name = prompt_schema.get("name", "")
        if not name:
            continue
        description = (prompt_schema.get("description") or "")[:120]
        args_schema = prompt_schema.get("arguments", [])
        _proxy = _make_prompt_proxy(transport, name)

        # Build named parameter signature so MCPServer / Pydantic see correct arguments.
        # MUST set both __signature__ (for inspect) and __annotations__ (for Pydantic's
        # get_type_hints()) — Prompt.from_function calls validate_call which reads both.
        params = []
        annotations: dict[str, type] = {"return": str}
        for arg in args_schema:
            arg_name = arg.get("name", "")
            if not arg_name:
                continue
            default = _inspect.Parameter.empty if arg.get("required") else ""
            params.append(
                _inspect.Parameter(
                    arg_name,
                    _inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    default=default,
                    annotation=str,
                )
            )
            annotations[arg_name] = str
        _proxy.__signature__ = _inspect.Signature(params)
        _proxy.__annotations__ = annotations
        _proxy.__name__ = name
        _proxy.__doc__ = description

        try:
            p = _Prompt.from_function(fn=_proxy, name=name, description=description)
            mcp.add_prompt(p)
            registered.append(name)
        except Exception:
            pass
    return registered


def _proxy_name_for(server_id: str, raw_name: str, base_tool_names: set | None) -> str:
    """Translate a raw tool name to the name it will be registered under (handles collisions)."""
    if base_tool_names and raw_name in base_tool_names:
        sanitized = re.sub(r"[^a-z0-9_]", "_", server_id.lower())
        return f"{sanitized}_{raw_name}"
    return raw_name


def _registrable_tools(
    server_id: str,
    tools: list,
    transport: "BaseTransport",
    config: dict,
    base_tool_names: set | None = None,
    only: set[str] | None = None,
) -> list[str]:
    """Proxy names _register_proxy_tools would register, without registering any.

    Run before the current form is shed, so a mount that would register
    nothing (a `tools=` filter matching none, every name taken, schemas that
    cannot be built) fails while the user's current server is still mounted.
    Names held by the current form count as free: it is shed just before
    registering.
    """
    registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", {})
    freed = set(session.get("shapeshift_tools", []))
    names: list[str] = []
    for tool_schema in tools:
        raw_name = tool_schema.get("name", "")
        if not raw_name or (only is not None and raw_name not in only):
            continue
        proxy_name = _proxy_name_for(server_id, raw_name, base_tool_names)
        if proxy_name in names or (proxy_name in registry and proxy_name not in freed):
            continue
        try:
            _make_proxy_tool(server_id, tool_schema, transport, config, proxy_name)
        except Exception:
            continue
        names.append(proxy_name)
    return names


def _register_proxy_tools(
    server_id: str,
    tools: list,
    transport: "BaseTransport",
    config: dict,
    base_tool_names: set | None = None,
    only: set[str] | None = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Register proxy tools for a server, handling name collisions with base tools.

    only: if provided, only register tools whose names are in this set (lean shapeshift).
    Returns (registered_names, failures) where failures is a list of (raw_name, error_str).
    """
    registered = []
    failed = []
    for tool_schema in tools:
        raw_name = tool_schema.get("name", "")
        if not raw_name:
            continue
        if only is not None and raw_name not in only:
            continue
        proxy_name = _proxy_name_for(server_id, raw_name, base_tool_names)
        try:
            added = add_tool_object(
                mcp, _make_proxy_tool(server_id, tool_schema, transport, config, proxy_name)
            )
            if added:
                registered.append(proxy_name)
            else:
                failed.append((raw_name, f"a tool named '{proxy_name}' is already registered"))
        except Exception as e:
            failed.append((raw_name, str(e)[:120]))
    return registered, failed
