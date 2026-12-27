import asyncio
import atexit
import contextlib
import hashlib
import itertools
import json
import os
import re
import signal
import sys
import time
import urllib.parse
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

import kitsune_mcp.credentials as _creds
from kitsune_mcp import oauth
from kitsune_mcp.constants import (
    DOCKER_DEFAULT_MEMORY,
    DOCKER_DEFAULT_PIDS,
    MCP_CLIENT_INFO,
    MCP_PROTOCOL_VERSION,
    POOL_MAX_IDLE_SECONDS,
    POOL_MAX_PROCESSES,
    SANDBOX_NPM_IMAGE,
    SANDBOX_PYPI_IMAGE,
    STDIO_BUFFER_LIMIT,
    TIMEOUT_HTTP_TOOL,
    TIMEOUT_PROMPT_LIST,
    TIMEOUT_RESOURCE_LIST,
    TIMEOUT_STDIO_INIT,
    TIMEOUT_STDIO_TOOL,
)
from kitsune_mcp.session import _save_state, session
from kitsune_mcp.stderr_tail import StderrTail
from kitsune_mcp.utils import (
    _clean_truncate,
    _estimate_tokens,
    _extract_content,
    _get_http_client,
    _origin,
)

# ---------------------------------------------------------------------------
# Install command validation
# ---------------------------------------------------------------------------

_SHELL_METACHAR_RE = re.compile(r"[&;|$`\n]")
_PATH_TRAVERSAL_RE = re.compile(r"\.\.[/\\]")


def _initialize_request(request_id: int = 1) -> dict:
    """Canonical MCP `initialize` JSON-RPC request."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": MCP_CLIENT_INFO,
        },
    }


def _initialized_notification() -> dict:
    """Canonical MCP `notifications/initialized` message (sent after initialize succeeds)."""
    return {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}


def _negotiated_version(init_msg: dict | None) -> str:
    """Protocol version the server settled on in its initialize response.

    Streamable HTTP (spec 2025-03-26+) requires the client to echo this back
    in an MCP-Protocol-Version header on every subsequent request. Falls back
    to our requested version when the server omits it (pre-2025 servers).
    """
    result = (init_msg or {}).get("result") or {}
    return result.get("protocolVersion") or MCP_PROTOCOL_VERSION


def _validate_install_cmd(cmd: list[str]) -> None:
    """Validate argv[0] of an install command for shell injection and path traversal.

    Only checks the executable name (argv[0]) — arguments are passed directly to
    create_subprocess_exec and are not subject to shell interpretation.

    Raises ValueError if the command looks dangerous.
    """
    if not cmd:
        raise ValueError("Empty install command")
    argv0 = cmd[0]
    if _SHELL_METACHAR_RE.search(argv0):
        raise ValueError(f"Shell metacharacter in command: {argv0!r}")
    if _PATH_TRAVERSAL_RE.search(argv0):
        raise ValueError(f"Path traversal in command: {argv0!r}")


def _stdin(proc: asyncio.subprocess.Process) -> asyncio.StreamWriter:
    """proc.stdin, typed. Every child here is spawned with stdin=PIPE, so None is a bug."""
    if proc.stdin is None:
        raise RuntimeError("subprocess was started without a stdin pipe")
    return proc.stdin


class BaseTransport(ABC):
    @abstractmethod
    async def execute(self, tool: str, args: dict, config: dict) -> str:
        """Call a tool and return its result as text (for the hub's own call() tool)."""

    async def call_tool(self, tool: str, args: dict, config: dict) -> dict | str:
        """Call a tool and return the server's tools/call result as sent.

        A str is a failure on Kitsune's side or a JSON-RPC error (no result
        exists). Transports that don't override this fall back to the text
        from execute().
        """
        return {"content": [{"type": "text", "text": await self.execute(tool, args, config)}]}

    async def execute_raw(self, tool: str, args: dict, config: dict) -> dict:
        """CallToolResult dict for a mounted proxy tool: content, structuredContent,
        isError and _meta exactly as the server sent them; failures become isError."""
        out = await self.call_tool(tool, args, config)
        if isinstance(out, str):
            return {"content": [{"type": "text", "text": out}], "isError": True}
        return out


def _record_call(tool: str, args: dict, result: dict) -> None:
    """Session statistics for one successful tools/call."""
    session["stats"]["total_calls"] += 1
    session["stats"]["tokens_sent"] += _estimate_tokens({"tool": tool, "args": args})
    session["stats"]["tokens_received"] += _estimate_tokens(_extract_content(result))


def _as_text(out: dict | str) -> str:
    """Text form of a call_tool() outcome, as execute() has always returned it."""
    if isinstance(out, str):
        return out
    return _clean_truncate(_extract_content(out))


# ---------------------------------------------------------------------------
# Persistent Process Pool
# ---------------------------------------------------------------------------

# Spawn each child in a fresh process group so we can signal the whole tree on
# shutdown. uvx/npx fork a real server as a child — killing only the wrapper
# orphans the child and leaks one zombie per shapeshift cycle (#kill-tree).
_SUBPROC_SPAWN_KWARGS: dict[str, Any]
if sys.platform == "win32":
    _SUBPROC_SPAWN_KWARGS = {
        "creationflags": getattr(__import__("subprocess"), "CREATE_NEW_PROCESS_GROUP", 0),
    }
else:
    _SUBPROC_SPAWN_KWARGS = {"start_new_session": True}


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the process and any children it spawned in its session group.

    POSIX: send SIGKILL to the negated PGID so wrappers (uvx, npx, sh -c …) and
    their children all die at once. Windows: send CTRL_BREAK_EVENT to the
    process group, then fall back to proc.kill().

    All errors are suppressed — by the time we kill, the proc may already be
    reaped (returncode set) or its pgid lookup may fail (Linux race after fork).
    Always safe to call; never raises.

    A wrapper that already exited (npx/uvx often do) can leave the real server
    running in its group; _kill_orphaned_group handles that case.
    """
    if proc.returncode is not None:
        _kill_orphaned_group(proc)
        return
    pid = proc.pid
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        with contextlib.suppress(Exception):
            proc.kill()
        return
    # SAFETY: only SIGKILL a *process group we own*. We spawn every child with
    # start_new_session=True, so a real child is its own session/group leader
    # (pgid == pid). Requiring that before killpg() prevents two ways this used
    # to nuke the wrong group — and, on CI, the whole runner VM:
    #   1. a leaked/mocked pool entry whose pid is a MagicMock or a stale/fake
    #      integer (tests hardcode pid=99999); os.getpgid() on a live-by-chance
    #      pid would return a *foreign* group and killpg() would SIGKILL it.
    #   2. pid reuse racing a just-reaped child.
    # A bare int that doesn't lead its own group is never something we started.
    if isinstance(pid, int) and pid > 1:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
    # Belt-and-braces: also kill the asyncio handle so its transport tears down
    # cleanly even if killpg already reaped the leader. proc.kill() targets only
    # this one pid (never a group), so it is safe on both real and mock procs.
    with contextlib.suppress(ProcessLookupError, Exception):
        proc.kill()


def _kill_orphaned_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL what is left of an exited leader's process group, if it is provably ours.

    Every child is spawned with start_new_session=True, so its group id is its
    pid. POSIX never hands out a pid while a process group with that id still
    exists. So if *no process* holds the leader's pid but the *group* still
    exists, the group is the one we started: kill it. If a process does hold the
    pid, it may be an unrelated program that reused it — leave it alone.

    Only real asyncio Process objects qualify: tests use MagicMock procs with
    made-up pids, which must never reach killpg.
    """
    if sys.platform == "win32" or not isinstance(proc, asyncio.subprocess.Process):
        return
    pid = proc.pid
    if not isinstance(pid, int) or pid <= 1:
        return
    try:
        os.kill(pid, 0)
        return  # a live process has this pid now: not provably ours
    except ProcessLookupError:
        pass  # leader is gone; the pid cannot be reused while its group exists
    except OSError:
        return  # exists but not ours (PermissionError), or unknown
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGKILL)


