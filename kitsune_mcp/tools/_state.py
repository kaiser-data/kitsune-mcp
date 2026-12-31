"""Shared state and helpers for kitsune_mcp.tools.* submodules.

Submodules access cross-cutting names (registry singleton, transports, mocked
helpers) via `_state.X` so that test-time `mock.patch("kitsune_mcp.tools._state.X")`
intercepts every call site uniformly. Defining a helper here vs. in a submodule
is a deliberate choice driven by whether tests mock it.
"""

import asyncio
import contextlib
import os
import re
import shlex
import shutil

from mcp.server.mcpserver.exceptions import ToolError

from kitsune_mcp.constants import (
    MAX_RESOURCE_DOCS,
    RESOURCE_PRIORITY_KEYWORDS,
    TIMEOUT_RESOURCE_LIST,
    TIMEOUT_RESOURCE_READ,
    TRUST_LOW,
)
from kitsune_mcp.credentials import (
    _resolve_config,  # noqa: F401  (accessed as _state._resolve_config in shapeshift + tests)
    _to_env_var,
)
from kitsune_mcp.pins import (
    reconcile as reconcile_pin,  # noqa: F401  (accessed as _state.reconcile_pin in shapeshift + tests)
)
from kitsune_mcp.probe import (
    _doc_uri_priority,
    _probe_requirements,  # noqa: F401  (accessed as _state._probe_requirements in shapeshift + tests)
)
from kitsune_mcp.registry import (
    NpmRegistry,  # noqa: F401  (accessed as _state.NpmRegistry in discovery.py)
    PyPIRegistry,  # noqa: F401  (accessed as _state.PyPIRegistry in discovery.py)
    _registry,
)
from kitsune_mcp.session import session
from kitsune_mcp.shapeshift import (
    _do_shed,  # noqa: F401  (accessed as _state._do_shed in shapeshift tools + tests)
    _proxy_name_for,  # noqa: F401  (accessed as _state._proxy_name_for, backward compat)
    _register_proxy_prompts,  # noqa: F401  (accessed as _state._register_proxy_prompts)
    _register_proxy_resources,  # noqa: F401  (accessed as _state._register_proxy_resources)
    _register_proxy_tools,  # noqa: F401  (accessed as _state._register_proxy_tools)
    _registrable_tools,  # noqa: F401  (accessed as _state._registrable_tools)
)
from kitsune_mcp.transport import (
    BaseTransport,
    DockerTransport,
    HTTPSSETransport,
    PersistentStdioTransport,
    UnresolvedTransport,
    WebSocketTransport,
    _process_pool,
    sandbox_wrap_cmd,  # noqa: F401  (accessed as _state.sandbox_wrap_cmd in shapeshift + tests)
)

# JSON-schema type → example value, for the `call(...)` hint shown to users.
_EXAMPLE_VALUES = {
    "string": "hello world",
    "integer": 1,
    "number": 1.0,
    "boolean": True,
    "array": [],
    "object": {},
}
# JSON-schema type → dummy value, for fabricating args in inspect() full-mode probes.
_DUMMY_VALUES = {"string": "test", "integer": 0, "boolean": False, "number": 0.0}

# Base tool names — used for collision detection in shapeshift()
_BASE_TOOL_NAMES = {
    "auth",
    "search",
    "inspect",
    "call",
    "run",
    "fetch",
    "key",
    "login",
    "auto",
    "status",
    "shapeshift",
    "shiftback",
    "craft",
    "connect",
    "release",
    "reload",
    "test",
    "bench",
    "setup",
    "compare",
    "onboard",
    "prewarm",
}

# Default (lean) profile — server.py prunes to this set when KITSUNE_TOOLS is unset.
# The connect/release/reload trio is lean so the dev loop (Kitsune's headline
# developer loop) works on a default install without KITSUNE_TOOLS=all.
# test() is lean too: "let your agent test the MCP server it's building" is the
# headline use case, and it costs ~125 tokens/turn on load-all clients.
_LEAN_TOOL_NAMES = {
    "status",
    "search",
    "auth",
    "shapeshift",
    "call",
    "auto",
    "connect",
    "release",
    "reload",
    "test",
}


