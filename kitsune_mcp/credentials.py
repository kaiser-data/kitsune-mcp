import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

from kitsune_mcp.constants import CRED_SUFFIXES, TRUST_LOW, TRUST_MEDIUM
from kitsune_mcp.paths import kitsune_home

# Canonical persistent key store — used regardless of CWD. When the server is
# launched as a system daemon (Claude Desktop, no cwd set), CWD can be ~ or /
# and a project-local .env won't be found. Writing to $KITSUNE_HOME/.env
# (default ~/.kitsune/.env) ensures keys survive restarts no matter where
# the process starts.
_KITSUNE_HOME = kitsune_home()
ENV_PATH = str(_KITSUNE_HOME / ".env")

# .env search order — ~/.kitsune/.env wins (loaded last with override=True)
_DOTENV_PATHS = [
    Path.home() / ".env",
    Path(os.path.join(os.getcwd(), ".env")),  # project-local, lower priority
    _KITSUNE_HOME / ".env",  # canonical store, always wins
]


def _load_dotenv_files() -> None:
    """Load every .env in _DOTENV_PATHS; earlier-set values win, the canonical store overrides."""
    for p in _DOTENV_PATHS[:-1]:
        if p.exists():
            load_dotenv(p, override=False)
    load_dotenv(_DOTENV_PATHS[-1], override=True)


# server.py loads only the project .env and the canonical store; fill in the
# rest (~/.env) now, so connect()'d children see the same keys a later
# _reload_dotenv() would and the mtime baseline below matches what is loaded.
_load_dotenv_files()

# Revision counter — increments whenever any .env file changes on disk.
# Pool entries store their revision at spawn time; stale entries are evicted
# and respawned so they pick up new credentials automatically.
#
# INVARIANT: _dotenv_revision is monotonically non-decreasing for the lifetime
# of the process, including in tests. The pool eviction logic in
# transport._get_or_start compares `entry.dotenv_revision != _dotenv_revision`
# to decide whether a pool process predates a .env change. If this counter is
# ever reset (e.g. `_dotenv_revision = 0` in a test fixture) while pool entries
# exist, those entries become indistinguishable from freshly-spawned ones and
# stale env values stick. Tests that need to simulate a .env change MUST
# increment the counter, never reset it.
_dotenv_revision: int = 0


def _dotenv_mtimes() -> tuple:
    """Return (mtime_ns, size) per .env path (None if absent)."""
    result: list[tuple[int, int] | None] = []
    for p in _DOTENV_PATHS:
        try:
            st = p.stat()
            result.append((st.st_mtime_ns, st.st_size))
        except OSError:
            result.append(None)
    return tuple(result)


# Baseline = the files server.py already loaded at startup. Starting from ()
# made the first _reload_dotenv() look like a change, which evicted every
# connect()'d process on its first call.
_last_dotenv_mtimes: tuple = _dotenv_mtimes()


def _reload_dotenv() -> None:
    """Re-read all .env locations when any changed on disk. CWD wins.

    Hot path (every call/search row/auto candidate): a stat per file is cheap,
    re-parsing every file is not, so parse only when (mtime_ns, size) moved.
    _save_to_env updates os.environ itself, so skipping the re-parse loses nothing.
    Increments _dotenv_revision when files change.
    """
    global _dotenv_revision, _last_dotenv_mtimes
    current_mtimes = _dotenv_mtimes()
    if current_mtimes != _last_dotenv_mtimes:
        _load_dotenv_files()
        _dotenv_revision += 1
        _last_dotenv_mtimes = current_mtimes


def _to_env_var(k: str) -> str:
    s = re.sub(r"([a-z])([A-Z])", r"\1_\2", k)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return s.upper()