async def _reap(proc: asyncio.subprocess.Process, timeout: float) -> None:
    """Kill a child and reap it without ever deadlocking on a full pipe.

    A child that has flooded its stdout/stderr PIPE blocks in write(); the
    kernel then keeps the pipe's write end open until the buffered bytes are
    drained. Calling proc.wait() while those pipes stay full can hang forever
    (reproduced on Linux CI: an unread-PIPE child + SIGKILL + wait wedges the
    whole runner). So we drain stdout/stderr to EOF *concurrently* with wait(),
    all under a hard timeout. Safe on mocked procs (guards on a real Process).
    """
    _kill_process_tree(proc)
    if not isinstance(proc, asyncio.subprocess.Process):
        return

    async def _drain(stream) -> None:
        if stream is None:
            return
        with contextlib.suppress(Exception):
            while await stream.read(65536):
                pass

    with contextlib.suppress(asyncio.TimeoutError, Exception):
        await asyncio.wait_for(
            asyncio.gather(
                proc.wait(),
                _drain(proc.stdout),
                _drain(proc.stderr),
                return_exceptions=True,
            ),
            timeout=timeout,
        )


@dataclass
class _PoolEntry:
    proc: asyncio.subprocess.Process
    install_cmd: list
    started_at: float  # time.monotonic()
    next_id: int = 3  # 1=init, 2=initialized notify
    call_count: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    name: str = ""
    last_used_at: float = field(default_factory=time.monotonic)
    dotenv_revision: int = 0  # _creds._dotenv_revision at spawn time

    def pid(self) -> int | None:
        return self.proc.pid

    def uptime_seconds(self) -> float:
        return time.monotonic() - self.started_at

    def is_alive(self) -> bool:
        return self.proc.returncode is None


_process_pool: dict[str, _PoolEntry] = {}  # keyed by json(install_cmd, sort_keys=True)
# One start at a time per pool key, so concurrent first calls share one process
# instead of each spawning one and orphaning all but the last.
_start_locks: dict[str, asyncio.Lock] = {}


def _drop_pool_entry(key: str, entry: "_PoolEntry") -> None:
    """Remove *entry* from the pool, unless a newer process already took its key."""
    if _process_pool.get(key) is entry:
        _process_pool.pop(key, None)


def _kill_all_pool_processes() -> None:
    """Kill every pooled subprocess synchronously.

    Registered as an atexit handler so:
    - Orphaned stdio servers are cleaned up when the MCP server exits (#11)
    - BaseSubprocessTransport.__del__ never fires after the event loop is gone,
      eliminating "RuntimeError: Event loop is closed" teardown noise (#23)
    """
    _save_state()
    for entry in list(_process_pool.values()):
        _kill_process_tree(entry.proc)
    _process_pool.clear()


atexit.register(_kill_all_pool_processes)

# Debounce: skip the O(N) pool sweep if it ran in the last EVICT_DEBOUNCE_SECONDS.
# A hot pool serving 1 call/sec was sweeping every entry on every call; the
# eviction criteria (idle > POOL_MAX_IDLE_SECONDS, typically minutes) are not
# tight enough to need sub-second precision. Forced sweeps still happen via
# `force=True` after process death is observed in the call path.
EVICT_DEBOUNCE_SECONDS = 30.0
_last_evict_at: float = 0.0


def _evict_stale_pool_entries(force: bool = False) -> list[str]:
    """Remove dead or long-idle processes from the pool. Returns evicted keys.

    Debounced: a no-op if the last sweep was within EVICT_DEBOUNCE_SECONDS
    unless force=True.
    """
    global _last_evict_at
    now = time.monotonic()
    if not force and (now - _last_evict_at) < EVICT_DEBOUNCE_SECONDS:
        return []
    _last_evict_at = now
    # A held lock means a call is in flight on that process: never kill it, not
    # for idleness and not for the cap. The cap may be exceeded until it ends.
    to_remove = [
        k
        for k, e in _process_pool.items()
        if not e.is_alive()
        or (not e.lock.locked() and (now - e.last_used_at) > POOL_MAX_IDLE_SECONDS)
    ]
    for k in to_remove:
        entry = _process_pool.get(k)
        if entry is not None:
            _kill_process_tree(entry.proc)
        _process_pool.pop(k, None)
    # Hard cap: if still over limit, evict the oldest idle entries by last_used_at
    excess = len(_process_pool) - POOL_MAX_PROCESSES
    if excess > 0:
        idle = sorted(
            ((k, e) for k, e in _process_pool.items() if not e.lock.locked()),
            key=lambda kv: kv[1].last_used_at,
        )
        for k, e in idle[:excess]:
            _kill_process_tree(e.proc)
            _process_pool.pop(k, None)
            to_remove.append(k)
    return to_remove


async def _ping(entry: "_PoolEntry", timeout: float = 2.0) -> bool:
    """Send tools/list to a live pool entry and confirm it responds. Non-blocking."""
    if not entry.is_alive():
        return False
    try:
        async with entry.lock:
            msg_id = entry.next_id
            entry.next_id += 1
            _stdin(entry.proc).write(
                json.dumps(
                    {"jsonrpc": "2.0", "id": msg_id, "method": "tools/list", "params": {}}
                ).encode()
                + b"\n"
            )
            await _stdin(entry.proc).drain()
            resp = await asyncio.wait_for(
                _read_stdio_response(entry.proc.stdout, msg_id, writer=_stdin(entry.proc)),
                timeout=timeout,
            )
            return resp is not None and "error" not in resp
    except Exception:
        return False