def _active_tool_names() -> set[str]:
    """Resolve the active tool profile from KITSUNE_TOOLS.

    Single source of truth for profile resolution: server.py uses it to prune
    tools at import time, and user-facing messages (e.g. the GATEWAY hint in
    status()) use it to avoid recommending tools outside the active profile.
    """
    env = os.getenv("KITSUNE_TOOLS", "")
    if env.lower() == "all":
        return set(_BASE_TOOL_NAMES)
    if env:
        return {t.strip() for t in env.split(",")} & _BASE_TOOL_NAMES
    return set(_LEAN_TOOL_NAMES)


# Used by compare() to estimate token cost when a probe is gated/failed but
# the registry knows the tool count. Calibrated from measured probes:
# stdio MCP tool descriptions average ~600 tokens each (very rough).
_AVG_TOKENS_PER_TOOL = 600

# Many MCP descriptions literally state their tool count, e.g. "26 tools".
# We parse this as a fallback signal for compare()'s estimate.
_TOOL_COUNT_RE = re.compile(r"\b(\d{1,3})\s+tools?\b", re.IGNORECASE)

_PROBE_CRED_SUFFIXES = ("_TOKEN", "_KEY", "_SECRET", "_API_KEY", "_PAT", "_PASSWORD")


def _track_call(server_id: str, tool_name: str) -> None:
    """Increment call counter for a server and remember the last tool used."""
    prior = session["grown"].get(server_id, {"calls": 0})
    session["grown"][server_id] = {
        "last_tool": tool_name,
        "calls": prior["calls"] + 1,
        "status": "active",
    }


def _get_transport(server_id: str, srv) -> "BaseTransport":
    """Select the right transport for a server_id + optional ServerInfo."""
    if server_id.startswith("docker:"):
        return DockerTransport(server_id[len("docker:") :])
    if server_id.startswith(("ws://", "wss://")):
        return WebSocketTransport(server_id)
    if server_id.startswith(("http://", "https://")):
        # Direct URL escape hatch: a hosted HTTP MCP server. Requests go out
        # without a token until the server answers 401; then kitsune_mcp.oauth
        # follows its challenge to log in, and later requests carry the token.
        return HTTPSSETransport(server_id, deployment_url=server_id)
    if srv is not None and getattr(srv, "transport", None) == "websocket":
        return WebSocketTransport(srv.url)
    if srv is not None and getattr(srv, "transport", None) == "stdio":
        cmd = srv.install_cmd or ["npx", "-y", server_id]
        return PersistentStdioTransport(cmd)
    if srv is not None and getattr(srv, "transport", None) == "http":
        # Hosted HTTP MCP from the registry: talk to its URL directly (OAuth on 401).
        return HTTPSSETransport(srv.id, deployment_url=srv.url)
    return UnresolvedTransport(server_id)


def _extract_tool_schema(tool: dict) -> tuple[dict, set]:
    """Return (properties, required_set) from a tool's inputSchema."""
    schema = tool.get("inputSchema") or {}
    return schema.get("properties") or {}, set(schema.get("required") or [])


async def _fetch_resource_docs(transport: "BaseTransport") -> str:
    """Fetch high-priority resource docs from a transport (best-effort)."""
    try:
        resources = await asyncio.wait_for(
            transport.list_resources(),  # type: ignore[attr-defined]
            timeout=TIMEOUT_RESOURCE_LIST,
        )
        all_uris = [r["uri"] for r in resources]
        doc_uris = sorted(
            (u for u in all_uris if _doc_uri_priority(u) < len(RESOURCE_PRIORITY_KEYWORDS)),
            key=_doc_uri_priority,
        )[:MAX_RESOURCE_DOCS]
        parts = await asyncio.gather(
            *[
                asyncio.wait_for(
                    transport.read_resource(u),  # type: ignore[attr-defined]
                    timeout=TIMEOUT_RESOURCE_READ,
                )
                for u in doc_uris
            ],
            return_exceptions=True,
        )
        return "\n".join(p for p in parts if isinstance(p, str))
    except Exception:
        return ""


def _tool_count_hint(text: str) -> int | None:
    """Pull a plausible tool count out of a server's description."""
    if not text:
        return None
    m = _TOOL_COUNT_RE.search(text)
    if not m:
        return None
    n = int(m.group(1))
    return n if 1 <= n <= 200 else None