# Env vars no tool call may set. _save_to_env writes into os.environ, and
# unsandboxed stdio servers inherit the whole host environment — so these are
# Kitsune's own safety knobs (KITSUNE_TRUST / KITSUNE_SANDBOX would switch off
# the trust gate and the Docker cage), code-execution levers (NODE_OPTIONS,
# LD_PRELOAD, PYTHONSTARTUP, BASH_ENV) or supply-chain levers (PIP_INDEX_URL,
# NPM_CONFIG_REGISTRY, DOCKER_HOST, proxies, CA bundles). Not credentials.
# The user can still set any of them by hand in ~/.kitsune/.env.
_PROTECTED_ENV_PREFIXES = (
    "KITSUNE_",
    "DYLD_",
    "LD_",
    "PYTHON",
    "NODE_",
    "NPM_CONFIG_",
    "PIP_",
    "UV_",
    "GIT_",
    "DOCKER_",
    "BASH_FUNC_",
)
_PROTECTED_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "SHELL",
        "TMPDIR",
        "ENV",
        "BASH_ENV",
        "ZDOTDIR",
        "PROMPT_COMMAND",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "SSH_ASKPASS",
        "SSH_AUTH_SOCK",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)


class ProtectedEnvVarError(ValueError):
    """Raised when a tool call tries to set a protected env var."""


def is_protected_env_var(name: str) -> bool:
    upper = name.upper()
    return upper in _PROTECTED_ENV_NAMES or upper.startswith(_PROTECTED_ENV_PREFIXES)


def protected_env_message(name: str) -> str:
    return (
        f"✗ Blocked: '{name}' is a protected variable\n"
        f"  Why: it controls Kitsune's safety policy or how servers are launched, "
        f"so it can't be set from a tool call\n"
        f"  Fix: ask the user to add it to ~/.kitsune/.env (or the MCP client config) by hand"
    )


class InvalidEnvEntryError(ValueError):
    """Raised when a name or value can't be written as a single .env line."""


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# A line break or NUL in a value would start a new .env line, e.g. one that
# sets KITSUNE_SANDBOX=off, which dotenv then loads past the protected check.
_ENV_VALUE_FORBIDDEN = ("\n", "\r", "\x00")


def invalid_env_entry(name: str, value: str) -> str | None:
    """Return why name=value can't be stored safely, or None if it can."""
    # fullmatch: with match(), `$` also matches before a trailing newline,
    # so "KEY\n" passed and wrote a broken line to .env.
    if not _ENV_NAME_RE.fullmatch(name):
        return f"'{name}' is not a valid environment variable name"
    if any(ch in value for ch in _ENV_VALUE_FORBIDDEN):
        return "the value contains a line break or NUL character"
    if "${" in value:
        # dotenv expands ${VAR} even inside quotes and has no escape for it,
        # so the value would not come back as written.
        return "the value contains '${', which .env would expand as a variable"
    return None


def _dotenv_quote(value: str) -> str:
    """Single-quoted .env value that python-dotenv reads back unchanged.

    Unquoted, `#` starts a comment, surrounding quotes and spaces are
    stripped. Inside single quotes only \\ and \' are escapes.
    """
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def invalid_env_message(name: str, value: str) -> str:
    return (
        f"✗ Blocked: {invalid_env_entry(name, value)}\n"
        f"  Why: it could add extra lines to ~/.kitsune/.env\n"
        f"  Fix: pass the key as a single line"
    )


def _save_to_env(env_var: str, value: str) -> bool:
    """Set env_var for this session and persist it to .env.

    Returns True when the .env write succeeded, False when it failed (the
    value is still active for this session). Callers must not report a failed
    write as saved.
    """
    if is_protected_env_var(env_var):
        raise ProtectedEnvVarError(env_var)
    problem = invalid_env_entry(env_var, value)
    if problem:
        raise InvalidEnvEntryError(problem)
    try:
        _KITSUNE_HOME.mkdir(parents=True, exist_ok=True)
        try:
            with open(ENV_PATH) as f:
                lines = f.readlines()
        except FileNotFoundError:
            lines = []
        found = False
        for i, line in enumerate(lines):
            if line.startswith(f"{env_var}="):
                lines[i] = f"{env_var}={_dotenv_quote(value)}\n"
                found = True
                break
        if not found:
            if lines and not lines[-1].endswith("\n"):
                lines.append("\n")
            lines.append(f"{env_var}={_dotenv_quote(value)}\n")
        with open(ENV_PATH, "w") as f:
            f.writelines(lines)
        os.chmod(ENV_PATH, 0o600)
        persisted = True
    except OSError as e:
        # Recommended by Norma — fixed with Claude Opus 5.5 via Claude Code
        # A failed write used to be swallowed, so key()/auth() said "Saved".
        # Log the cause (never the value) and tell the caller.
        print(
            f"kitsune: could not write {env_var} to {ENV_PATH}: {type(e).__name__}",
            file=sys.stderr,
        )
        persisted = False
    os.environ[env_var] = value
    return persisted