async def _read_stdio_response(
    reader, expected_id: int, timeout: float = 30.0, writer=None
) -> dict | None:
    """Read stdout lines until the response to *expected_id*; None on timeout/EOF.

    Notifications are skipped. A request from the server (sampling, roots,
    ping…) is answered on *writer* when one is given — ping succeeds, the rest
    get "method not found" — so a server that waits for the answer before
    sending our result does not hang the call. Same policy as HTTP servers.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return None
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=remaining)
        except TimeoutError:
            return None
        if not line:
            return None
        try:
            msg = json.loads(line.decode().strip())
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            continue
        # Only a response answers our request. A server-to-client request
        # (sampling, roots, elicitation) carries `method` and may reuse our id.
        if not isinstance(msg, dict):
            continue
        if (
            msg.get("id") == expected_id
            and "method" not in msg
            and ("result" in msg or "error" in msg)
        ):
            return msg
        if writer is not None and "method" in msg and "id" in msg:
            with contextlib.suppress(Exception):  # a dying pipe must not mask our own reply
                writer.write(json.dumps(_server_request_reply(msg)).encode() + b"\n")
                await writer.drain()


class _SSEParser:
    """Incremental text/event-stream parser (WHATWG rules).

    Feed it one line at a time (without the line terminator); it returns an
    event's data when a blank line ends that event. Multiple `data:` lines in
    one event are joined with newlines; only one space after the colon is
    stripped; comment lines (starting with `:`) are ignored.
    """

    def __init__(self) -> None:
        self._data: list[str] = []
        self._event = ""
        self.last_event = "message"  # name of the event flush() returned last

    def feed_line(self, line: str) -> str | None:
        if line == "":
            return self.flush()
        if line.startswith(":"):
            return None
        name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "data":
            self._data.append(value)
        elif name == "event":
            self._event = value
        return None

    def flush(self) -> str | None:
        event, self._event = self._event, ""
        if not self._data:
            return None
        data = "\n".join(self._data)
        self._data = []
        self.last_event = event or "message"
        return data


def _json_messages(data: str) -> list[dict]:
    """JSON-RPC messages in one payload: a single object or a batch array."""
    try:
        parsed = json.loads(data)
    except (json.JSONDecodeError, RecursionError):
        # RecursionError: a server can send JSON nested deeper than the
        # interpreter stack (found by tests/fuzz/fuzz_rpc_parser.py).
        return []
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [m for m in parsed if isinstance(m, dict)]
    return []


def _is_response(msg: dict, request_id: int | None) -> bool:
    """True for a JSON-RPC response (not a request or notification) to request_id.

    request_id=None accepts a response to any request.
    """
    if "method" in msg or ("result" not in msg and "error" not in msg):
        return False
    return request_id is None or msg.get("id") == request_id


def _sse_messages(text: str) -> list[dict]:
    parser = _SSEParser()
    out: list[dict] = []
    for line in [*text.splitlines(), ""]:
        data = parser.feed_line(line)
        if data is not None:
            out.extend(_json_messages(data))
    return out


def _parse_sse(text: str) -> dict | None:
    """First JSON object carried by a buffered SSE body, or None."""
    messages = _sse_messages(text)
    return messages[0] if messages else None


def _parse_rpc_body(text: str, request_id: int | None = None) -> dict | None:
    """The response to request_id in a buffered Streamable HTTP body: SSE or plain JSON.

    Notifications and server-to-client requests on the same stream are skipped.
    """
    messages = _sse_messages(text) or _json_messages(text)
    return next((m for m in messages if _is_response(m, request_id)), None)


class AuthRequired(PermissionError):
    """The server answered 401/403. `challenge` is its WWW-Authenticate header, if any."""

    def __init__(self, status: int, challenge: str | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.challenge = challenge


def _auth_error(r: "_HTTPReply") -> AuthRequired:
    return AuthRequired(r.status, r.headers.get("www-authenticate"))


LIST_MAX_PAGES = 50  # bound a server that never stops paginating


async def _paginate_list(
    fetch: Callable[[dict], Awaitable[dict]], key: str, max_pages: int = LIST_MAX_PAGES
) -> list[dict]:
    """Collect *key* items from an MCP list method across nextCursor pages.

    *fetch* sends one request with the given params and returns its result
    dict. Stops at the last page, at a cursor the server already sent (a loop),
    or after *max_pages*. A failing page ends the walk with what was collected.
    """
    items: list[dict] = []
    params: dict = {}
    seen: set[str] = set()
    for _ in range(max_pages):
        result = await fetch(params)
        page = result.get(key) if isinstance(result, dict) else None
        if isinstance(page, list):
            items.extend(page)
        cursor = result.get("nextCursor") if isinstance(result, dict) else None
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
        params = {"cursor": cursor}
    return items


class CallOutcomeUnknown(RuntimeError):
    """A tools/call reached the server but no result came back; it may have run."""


OUTCOME_UNKNOWN = "outcome unknown"  # marker callers test for: the call may have run


def _outcome_unknown_message(tool: str, server: str, reason: str) -> str:
    return (
        f"⚠️  '{tool}' on {server}: {OUTCOME_UNKNOWN}, {reason}.\n"
        f"  The call may have run. Check its effect before calling it again."
    )


# MCP sessions from HTTP initialize, reused across calls so each tool call
# skips the handshake (#66). The key hashes the bearer token and config, so a
# new token or changed credentials start a new session. Records are immutable
# and stay in the cache while requests use them, so concurrent callers share
# one session; a per-key lock makes sure only one of them runs the handshake.
HTTP_SESSION_MAX_AGE = 30 * 60.0  # seconds; older sessions are closed and re-made
HTTP_SESSION_MAX_COUNT = 64  # oldest session is closed beyond this


@dataclass(frozen=True)
class _HTTPSession:
    endpoint: str
    bearer: str
    session_id: str | None  # None: the server is stateless and issued no id
    proto: str
    legacy: "_LegacySSEStream | None" = None  # set for 2024-11-05 HTTP+SSE servers
    created_at: float = field(default_factory=time.monotonic)

    def expired(self) -> bool:
        return time.monotonic() - self.created_at > HTTP_SESSION_MAX_AGE


@dataclass
class _HTTPReply:
    status: int
    headers: httpx.Headers
    message: dict | None  # the JSON-RPC response to our request, if one arrived

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


_http_sessions: dict[tuple[str, str], _HTTPSession] = {}
_http_session_locks: dict[tuple[str, str], asyncio.Lock] = {}
_http_request_ids = itertools.count(2)


def _http_session_key(endpoint: str, bearer: str, config: dict) -> tuple[str, str]:
    blob = f"{bearer}\0{json.dumps(config, sort_keys=True, default=str)}"
    return endpoint, hashlib.sha256(blob.encode()).hexdigest()


def _http_headers(bearer: str, sess: _HTTPSession | None) -> dict[str, str]:
    hdrs = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if bearer:  # no token yet: the request goes out anonymously
        hdrs["Authorization"] = f"Bearer {bearer}"
    if sess is not None:
        if sess.session_id:
            hdrs["mcp-session-id"] = sess.session_id
        hdrs["MCP-Protocol-Version"] = sess.proto
    return hdrs


def _server_request_reply(msg: dict) -> dict[str, Any]:
    """Our answer to a server-to-client request: ping succeeds, the rest are unsupported.

    Kitsune offers no client capabilities (sampling, roots, elicitation).
    """
    if msg.get("method") == "ping":
        return {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
    return {
        "jsonrpc": "2.0",
        "id": msg["id"],
        "error": {"code": -32601, "message": f"Method not supported: {msg.get('method')}"},
    }


async def _answer_server_request(
    endpoint: str, bearer: str, sess: _HTTPSession | None, msg: dict
) -> None:
    """Reply to a server-to-client request seen on a response stream.

    Kitsune offers no client capabilities (sampling, roots, elicitation), so
    anything but ping gets "method not found"; leaving it unanswered could make
    the server wait forever before it sends our result.
    """
    reply = _server_request_reply(msg)
    with contextlib.suppress(httpx.HTTPError):
        await _get_http_client().post(
            endpoint,
            content=json.dumps(reply),
            headers=_http_headers(bearer, sess),
            timeout=TIMEOUT_HTTP_TOOL,
            follow_redirects=False,
        )


async def _http_post(
    endpoint: str, bearer: str, sess: _HTTPSession | None, payload: dict
) -> _HTTPReply:
    """POST one JSON-RPC message and read the reply as the spec allows.

    The server may answer with application/json or with an SSE stream. A
    stream is read incrementally and closed as soon as the response matching
    our request id arrives; notifications on it are skipped and server-to-client
    requests are answered. Notifications (no id) only need the status code.

    Redirects are followed only when they keep the method and body (307/308)
    and stay on the same origin, e.g. `/mcp` → `/mcp/`. Anything else comes back
    as the 3xx status: the shared client would otherwise replay the JSON-RPC
    body (tool arguments) to whatever host the Location names.
    """
    request_id = payload.get("id") if "method" in payload else None
    client = _get_http_client()
    url = endpoint
    for _ in range(5):
        async with client.stream(
            "POST",
            url,
            content=json.dumps(payload),
            headers=_http_headers(bearer, sess),
            timeout=TIMEOUT_HTTP_TOOL,
            follow_redirects=False,
        ) as r:
            if r.is_redirect:
                await r.aread()
                location = r.headers.get("location")
                nxt = urllib.parse.urljoin(url, location) if location else ""
                if nxt and r.status_code in (307, 308) and _origin(nxt) == _origin(url):
                    url = nxt
                    continue
                return _HTTPReply(r.status_code, r.headers, None)
            return await _read_http_reply(r, url, bearer, sess, request_id)
    return _HTTPReply(310, httpx.Headers(), None)  # too many redirects


async def _read_http_reply(
    r: httpx.Response, endpoint: str, bearer: str, sess: "_HTTPSession | None", request_id
) -> "_HTTPReply":
    """Read one non-redirect reply to _http_post (JSON or an SSE stream)."""
    if request_id is None or not r.is_success:
        await r.aread()
        return _HTTPReply(r.status_code, r.headers, None)

    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype == "text/event-stream":
        parser = _SSEParser()
        async for line in r.aiter_lines():
            data = parser.feed_line(line)
            for msg in _json_messages(data) if data is not None else []:
                if _is_response(msg, request_id):
                    return _HTTPReply(r.status_code, r.headers, msg)
                if "method" in msg and "id" in msg:
                    await _answer_server_request(endpoint, bearer, sess, msg)
        tail = parser.flush()
        for msg in _json_messages(tail) if tail is not None else []:
            if _is_response(msg, request_id):
                return _HTTPReply(r.status_code, r.headers, msg)
        return _HTTPReply(r.status_code, r.headers, None)

    # application/json, or a body with a missing or wrong content type.
    body = (await r.aread()).decode("utf-8", errors="replace")
    return _HTTPReply(r.status_code, r.headers, _parse_rpc_body(body, request_id))


class _LegacySSEStream:
    """Client side of the deprecated 2024-11-05 HTTP+SSE transport.

    The client opens one long-lived GET stream. Its first event, `endpoint`,
    names the URL to POST messages to; responses then arrive on the GET
    stream, matched to their request by id. Kept for servers that predate
    Streamable HTTP (spec: "Backwards compatibility").
    """

    def __init__(self, url: str, bearer: str) -> None:
        self.url = url
        self.bearer = bearer
        self.post_url: str | None = None
        self.closed = False
        self._pending: dict[Any, asyncio.Future[dict]] = {}
        self._ready: asyncio.Future[str] | None = None
        self._task: asyncio.Task[None] | None = None

    def _headers(self) -> dict[str, str]:
        hdrs = {"Content-Type": "application/json"}
        if self.bearer:
            hdrs["Authorization"] = f"Bearer {self.bearer}"
        return hdrs

    async def open(self, timeout: float) -> None:
        self._ready = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._read(self._ready))
        try:
            self.post_url = await asyncio.wait_for(asyncio.shield(self._ready), timeout)
        except BaseException:
            await self.close()
            raise

    def _endpoint_url(self, data: str) -> str:
        """Resolve the endpoint event; it must stay on the server's origin.

        The bearer token goes with every POST, so a stream that names another
        host must not be able to redirect it there.
        """
        url = urllib.parse.urljoin(self.url, data.strip())
        a, b = urllib.parse.urlsplit(self.url), urllib.parse.urlsplit(url)
        if (a.scheme, a.netloc) != (b.scheme, b.netloc):
            raise RuntimeError(f"legacy SSE endpoint {url!r} is on another origin")
        return url

    async def _read(self, ready: "asyncio.Future[str]") -> None:
        error: BaseException = httpx.RemoteProtocolError("legacy SSE stream ended")
        try:
            async with _get_http_client().stream(
                "GET",
                self.url,
                headers={**self._headers(), "Accept": "text/event-stream"},
                timeout=httpx.Timeout(TIMEOUT_HTTP_TOOL, read=None),
                follow_redirects=False,
            ) as r:
                if r.status_code in (401, 403):
                    raise AuthRequired(r.status_code, r.headers.get("www-authenticate"))
                ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if not r.is_success or ctype != "text/event-stream":
                    raise RuntimeError(f"legacy SSE stream: HTTP {r.status_code} ({ctype})")
                parser = _SSEParser()
                async for line in r.aiter_lines():
                    data = parser.feed_line(line)
                    if data is None:
                        continue
                    if parser.last_event == "endpoint":
                        if not ready.done():
                            ready.set_result(self._endpoint_url(data))
                        continue
                    for msg in _json_messages(data):
                        await self._dispatch(msg)
        except asyncio.CancelledError:
            error = httpx.RemoteProtocolError("legacy SSE stream closed")
            raise
        except Exception as e:
            error = e
        finally:
            self.closed = True
            if not ready.done():
                ready.set_exception(error)
            lost = httpx.RemoteProtocolError(f"legacy SSE stream lost: {error}")
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(lost)

    async def _dispatch(self, msg: dict) -> None:
        if "method" in msg:
            if "id" in msg and self.post_url:
                await _answer_server_request(self.post_url, self.bearer, None, msg)
            return
        fut = self._pending.get(msg.get("id"))
        if fut is not None and not fut.done():
            fut.set_result(msg)

    async def request(self, payload: dict) -> _HTTPReply:
        """POST one message; for a request, wait for its response on the stream."""
        if self.closed or not self.post_url:
            # Nothing was sent, so the caller may safely start a new session.
            raise httpx.ConnectError("legacy SSE stream is closed")
        request_id = payload.get("id") if "method" in payload else None
        fut: asyncio.Future[dict] | None = None
        if request_id is not None:
            fut = asyncio.get_running_loop().create_future()
            self._pending[request_id] = fut
        try:
            r = await _get_http_client().post(
                self.post_url,
                content=json.dumps(payload),
                headers=self._headers(),
                timeout=TIMEOUT_HTTP_TOOL,
                follow_redirects=False,
            )
            if fut is None or not r.is_success:
                return _HTTPReply(r.status_code, r.headers, None)
            try:
                msg = await asyncio.wait_for(fut, TIMEOUT_HTTP_TOOL)
            except TimeoutError as e:
                raise httpx.ReadTimeout("no response on the legacy SSE stream") from e
            return _HTTPReply(r.status_code, r.headers, msg)
        finally:
            if request_id is not None:
                self._pending.pop(request_id, None)

    def close_nowait(self) -> None:
        self.closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def close(self) -> None:
        self.close_nowait()
        if self._task is not None:
            with contextlib.suppress(BaseException):
                await self._task


async def _close_http_session(sess: _HTTPSession) -> None:
    """Tell the server a session is no longer needed (spec: DELETE; 405 is allowed)."""
    if sess.legacy is not None:
        await sess.legacy.close()
        return
    if not sess.session_id:
        return
    with contextlib.suppress(httpx.HTTPError):
        await _get_http_client().delete(
            sess.endpoint,
            headers=_http_headers(sess.bearer, sess),
            timeout=5.0,
            follow_redirects=False,
        )


async def close_http_sessions() -> None:
    """Close every cached HTTP MCP session (for shutdown and tests)."""
    sessions = list(_http_sessions.values())
    _http_sessions.clear()
    await asyncio.gather(*(_close_http_session(s) for s in sessions))


def _drop_http_session(key: tuple[str, str], sess: _HTTPSession) -> None:
    """Remove sess from the cache unless another caller already replaced it."""
    if _http_sessions.get(key) is sess:
        del _http_sessions[key]
    if sess.legacy is not None:
        sess.legacy.close_nowait()


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------


class HTTPSSETransport(BaseTransport):
    """Execute tool calls against a hosted HTTP MCP server.

    Requests go straight to the server URL with no token at first; a 401/403
    runs OAuth 2.1 discovery and login (`kitsune_mcp.oauth.authenticate`), and
    later calls send the token.
    """

    def __init__(self, qualified_name: str, deployment_url: str = ""):
        self.qualified_name = qualified_name
        # For a bare URL, qualified_name IS the URL; deployment_url is the same
        # URL so downstream code (list_tools, execute) stays uniform.
        self.deployment_url = deployment_url or qualified_name

    async def _connect_endpoint(self, config: dict) -> tuple[str, str] | None:
        """Return (endpoint_url, bearer_token)."""
        # A stored login if there is one, else no token: public servers need
        # none, and one that does answers 401, which starts the login.
        try:
            token = await oauth.stored_token(self.deployment_url)
        except Exception:
            token = ""
        return self.deployment_url, token

    async def _session(
        self, key: tuple[str, str], endpoint: str, bearer: str, stale: _HTTPSession | None
    ) -> tuple[_HTTPSession, bool]:
        """Return (session, fresh): the cached session for key, or a new one.

        Initialization runs under a per-key lock, so concurrent callers make
        one handshake and then share its session. `stale` is a session the
        caller just saw rejected; it is never handed back.
        """
        lock = _http_session_locks.setdefault(key, asyncio.Lock())
        async with lock:
            cur = _http_sessions.get(key)
            if cur is not None and cur is not stale:
                if not cur.expired():
                    return cur, False
                _drop_http_session(key, cur)
                await _close_http_session(cur)

            r = await _http_post(endpoint, bearer, None, _initialize_request())
            if r.status in (400, 404, 405):
                # Spec backwards compatibility: an old HTTP+SSE server rejects
                # the POST; try its GET stream before giving up.
                sess = await self._legacy_session(endpoint, bearer, r.status)
            else:
                sess = await self._streamable_session(endpoint, bearer, r)

            _http_sessions[key] = sess
            while len(_http_sessions) > HTTP_SESSION_MAX_COUNT:
                oldest_key = min(_http_sessions, key=lambda k: _http_sessions[k].created_at)
                await _close_http_session(_http_sessions.pop(oldest_key))
            return sess, True

    @staticmethod
    def _check_init(r: _HTTPReply) -> dict | None:
        if r.status in (401, 403):
            raise _auth_error(r)
        if not r.ok:
            raise RuntimeError(f"Initialize failed: HTTP {r.status}")
        if r.message and "error" in r.message:
            raise RuntimeError(f"Initialize failed: {r.message['error']}")
        return r.message

    async def _streamable_session(self, endpoint: str, bearer: str, r: _HTTPReply) -> _HTTPSession:
        init_msg = self._check_init(r)
        sess = _HTTPSession(
            endpoint=endpoint,
            bearer=bearer,
            session_id=r.headers.get("mcp-session-id"),
            proto=_negotiated_version(init_msg),
        )
        note = await _http_post(endpoint, bearer, sess, _initialized_notification())
        if note.status in (401, 403):
            raise _auth_error(note)
        return sess

    async def _legacy_session(self, endpoint: str, bearer: str, post_status: int) -> _HTTPSession:
        stream = _LegacySSEStream(endpoint, bearer)
        try:
            await stream.open(TIMEOUT_HTTP_TOOL)
        except PermissionError:
            raise
        except Exception as e:
            raise RuntimeError(
                f"Initialize failed: HTTP {post_status}, and no legacy SSE stream ({e})"
            ) from e
        try:
            init_msg = self._check_init(await stream.request(_initialize_request()))
            sess = _HTTPSession(
                endpoint=endpoint,
                bearer=bearer,
                session_id=None,
                proto=_negotiated_version(init_msg),
                legacy=stream,
            )
            await stream.request(_initialized_notification())
        except BaseException:
            await stream.close()
            raise

        return sess

    async def _rpc(
        self,
        endpoint: str,
        bearer: str,
        config: dict,
        method: str,
        params: dict,
        on_send: Callable[[], None] | None = None,
    ) -> dict | None:
        """Send one JSON-RPC request over this endpoint's (shared) MCP session.

        Raises PermissionError on 401/403. A rejected session (the spec answers
        404, some servers 400) gets one fresh handshake and one more try, but
        only a request the server provably did not run is sent again: a
        tools/call whose response was lost could repeat a mutation, so it
        raises CallOutcomeUnknown instead.
        """
        key = _http_session_key(endpoint, bearer, config)
        request = {
            "jsonrpc": "2.0",
            "id": next(_http_request_ids),
            "method": method,
            "params": params,
        }
        replay_safe = method != "tools/call"
        stale: _HTTPSession | None = None

        for attempt in range(2):
            sess, fresh = await self._session(key, endpoint, bearer, stale)
            can_retry = attempt == 0 and not fresh
            if on_send is not None:
                on_send()  # from here on the server may have received the request
            try:
                if sess.legacy is not None:
                    r = await sess.legacy.request(request)
                else:
                    r = await _http_post(endpoint, bearer, sess, request)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if not can_retry:
                    raise
                stale = sess  # never reached the server: safe to send again
                _drop_http_session(key, sess)
                continue
            except httpx.HTTPError as e:
                if not replay_safe:
                    raise CallOutcomeUnknown(
                        f"connection lost after sending ({type(e).__name__})"
                    ) from e
                if not can_retry:
                    raise
                stale = sess
                _drop_http_session(key, sess)
                continue

            if r.status in (401, 403):
                _drop_http_session(key, sess)
                raise _auth_error(r)
            if r.ok:
                if r.message is not None or replay_safe:
                    return r.message
                raise CallOutcomeUnknown(
                    "the server accepted the call but sent no readable response"
                )
            if r.status in (400, 404):
                # The session was rejected before the call ran.
                _drop_http_session(key, sess)
                if can_retry:
                    stale = sess
                    continue
                raise RuntimeError(f"HTTP {r.status} from the server")
            if not replay_safe:
                raise CallOutcomeUnknown(f"HTTP {r.status} from the server")
            if not can_retry:
                raise RuntimeError(f"HTTP {r.status} from the server")
            stale = sess
            _drop_http_session(key, sess)
        return None

    async def execute(self, tool: str, args: dict, config: dict) -> str:
        return _as_text(await self.call_tool(tool, args, config))

    async def call_tool(self, tool: str, args: dict, config: dict) -> dict | str:
        result = await self._connect_endpoint(config)
        if result is None:
            return self._connect_failure_message()
        endpoint, token = result

        sent = False

        def _mark_sent() -> None:
            nonlocal sent
            sent = True

        async def _run(bearer: str):
            msg = await self._rpc(
                endpoint,
                bearer,
                config,
                "tools/call",
                {"name": tool, "arguments": args},
                on_send=_mark_sent,
            )
            if msg is None:
                raise RuntimeError("Empty response")
            return msg

        no_reply = f"no reply within {TIMEOUT_HTTP_TOOL:g}s"
        try:
            response = await asyncio.wait_for(_run(token), timeout=TIMEOUT_HTTP_TOOL)
        except CallOutcomeUnknown as e:
            return _outcome_unknown_message(tool, self.qualified_name, str(e))
        except TimeoutError:
            if sent:
                return _outcome_unknown_message(tool, self.qualified_name, no_reply)
            return (
                f"Timeout connecting to {self.qualified_name}. Server may be sleeping — try again."
            )
        except PermissionError as e:
            # The server refused the request before running it, so it is
            # safe to log in (or refresh) and send it once more.
            try:
                new_token = await self._reauthenticate(e, token)
                response = await asyncio.wait_for(_run(new_token), timeout=TIMEOUT_HTTP_TOOL)
            except CallOutcomeUnknown as e2:
                return _outcome_unknown_message(tool, self.qualified_name, str(e2))
            except TimeoutError:
                if sent:
                    return _outcome_unknown_message(tool, self.qualified_name, no_reply)
                return f"Timeout connecting to {self.qualified_name} after login — try again."
            except oauth.NoAuthMetadata as e2:
                return f"{self.qualified_name} needs authorization: {e2}"
            except Exception as e2:
                return f"OAuth failed for {self.qualified_name}: {e2}"
        except Exception as e:
            return f"Failed to connect to {self.qualified_name}: {e}"

        if "error" in response:
            err_obj = response["error"]
            return f"Error from {self.qualified_name}/{tool}: {err_obj.get('message', json.dumps(err_obj))}"

        result_data = response.get("result") or {}
        _record_call(tool, args, result_data)
        return result_data

    async def _reauthenticate(self, err: PermissionError, rejected: str) -> str:
        """New token after a 401/403, using the server's challenge for discovery."""
        challenge = err.challenge if isinstance(err, AuthRequired) else None
        return await oauth.authenticate(self.deployment_url, challenge, rejected=rejected or None)

    def _connect_failure_message(self) -> str:
        return f"Cannot reach {self.qualified_name}."

    async def list_tools(self, config: dict | None = None) -> list[dict]:
        """Fetch tools/list from the configured endpoint."""
        if config is None:
            config = {}
        result = await self._connect_endpoint(config)
        if result is None:
            return []
        endpoint, token = result

        async def _run(bearer: str) -> list[dict]:
            async def page(params: dict) -> dict:
                msg = await self._rpc(endpoint, bearer, config, "tools/list", params)
                return (msg or {}).get("result") or {}

            return await _paginate_list(page, "tools")

        try:
            return await asyncio.wait_for(_run(token), timeout=TIMEOUT_HTTP_TOOL)
        except PermissionError as e:
            try:
                new_token = await self._reauthenticate(e, token)
                return await asyncio.wait_for(_run(new_token), timeout=TIMEOUT_HTTP_TOOL)
            except Exception:
                return []
        except Exception:
            return []