def _compare_missing_creds(srv) -> list[str]:
    """Strict missing-cred check for compare().

    Unlike _resolve_config (which filters by cred-shaped suffix to avoid
    blocking on optional config knobs), this trusts the registry: if a cred
    is declared, it's required for probe purposes. Returns env-var names
    in declaration order.
    """
    missing = []
    for cred_key in srv.credentials or {}:
        var = _to_env_var(cred_key)
        if not os.getenv(var):
            missing.append(var)
    return missing


def _humanize_probe_error(err: str) -> str:
    """Map common probe failures to a short, human-readable label."""
    if not err:
        return ""
    if err.startswith("No initialize response"):
        return "init timeout (60s)"
    if err.startswith("Cannot find"):
        return "binary not found"
    if "Path traversal" in err:
        return "rejected: path traversal"
    if "Shell metacharacter" in err:
        return "rejected: shell injection"
    return err[:30]


def _synthetic_http_server(url: str):
    """Build a ServerInfo-shaped object for a bare HTTP MCP URL (OAuth escape hatch)."""
    from urllib.parse import urlparse

    from kitsune_mcp.registry import ServerInfo

    host = urlparse(url).netloc or url
    return ServerInfo(
        id=url,
        name=host,
        description=f"Direct hosted MCP server at {url}",
        source="direct",
        transport="http",
        url=url,
    )


def _probe_trust_ok(srv) -> tuple[bool, str]:
    """Decide whether `inspect()` may auto-probe (i.e. run code from this server).

    Returns (allow, reason). HIGH/MEDIUM-trust registry sources are allowed by
    default. LOW-trust sources, plus anything installed via `npx github:...`
    or `uvx github:...`, require explicit consent (probe=True or KITSUNE_TRUST).
    """
    trust = (os.getenv("KITSUNE_TRUST") or "").lower()
    if trust in ("community", "all", "low"):
        return True, ""
    cmd = srv.install_cmd or []
    pkg = cmd[-1] if cmd else ""
    if pkg.startswith("github:"):
        return False, f"github install via {srv.source}"
    if srv.source in TRUST_LOW:
        return False, f"community source ({srv.source})"
    return True, ""


def _sandbox_active(explicit: bool, source: str) -> bool:
    """Should this mount run inside the Docker sandbox?

    explicit=True (the shapeshift(sandbox=True) flag) always wins. Otherwise
    KITSUNE_SANDBOX sets a session policy: "1"/"true"/"all"/"docker" sandboxes
    every local stdio mount; "community" sandboxes only low-trust sources.
    """
    if explicit:
        return True
    mode = (os.getenv("KITSUNE_SANDBOX") or "").lower()
    if mode == "off":
        return False
    if mode in ("1", "true", "all", "docker"):
        return True
    if mode == "community":
        return source in TRUST_LOW
    return False


def _sandbox_env_names(srv) -> list[str]:
    """Env var NAMES a sandboxed server needs — values are never inlined.

    An unsandboxed stdio subprocess inherits the whole host environment; a
    sandboxed one starts empty, so we forward (by name only, via value-less
    `docker -e KEY`) the vars the server plausibly needs:
      1. Every credential declared in `srv.credentials`.
      2. The same heuristic _probe_env uses — host vars with a cred-shaped
         suffix sharing a name token with the server's id/name (npm/pypi
         listings declare no credentials, so this is the common path).
    Everything else (AWS_*, unrelated API keys) stays on the host.

    srv may be None on ad-hoc paths (run(), unknown-package call()) — no declared
    creds and no identity to match, so nothing is forwarded.
    """
    if srv is None:
        return []
    names = [_to_env_var(c) for c in (srv.credentials or {})]
    haystack = {tok for tok in re.findall(r"[a-z0-9]{4,}", (srv.id + " " + srv.name).lower())}
    if haystack:
        for var in os.environ:
            if var in names or not var.endswith(_PROBE_CRED_SUFFIXES):
                continue
            var_lower = var.lower()
            if any(tok in var_lower for tok in haystack):
                names.append(var)
    return names