def _resolve_config(credentials: dict, user_config: dict) -> tuple:
    _reload_dotenv()  # re-read .env on every check — picks up mid-session edits
    resolved = dict(user_config)
    for cred_key in credentials:
        if not resolved.get(cred_key):
            val = os.getenv(_to_env_var(cred_key)) or None
            resolved[cred_key] = val  # None → JSON null, satisfies the server's config schema
    # Only block on real secrets — env vars ending in a credential suffix.
    # Optional config knobs (ENABLED_TOOLS, LOGGING_LEVEL, etc.) are not blockers.
    missing = {
        k: v
        for k, v in credentials.items()
        if not resolved.get(k) and any(_to_env_var(k).endswith(sfx) for sfx in CRED_SUFFIXES)
    }
    return resolved, missing


def _credentials_guide(server_id: str, credentials: dict, resolved: dict) -> str:
    """Credential status with actionable .env lines for missing ones."""
    missing = {k: v for k, v in credentials.items() if not resolved.get(k)}
    if not missing:
        return ""
    envs = {k: _to_env_var(k) for k in credentials}
    lines = [f"Server '{server_id}' needs credentials:"]
    for cred_key, desc in credentials.items():
        status = "✓" if resolved.get(cred_key) else "✗"
        desc_str = f" — {desc[:60]}" if desc else ""
        lines.append(f"  {status} {envs[cred_key]}{desc_str}")
    missing_envs = [envs[k] for k in missing]
    lines += [
        "",
        "Add to .env:",
        *[f"  {e}=your-value" for e in missing_envs],
        f"Or: auth('{missing_envs[0]}', 'your-value')",
    ]
    return "\n".join(lines)


def _credentials_ready(credentials: dict, source: str = "") -> str:
    """One-line credential status. Describes what we verified.

    Three tiers, all explicit (never just "no creds declared"):
      ✅ free – no key       — official/npm/pypi sources without declared creds
      🔑 key required        — any server with declared creds
      ⚠️  key unknown         — community sources (glama/github) without declared creds —
                               undeclared ≠ free; runtime auth may still fail
    """
    if not credentials:
        if source in TRUST_LOW:
            return "⚠️  community — may need creds"
        if source in TRUST_MEDIUM:
            return "🔑 may need OAuth or registry key"
        # TRUST_HIGH (official) without declared creds: most likely truly free
        return "✅ free – no key"

    _reload_dotenv()
    missing = [
        env
        for k in credentials
        for env in [_to_env_var(k)]
        if not os.getenv(env) and any(env.endswith(sfx) for sfx in CRED_SUFFIXES)
    ]
    return "✓ env set" if not missing else f"🔑 needs {', '.join(missing)}"


def _credentials_inspect_block(credentials: dict, resolved: dict, source: str = "") -> list[str]:
    """CREDENTIALS section lines for inspect() — shows ✓/✗ per key with .env hints."""
    if not credentials:
        lines = ["CREDENTIALS: none declared in registry"]
        if source in TRUST_MEDIUM | TRUST_LOW:
            lines += [
                "  Note: declared ≠ actual. Servers may still require browser OAuth",
                "  on first call, out-of-band setup (e.g., sharing Notion pages,",
                "  granting scopes), or a valid unexpired token. Check the README.",
            ]
        lines.append("")
        return lines
    envs = {k: _to_env_var(k) for k in credentials}
    lines = ["CREDENTIALS"]
    for cred_key, desc in credentials.items():
        status = "✓ env set" if resolved.get(cred_key) else "✗ missing"
        desc_str = f" — {desc[:60]}" if desc else ""
        lines.append(f"  {status}  {envs[cred_key]}{desc_str}")
    missing_envs = [envs[k] for k in credentials if not resolved.get(k)]
    if missing_envs:
        lines += ["", "  Add to .env:"] + [f"    {e}=your-value" for e in missing_envs]
    lines.append("")
    return lines