class UnresolvedTransport(BaseTransport):
    """Stand-in for a server id no registry resolved and that is not a URL.

    Every call returns a clear "not found" message instead of guessing a host.
    """

    def __init__(self, server_id: str):
        self.qualified_name = server_id

    def _message(self) -> str:
        return (
            f"Server '{self.qualified_name}' was not found in any registry. "
            "Use search() to find it, pass a hosted server's https:// URL, "
            "or connect() a local command."
        )

    async def execute(self, tool: str, args: dict, config: dict) -> str:
        return self._message()

    async def call_tool(self, tool: str, args: dict, config: dict) -> dict | str:
        return self._message()

    async def list_tools(self, config: dict | None = None) -> list[dict]:
        return []


class StdioTransport(BaseTransport):
    """Execute tool calls on local MCP servers via stdio subprocess + JSON-RPC."""

    def __init__(self, install_cmd: list):
        self.install_cmd = install_cmd

    @staticmethod
    def _frame(msg: dict) -> bytes:
        return json.dumps(msg).encode() + b"\n"

    @staticmethod
    async def _read_response(
        reader, expected_id: int, timeout: float = 30.0, writer=None
    ) -> dict | None:
        """Read lines from stdout until expected_id, answering server requests on writer."""
        return await _read_stdio_response(reader, expected_id, timeout, writer=writer)

    async def execute(self, tool: str, args: dict, config: dict) -> str:
        try:
            _validate_install_cmd(self.install_cmd)
        except ValueError as e:
            return str(e)
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.install_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STDIO_BUFFER_LIMIT,
                **_SUBPROC_SPAWN_KWARGS,
            )
        except FileNotFoundError:
            return f"Cannot find '{self.install_cmd[0]}'. Is node/npx installed?"
        except Exception as e:
            return f"Failed to start {self.install_cmd[0]}: {e}"

        try:
            # 1. Initialize (allow extra time for first-run package download)
            _stdin(proc).write(self._frame(_initialize_request()))
            await _stdin(proc).drain()

            init_resp = await self._read_response(
                proc.stdout, expected_id=1, timeout=TIMEOUT_STDIO_INIT, writer=_stdin(proc)
            )
            if init_resp is None:
                return f"No initialize response from {self.install_cmd[0]}"
            if "error" in init_resp:
                return f"Initialize error from {self.install_cmd[0]}: {init_resp['error']}"

            # 2. Notify initialized + 3. Call tool — batched into one flush
            _stdin(proc).write(self._frame(_initialized_notification()))
            _stdin(proc).write(
                self._frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool, "arguments": args},
                    }
                )
            )
            await _stdin(proc).drain()

            tool_resp = await self._read_response(
                proc.stdout, expected_id=2, timeout=TIMEOUT_STDIO_TOOL, writer=_stdin(proc)
            )
            if tool_resp is None:
                return _outcome_unknown_message(tool, self.install_cmd[0], "no reply")
            if "error" in tool_resp:
                err = tool_resp["error"]
                return f"Tool error: {err.get('message', json.dumps(err))}"

            result = tool_resp.get("result", {})
            raw = _extract_content(result)

            tokens_out = _estimate_tokens({"tool": tool, "args": args})
            tokens_in = _estimate_tokens(raw)
            session["stats"]["total_calls"] += 1
            session["stats"]["tokens_sent"] += tokens_out
            session["stats"]["tokens_received"] += tokens_in

            return _clean_truncate(raw)

        except Exception as e:
            return f"Stdio transport error: {e}"
        finally:
            with contextlib.suppress(Exception):
                _stdin(proc).close()
            # Drain stdout/stderr while reaping — a child that flooded its PIPE
            # would otherwise deadlock proc.wait(). See _reap().
            await _reap(proc, timeout=TIMEOUT_RESOURCE_LIST)