def _sandbox_default_for_exec(explicit: bool, source: str) -> bool:
    """Sandbox policy for the auto()/call()/run() execution paths.

    Broader than shapeshift's `_sandbox_active`: on these "magic" paths the model
    (auto) or an ad-hoc caller (call/run) runs a server nobody explicitly vetted,
    so low-trust community sources AND unknown-source local servers default to the
    Docker cage. Any explicit KITSUNE_SANDBOX policy (all/community/…) still
    applies on top via `_sandbox_active`. Medium/high-trust registry sources are
    vetted enough to skip the default cage.
    """
    if _sandbox_active(explicit, source):
        return True
    # KITSUNE_SANDBOX=off is the session-wide escape hatch — it must also switch
    # off the default cage, not just the explicit all/community policy.
    if (os.getenv("KITSUNE_SANDBOX") or "").lower() == "off":
        return False
    return source in TRUST_LOW or not source


def _sandbox_for_mount(sandbox: bool | None, source: str) -> bool:
    """Tri-state cage policy for the shapeshift()/prewarm() mount paths.

    `sandbox` carries the caller's tri-state request:
      True  → always cage (the caller hard-fails if Docker is missing).
      False → never cage (explicit opt-out — the escape hatch).
      None  → policy default: low-trust / unknown-source servers are caged,
              medium/high-trust registry sources are not. An explicit
              KITSUNE_SANDBOX policy (all/community) layers on top;
              KITSUNE_SANDBOX=off disables the default cage.

    Docker availability is NOT checked here (this is pure policy) — the caller
    refuses when the daemon is missing (fail-closed).
    """
    if sandbox is True:
        return True
    if sandbox is False:
        return False
    return _sandbox_default_for_exec(False, source)


class SandboxUnavailable(ToolError):
    """Policy wants a Docker cage for this launch, but Docker is not on PATH.

    Fail-closed: a low-trust / unknown-source server is never run uncaged just
    because the daemon is missing. A ToolError, so a call site that doesn't
    catch it still reaches the client as isError=true with the message below.
    """


def sandbox_refusal(server_id: str, *, verb: str = "shapeshift") -> str:
    """Message for a refused launch: why, and the two explicit opt-outs."""
    return (
        f"❌ '{server_id}' is community/unverified code and Kitsune runs it in a Docker "
        f"sandbox, but Docker is not available on PATH. Nothing was started.\n"
        f"Options:\n"
        f"  • Install or start Docker, then retry\n"
        f'  • Run this server uncaged: {verb}("{server_id}", confirm=True, sandbox=False)\n'
        f"  • Turn the default sandbox off for the session: set KITSUNE_SANDBOX=off"
    )


def connect_refusal(server_id: str) -> str:
    """Message for a community id that connect() doesn't start."""
    return (
        f"⚠️  '{server_id}' is community/unverified code, and connect() is for your own "
        f"server. Nothing was started.\n"
        f'To run it: shapeshift("{server_id}", confirm=True), in the Docker sandbox by default.\n'
        f"If you meant a program of your own with that name, pass its path or full command, "
        f'e.g. connect("uv run server.py", name="dev").'
    )


def sandboxed_stdio_transport(cmd: list[str], srv, explicit: bool = False):
    """Return the transport for an ad-hoc local stdio launch (run()).

    Wraps `cmd` in the hardened Docker profile when policy wants a sandbox and
    `cmd` is an npx/uvx launch; raises SandboxUnavailable if Docker is missing
    then. Otherwise runs it as-is. Used by run(), which builds its own argv and
    has no registry transport.
    """
    source = getattr(srv, "source", "") or ""
    if cmd and cmd[0] in ("npx", "uvx") and _sandbox_default_for_exec(explicit, source):
        if not shutil.which("docker"):
            pkg = cmd[-1] if cmd else ""
            raise SandboxUnavailable(sandbox_refusal(pkg))
        cmd = sandbox_wrap_cmd(cmd, env_names=_sandbox_env_names(srv))
    return PersistentStdioTransport(cmd)


def _launch_source(srv) -> str:
    """Trust source for *running* srv locally: what the command fetches, not who listed it.

    A command that installs from GitHub (`npx github:owner/repo`,
    `uvx --from git+https://github.com/...`) runs whatever the repo's tip is,
    so it is community code whichever registry listed it — Glama keeps such an
    entry as "glama" when it is also remote-capable, which is right for the
    HTTP endpoint and wrong for the local launch.
    """
    from urllib.parse import urlparse

    for part in getattr(srv, "install_cmd", None) or []:
        p = str(part).strip().lower()
        if p.startswith(("github:", "git+")):
            return "github"
        if "://" in p and urlparse(p).hostname in ("github.com", "www.github.com"):
            return "github"
    source = getattr(srv, "source", "") or ""
    if source == "glama" and not getattr(srv, "install_cmd", None):
        # Glama lists the server but names no package; a local launch falls
        # back to `npx -y <id>`, i.e. whatever npm has under that name.
        return "npm"
    return source


async def saved_community_id(pool_key: str, conn: dict) -> str | None:
    """The registry id behind a saved connect() launch that needs consent again, or None.

    connect() used to start community ids on the host, and state.json still has
    those launch commands. Running one again would skip the consent gate and the
    cage. Not affected: commands the user typed (stored argv == the command),
    running processes, and ids from a vetted source. An id that can't be looked
    up counts as community.
    """
    argv, command = conn.get("install_cmd"), conn.get("command")
    if not argv or not command or argv == shlex.split(command):
        return None
    entry = _process_pool.get(pool_key)
    if entry is not None and entry.is_alive():
        return None
    srv = await _registry.get_server(command)
    if srv is not None and _launch_source(srv) not in TRUST_LOW:
        return None
    return command


def transport_for_exec(server_id: str, srv, explicit_sandbox: bool = False):
    """Return the transport for auto()/call() — sandbox local stdio per policy.

    HTTP/WS/OAuth and `docker:` servers route through `_get_transport` unchanged
    (nothing runs locally, so there is nothing to cage). For a local stdio server
    the launch is Docker-wrapped when policy wants a cage and the launch is
    npx/uvx — and refused (SandboxUnavailable) if Docker is missing then. Every
    other case delegates to `_get_transport` unchanged.
    """
    if server_id.startswith(("http://", "https://", "ws://", "wss://", "docker:")):
        return _get_transport(server_id, srv)
    if srv is not None and getattr(srv, "transport", None) not in (None, "stdio"):
        return _get_transport(server_id, srv)
    source = _launch_source(srv)
    cmd = getattr(srv, "install_cmd", None) or _infer_install_cmd(server_id)
    if cmd and cmd[0] in ("npx", "uvx") and _sandbox_default_for_exec(explicit_sandbox, source):
        if not shutil.which("docker"):
            raise SandboxUnavailable(sandbox_refusal(server_id))
        wrapped = sandbox_wrap_cmd(cmd, env_names=_sandbox_env_names(srv))
        return PersistentStdioTransport(wrapped)
    return _get_transport(server_id, srv)


def _probe_env(srv) -> dict:
    """Build a sanitized env for inspect probes.

    Passes only PATH, HOME (a tempdir), TMPDIR, and credential-shaped env
    vars relevant to this server. Two passes:
      1. Vars explicitly declared in `srv.credentials`.
      2. Heuristic — vars whose name shares a token with the server's id/name
         (e.g. `NOTION_TOKEN` for `@notionhq/notion-mcp-server`). Helps when
         the registry didn't declare creds but the user has them set.

    Excluded by construction: every other env var (AWS_*, OPENAI_API_KEY, etc.).

    Limitation: does NOT prevent on-disk secret reads (~/.kitsune/oauth,
    ~/.aws). Real isolation is the deferred Docker-sandbox follow-up.
    """
    import tempfile

    tmpdir = tempfile.mkdtemp(prefix="kitsune-probe-")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": tmpdir,
        "TMPDIR": tmpdir,
    }
    for cred_name in srv.credentials or {}:
        var = _to_env_var(cred_name)
        val = os.environ.get(var)
        if val is not None:
            env[var] = val
    # Heuristic passthrough — match host env vars to server identity.
    haystack = {tok for tok in re.findall(r"[a-z0-9]{4,}", (srv.id + " " + srv.name).lower())}
    if haystack:
        for var, val in os.environ.items():
            if var in env or not var.endswith(_PROBE_CRED_SUFFIXES):
                continue
            var_lower = var.lower()
            if any(tok in var_lower for tok in haystack):
                env[var] = val
    return env