# ---------------------------------------------------------------------------
# Persistent Stdio Transport
# ---------------------------------------------------------------------------


class PersistentStdioTransport(BaseTransport):
    """Execute tool calls on a long-lived stdio subprocess.

    The process is shared across calls via _process_pool, keyed by install_cmd.
    stderr is inherited from parent by default. With capture_stderr it still goes
    there, and stderr_note() can say what the server wrote last.
    Each pool entry has an asyncio.Lock to serialize concurrent calls.
    """

    def __init__(
        self,
        install_cmd: list,
        inherit_stderr: bool = True,
        probe_env: dict | None = None,
        extra_env: dict | None = None,
        capture_stderr: bool = False,
    ):
        self.install_cmd = install_cmd
        self.inherit_stderr = inherit_stderr
        self.capture_stderr = capture_stderr and inherit_stderr
        self._stderr_tail: StderrTail | None = None
        # When probe_env is set, the subprocess starts with that env instead
        # of inheriting the host's. Pool key is suffixed so probe processes
        # never satisfy production tool calls (which expect full host env).
        self.probe_env = probe_env
        # extra_env: values layered over the host env for this process only.
        # Used to keep secrets off argv (docker `-e NAME` reads them from here).
        # The pool key carries a digest, never the values, so two accounts get
        # two processes without the key (shown by status()) leaking either.
        self.extra_env = dict(extra_env) if extra_env else None
        suffix = "#probe" if probe_env is not None else ""
        if self.extra_env:
            digest = hashlib.sha256(
                json.dumps(self.extra_env, sort_keys=True).encode()
            ).hexdigest()[:12]
            suffix += f"#env:{digest}"
        self._pool_key = json.dumps(install_cmd, sort_keys=True) + suffix

    def _spawn_env(self) -> dict | None:
        """None = inherit the host env (default)."""
        if self.probe_env is not None:
            return self.probe_env
        if self.extra_env:
            return {**os.environ, **self.extra_env}
        return None

    @staticmethod
    def _frame(msg: dict) -> bytes:
        return json.dumps(msg).encode() + b"\n"

    async def _start_process(self) -> _PoolEntry:
        """Spawn subprocess, run MCP handshake, store in pool. Returns entry."""
        try:
            _validate_install_cmd(self.install_cmd)
        except ValueError as e:
            raise RuntimeError(str(e)) from e
        # Not inherited → discarded. A PIPE nobody reads fills up and blocks the
        # server mid-write; StderrTail reads its own until the server is gone.
        stderr = None if self.inherit_stderr else asyncio.subprocess.DEVNULL
        self._stderr_tail = StderrTail() if self.capture_stderr else None
        if self._stderr_tail:
            stderr = self._stderr_tail.write_fd
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.install_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                limit=STDIO_BUFFER_LIMIT,
                env=self._spawn_env(),
                **_SUBPROC_SPAWN_KWARGS,
            )
        except FileNotFoundError:
            raise RuntimeError(f"Cannot find '{self.install_cmd[0]}'. Is it installed?") from None
        except Exception as e:
            raise RuntimeError(f"Failed to start {self.install_cmd[0]}: {e}") from e
        finally:
            if self._stderr_tail:
                self._stderr_tail.close_write_end()

        entry = _PoolEntry(
            proc=proc,
            install_cmd=self.install_cmd,
            started_at=time.monotonic(),
            # Every respawn (.env change, mid-call death) keeps the connect()
            # name, so reload()/release() still find the process by it.
            name=session["connections"].get(self._pool_key, {}).get("name", ""),
        )

        # MCP initialize handshake. Any way out other than success (no reply,
        # error reply, broken pipe, a caller's wait_for timeout cancelling us)
        # kills the child, or it would run on with nothing tracking it.
        try:
            _stdin(proc).write(self._frame(_initialize_request()))
            await _stdin(proc).drain()

            init_resp = await StdioTransport._read_response(
                proc.stdout, expected_id=1, timeout=TIMEOUT_STDIO_INIT, writer=_stdin(proc)
            )
            if init_resp is None:
                raise RuntimeError(f"No initialize response from {self.install_cmd[0]}")
            if "error" in init_resp:
                raise RuntimeError(f"Initialize error: {init_resp['error']}")

            _stdin(proc).write(self._frame(_initialized_notification()))
            await _stdin(proc).drain()
        except BaseException as e:
            _kill_process_tree(proc)
            if isinstance(e, (BrokenPipeError, ConnectionResetError)):
                raise RuntimeError(f"{self.install_cmd[0]} exited during the MCP handshake") from e
            raise

        entry.dotenv_revision = _creds._dotenv_revision
        _process_pool[self._pool_key] = entry
        return entry

    async def stderr_note(self) -> str:
        """After a failed start: the last lines the server wrote to stderr, or ''."""
        lines = await self._stderr_tail.excerpt() if self._stderr_tail else ""
        return f"\n\nLast lines of the server's stderr:\n{lines}" if lines else ""

    async def _get_or_start(self) -> _PoolEntry:
        """Return existing live pool entry or start a new one.

        Evicts entries that are dead, idle too long, or spawned before a .env
        change — so new credentials are always picked up on the next call.
        """
        _evict_stale_pool_entries()
        lock = _start_locks.setdefault(self._pool_key, asyncio.Lock())
        async with lock:
            entry = _process_pool.get(self._pool_key)
            if entry is not None and entry.is_alive():
                if entry.dotenv_revision == _creds._dotenv_revision or entry.lock.locked():
                    # Current, or busy: a call in flight is never killed for a
                    # .env change. The respawn happens on a later, idle call.
                    return entry
                # .env changed since this process was spawned — kill and respawn
                _kill_process_tree(entry.proc)
                _process_pool.pop(self._pool_key, None)
            return await self._start_process()

    async def _send_request(self, method: str, params: dict, timeout: float) -> dict:
        """Send a JSON-RPC request on the persistent process and return the result dict ({} on error)."""
        entry = await self._get_or_start()
        async with entry.lock:
            msg_id = entry.next_id
            entry.next_id += 1
            _stdin(entry.proc).write(
                self._frame({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
            )
            await _stdin(entry.proc).drain()
            resp = await _read_stdio_response(
                entry.proc.stdout, expected_id=msg_id, timeout=timeout, writer=_stdin(entry.proc)
            )
            if not resp or "error" in resp:
                return {}
            return resp.get("result") or {}

    async def list_tools(self) -> list[dict]:
        """Ask live process for its tool list via tools/list, following cursors."""

        async def page(params: dict) -> dict:
            return await self._send_request("tools/list", params, TIMEOUT_STDIO_TOOL)

        return await _paginate_list(page, "tools")

    async def list_resources(self) -> list[dict]:
        """Ask live process for its resource list via resources/list."""
        result = await self._send_request("resources/list", {}, 10.0)
        return result.get("resources", [])

    async def read_resource(self, uri: str) -> str:
        """Read a single resource by URI via resources/read."""
        result = await self._send_request("resources/read", {"uri": uri}, 10.0)
        # Resource content items use mimeType, not type — extract any text field present
        return "\n".join(c["text"] for c in result.get("contents", []) if "text" in c)

    async def list_prompts(self) -> list[dict]:
        """Ask live process for its prompt list via prompts/list."""
        result = await self._send_request("prompts/list", {}, TIMEOUT_PROMPT_LIST)
        return result.get("prompts", [])

    async def get_prompt(self, name: str, arguments: dict) -> list[dict]:
        """Fetch a rendered prompt by name via prompts/get."""
        result = await self._send_request(
            "prompts/get", {"name": name, "arguments": arguments}, TIMEOUT_PROMPT_LIST
        )
        return result.get("messages", [])

    async def execute(self, tool: str, args: dict, config: dict) -> str:
        return _as_text(await self.call_tool(tool, args, config))

    async def call_tool(self, tool: str, args: dict, config: dict) -> dict | str:
        for attempt in range(2):  # one retry on mid-call process death
            # Each attempt takes the lock of the process it actually talks to.
            try:
                entry = await self._get_or_start()
            except RuntimeError as e:
                return str(e) if attempt == 0 else f"Reconnect failed: {e}"
            async with entry.lock:
                if not entry.is_alive():
                    # Died while we waited for the lock; nothing was sent.
                    _drop_pool_entry(self._pool_key, entry)
                    continue
                entry.last_used_at = time.monotonic()  # in use, so not idle

                msg_id = entry.next_id
                entry.next_id += 1

                try:
                    _stdin(entry.proc).write(
                        self._frame(
                            {
                                "jsonrpc": "2.0",
                                "id": msg_id,
                                "method": "tools/call",
                                "params": {"name": tool, "arguments": args},
                            }
                        )
                    )
                except (BrokenPipeError, ConnectionResetError, OSError):
                    # Process died mid-write — evict, and retry once
                    _kill_process_tree(entry.proc)
                    _drop_pool_entry(self._pool_key, entry)
                    if attempt == 0:
                        continue
                    return f"Failed to send to {self.install_cmd[0]} after reconnect"
                except Exception as e:
                    return f"Failed to send to {self.install_cmd[0]}: {e}"
                # write() only buffered the request; drain() is where it goes
                # out. A failure here may come after the server read it, so the
                # call is never sent again.
                try:
                    await _stdin(entry.proc).drain()
                except (BrokenPipeError, ConnectionResetError, OSError) as e:
                    _kill_process_tree(entry.proc)
                    _drop_pool_entry(self._pool_key, entry)
                    return _outcome_unknown_message(
                        tool,
                        self.install_cmd[0],
                        f"the pipe broke while sending ({type(e).__name__})",
                    )

                tool_resp = await StdioTransport._read_response(
                    entry.proc.stdout,
                    expected_id=msg_id,
                    timeout=TIMEOUT_STDIO_TOOL,
                    writer=_stdin(entry.proc),
                )
                if tool_resp is None:
                    if not entry.is_alive():
                        # Died after the request landed: the tool may have run,
                        # so don't send it again. The next call starts fresh.
                        _drop_pool_entry(self._pool_key, entry)
                        return _outcome_unknown_message(
                            tool, self.install_cmd[0], "the server process exited before replying"
                        )
                    return _outcome_unknown_message(tool, self.install_cmd[0], "no reply")
                if "error" in tool_resp:
                    err = tool_resp["error"]
                    return f"Tool error: {err.get('message', json.dumps(err))}"

                entry.call_count += 1
                entry.last_used_at = time.monotonic()
                result = tool_resp.get("result") or {}
                _record_call(tool, args, result)
                return result

        return (
            f"Failed to call '{tool}': the server process kept exiting before the request was sent"
        )


async def _ws_exchange(ws: Any, payload: dict, timeout: float) -> dict:
    """Send one JSON-RPC request over a WebSocket and return the response to it.

    Frames are read until the one whose id matches arrives. Notifications and
    responses to other ids are skipped; server-to-client requests are answered
    so the server never waits on us.
    """
    await ws.send(json.dumps(payload))
    request_id = payload["id"]

    async def _wait() -> dict:
        while True:
            raw = await ws.recv()
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            for msg in _json_messages(text):
                if _is_response(msg, request_id):
                    return msg
                if "method" in msg and "id" in msg:
                    await ws.send(json.dumps(_server_request_reply(msg)))

    return await asyncio.wait_for(_wait(), timeout)


class _WSInitError(RuntimeError):
    """The server rejected or garbled initialize; nothing else was sent."""


class WebSocketTransport(BaseTransport):
    """MCP over WebSocket (ws:// or wss://), one connection per operation.

    WebSocket is not one of the MCP specification's standard transports; it is
    a custom transport that some servers offer. Each message is one JSON-RPC
    object per text frame. Requires the 'websockets' package (`kitsune-mcp[ws]`).
    """

    def __init__(self, url: str):
        self.url = url

    @contextlib.asynccontextmanager
    async def _connect(self):
        """Open a connection and run the initialize handshake; yield a request function."""
        import websockets

        async with websockets.connect(self.url, open_timeout=TIMEOUT_STDIO_INIT) as ws:
            ids = itertools.count(1)
            init = await _ws_exchange(ws, _initialize_request(next(ids)), TIMEOUT_STDIO_INIT)
            if "error" in init:
                err = init["error"]
                raise _WSInitError(f"initialize failed: {err.get('message', err)}")
            if "protocolVersion" not in (init.get("result") or {}):
                raise _WSInitError("initialize reply has no protocolVersion")
            await ws.send(json.dumps(_initialized_notification()))

            async def request(method: str, params: dict, timeout: float) -> dict:
                payload = {"jsonrpc": "2.0", "id": next(ids), "method": method, "params": params}
                return await _ws_exchange(ws, payload, timeout)

            yield request

    async def execute(self, tool: str, args: dict, config: dict) -> str:
        return _as_text(await self.call_tool(tool, args, config))

    async def call_tool(self, tool: str, args: dict, config: dict) -> dict | str:
        try:
            import websockets  # noqa: F401
        except ImportError:
            return "WebSocket transport requires 'websockets': pip install 'kitsune-mcp[ws]'"

        sent = False
        try:
            async with self._connect() as request:
                sent = True
                msg = await request(
                    "tools/call", {"name": tool, "arguments": args}, TIMEOUT_HTTP_TOOL
                )
        except Exception as e:
            if sent:
                # The call went out; its effect is unknown, so don't suggest a blind retry.
                reason = "no reply in time" if isinstance(e, TimeoutError) else f"{e}"
                return _outcome_unknown_message(tool, self.url, reason)
            return f"WebSocket error ({self.url}): {e}"

        if "error" in msg:
            err = msg["error"]
            return f"Error {err.get('code', '')}: {err.get('message', str(err))}"

        result = msg.get("result") or {}
        _record_call(tool, args, result)
        return result

    async def list_tools(self, config: dict | None = None) -> list[dict]:
        """tools/list over WebSocket, following pagination cursors. [] on any failure."""
        try:
            async with self._connect() as request:

                async def page(params: dict) -> dict:
                    msg = await request("tools/list", params, TIMEOUT_HTTP_TOOL)
                    return msg.get("result") or {}

                return await _paginate_list(page, "tools")
        except Exception:
            return []


def _hardened_docker_flags(config: dict, tmpfs_exec: bool = False) -> list[str]:
    """Locked-down `docker run` flags shared by DockerTransport and sandbox_wrap_cmd().

    See DockerTransport's docstring for the profile rationale and the meaning
    of each config override (memory, pids_limit, writable, network, cap_add).

    tmpfs_exec: Docker's default --tmpfs options include noexec — right for
    DockerTransport's scratch space (the server ships in the image), fatal for
    the sandbox wrap, where npx/uvx must EXECUTE the package they download
    into /tmp (HOME and the package caches point there).
    """
    memory = str(config.get("memory") or DOCKER_DEFAULT_MEMORY)
    pids_limit = str(config.get("pids_limit") or DOCKER_DEFAULT_PIDS)
    flags = [
        "--label",
        "kitsune-mcp=1",
        "--memory",
        memory,
        "--pids-limit",
        pids_limit,
        "--security-opt",
        "no-new-privileges",
        "--cap-drop",
        "ALL",
    ]
    for cap in config.get("cap_add") or []:
        flags += ["--cap-add", str(cap)]
    # Read-only root filesystem unless the server explicitly needs to write.
    # Always give it a small writable tmpfs so well-behaved servers can scratch.
    # (tmpfs pages count against --memory, so the exec variant's size stays
    # within the default cap.)
    if not config.get("writable"):
        tmpfs = "/tmp:rw,exec,nosuid,size=512m" if tmpfs_exec else "/tmp"
        flags += ["--read-only", "--tmpfs", tmpfs]
    network = config.get("network")
    if network:
        flags += ["--network", str(network)]
    return flags


# launcher → (base image, cache env forced onto the tmpfs so the read-only
# rootfs doesn't break package download on first run)
_SANDBOX_LAUNCHERS = {
    "npx": (SANDBOX_NPM_IMAGE, {"HOME": "/tmp", "npm_config_cache": "/tmp/.npm"}),
    "uvx": (SANDBOX_PYPI_IMAGE, {"HOME": "/tmp", "UV_CACHE_DIR": "/tmp/.uv-cache"}),
}


def sandbox_wrap_cmd(
    cmd: list[str], env_names: list[str] | None = None, config: dict | None = None
) -> list[str]:
    """Wrap a local `npx`/`uvx` launch in the hardened `docker run` profile.

    The container gets no host filesystem, no capabilities, a read-only rootfs,
    and RAM/PID caps — the same profile DockerTransport applies to `docker:`
    images. Credential env vars are forwarded by NAME only (`-e KEY`): docker
    copies each value from its own (inherited) environment, so secrets never
    appear in the argv, `ps` output, or the process-pool key.

    Raises ValueError for launchers other than npx/uvx — arbitrary local
    commands have no known base image to run in.
    """
    if not cmd:
        raise ValueError("sandbox: empty command")
    launcher = cmd[0]
    if launcher not in _SANDBOX_LAUNCHERS:
        raise ValueError(
            f"sandbox supports npx/uvx commands only, got {launcher!r} — "
            f"run it unsandboxed or provide a docker: image instead"
        )
    image, cache_env = _SANDBOX_LAUNCHERS[launcher]
    config = config or {}
    wrapped = ["docker", "run", "--rm", "-i", *_hardened_docker_flags(config, tmpfs_exec=True)]
    for k, v in cache_env.items():
        wrapped += ["-e", f"{k}={v}"]
    for name in env_names or []:
        wrapped += ["-e", name]
    wrapped.append(str(config.get("image") or image))
    wrapped += cmd
    return wrapped


def _docker_overrides(config: dict) -> dict:
    """The hardening overrides a `docker:` call may apply.

    `config` reaches DockerTransport from call()/auto() arguments, i.e. from the
    agent. It may tighten the cage (network="none") but not loosen it: extra
    capabilities, a writable rootfs, another network or bigger limits need the
    user's own opt-in, KITSUNE_DOCKER_ALLOW_OVERRIDES=1.
    """
    if os.getenv("KITSUNE_DOCKER_ALLOW_OVERRIDES"):
        return config
    return {"network": "none"} if config.get("network") == "none" else {}


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class DockerTransport(BaseTransport):
    """Run an MCP server inside a Docker container via stdio, hardened by default.

    Every container runs with a locked-down profile so an untrusted image is
    contained even if it turns hostile:
    - ephemeral        (--rm auto-removes it on exit)
    - RAM-capped       (--memory, default 512m)
    - PID-capped       (--pids-limit, default 512 — blunts fork bombs)
    - no privilege esc (--security-opt no-new-privileges)
    - no capabilities  (--cap-drop ALL)
    - read-only rootfs (--read-only + --tmpfs /tmp for scratch space)
    - pooled through PersistentStdioTransport — shares the 10-process hard cap

    Networking stays on by default (most MCP servers need egress); pass
    config["network"]="none" to cut it. This is stronger than a bare `docker
    run`, but Docker is not a security boundary against a kernel exploit —
    treat it as defence-in-depth, not a guarantee.

    Config overrides (all optional). Only network="none" is honoured by
    default; the loosening ones need KITSUNE_DOCKER_ALLOW_OVERRIDES=1, because
    call() config comes from the agent (see _docker_overrides):
        memory:     RAM limit                (default "512m")
        pids_limit: max processes            (default 512)
        writable:   True → drop --read-only  (for servers that write to disk)
        network:    docker --network value   (e.g. "none")
        cap_add:    list of caps to re-add   (for servers that truly need one)
        env:        {name: value} — passed by name (`-e NAME`), never on argv

    Usage:
        call("docker:mcp/my-image:latest", "tool_name", {...})
        call("docker:my-image", "tool_name", {...}, config={"network": "none"})
    """

    def __init__(self, image: str):
        self.image = image

    def _build_cmd(self, config: dict) -> tuple[list[str], dict[str, str]]:
        """(argv, env). Env values never go on argv: `-e NAME` reads them from env.

        That env is also the *host docker client's* environment, so a name that
        steers the client (PATH picks the binary, DOCKER_HOST the daemon, HOME
        its credential helpers, LD_PRELOAD its loader) is refused, as is any
        name that is not a plain identifier. Raises ValueError (or
        ProtectedEnvVarError, a subclass) before anything is spawned.
        """
        cmd = ["docker", "run", "--rm", "-i", *_hardened_docker_flags(_docker_overrides(config))]
        env = {str(k): str(v) for k, v in (config.get("env") or {}).items()}
        for k in env:
            if not _ENV_NAME.fullmatch(k):
                raise ValueError(f"✗ Invalid env name {k!r} for docker: use letters, digits, _")
            if _creds.is_protected_env_var(k):
                raise _creds.ProtectedEnvVarError(k)
            cmd += ["-e", k]
        cmd.append(self.image)
        return cmd, env

    def _transport(self, config: dict) -> "PersistentStdioTransport | str":
        try:
            cmd, env = self._build_cmd(config)
        except _creds.ProtectedEnvVarError as e:
            return _creds.protected_env_message(str(e))
        except ValueError as e:
            return str(e)
        return PersistentStdioTransport(cmd, extra_env=env)

    async def execute(self, tool: str, args: dict, config: dict) -> str:
        t = self._transport(config)
        return t if isinstance(t, str) else await t.execute(tool, args, config)

    async def call_tool(self, tool: str, args: dict, config: dict) -> dict | str:
        t = self._transport(config)
        return t if isinstance(t, str) else await t.call_tool(tool, args, config)