def _probe_label(srv) -> str:
    """Human-readable summary of how a probe was run, for the TOOLS line."""
    if srv.source == "direct" and srv.transport == "http":
        return f"via OAuth {srv.url}"
    if srv.install_cmd:
        return f"via {' '.join(srv.install_cmd)}"
    return "live"


def _infer_install_cmd(server_id: str) -> list[str]:
    """npm-style (@scope/pkg, has /, no dots) → npx -y; Python-style (has dots) → uvx."""
    if server_id.startswith("@") or "/" in server_id or "." not in server_id:
        return ["npx", "-y", server_id]
    return ["uvx", server_id]


def _local_uninstall_cmd(install_cmd: list[str]) -> list[str] | None:
    """uvx pkg → uv tool uninstall pkg. npx → None (cache is ephemeral)."""
    if install_cmd and install_cmd[0] == "uvx" and len(install_cmd) >= 2:
        return ["uv", "tool", "uninstall", install_cmd[-1]]
    return None


# ---------------------------------------------------------------------------
# Fuzzy server-id resolution (auto-recovery for typos / wrong namespaces)
# ---------------------------------------------------------------------------

_RESOLVE_PREFIXES = ("mcp-server-", "server-mcp-", "mcp-", "server-")
_RESOLVE_SUFFIXES = ("-mcp-server", "-mcp")


def _normalize_for_match(s: str) -> str:
    """Strip @org/, leading mcp-server- / server-mcp- / mcp-, trailing -mcp[-server],
    lowercase, then keep alphanumerics only.

    Examples:
      @modelcontextprotocol/server-time → "time"
      mcp-server-time                   → "time"
      @scope/foo-bar-mcp                → "foobar"
    """
    if not s:
        return ""
    s = s.lower()
    if s.startswith("@") and "/" in s:
        s = s.split("/", 1)[1]
    for prefix in _RESOLVE_PREFIXES:
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    for suffix in _RESOLVE_SUFFIXES:
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    return re.sub(r"[^a-z0-9]", "", s)


async def _resolve_server_id(server_id: str) -> tuple[str | None, list[str]]:
    """Try fuzzy resolution of a missing server_id across all registries.

    Returns (resolved_id, candidates):
      - (resolved_id, [resolved_id]) if exactly one high-confidence match
      - (None, [a, b, c])           if multiple plausible matches
      - (None, [])                  if nothing close

    "High confidence" = exact-equal normalized form first; if none, fall back
    to substring overlap. Auto-resolution only fires when there's a single
    match — multiple matches are listed for the caller to disambiguate, never
    silently picked.
    """
    needle = _normalize_for_match(server_id)
    if not needle:
        return None, []
    try:
        candidates = await _registry.search(needle, limit=10)
    except Exception as e:
        # Recommended by Norma — fixed with Claude Opus 5.5 via Claude Code
        # Record the failure so shapeshift() reports an outage, not "not found".
        with contextlib.suppress(Exception):
            _registry.last_registry_errors = {"search": type(e).__name__}
        return None, []
    if not candidates:
        return None, []

    # Dedupe candidates by id — defends against any future case where the
    # same canonical entry surfaces from multiple registries. (MultiRegistry
    # already dedupes by name, but this layer should be robust anyway.)
    seen_ids: set[str] = set()
    deduped = []
    for s in candidates:
        if s.id not in seen_ids:
            seen_ids.add(s.id)
            deduped.append(s)

    exact = [s for s in deduped if _normalize_for_match(s.id) == needle]
    if len(exact) == 1:
        return exact[0].id, [exact[0].id]
    if len(exact) > 1:
        return None, [s.id for s in exact[:3]]

    substr = [
        s
        for s in deduped
        if needle in _normalize_for_match(s.id) or _normalize_for_match(s.id) in needle
    ]
    if len(substr) == 1:
        return substr[0].id, [substr[0].id]
    if len(substr) > 1:
        return None, [s.id for s in substr[:3]]
    return None, []
