"""Keep the end of a server's stderr, so a failed start can say what went wrong."""

import asyncio
import contextlib
import os
import re
import threading

_KEEP_BYTES = 64 * 1024
# Node prints up to 19 lines from the error message to the end of its output.
_MAX_LINES = 20
_MAX_LINE_CHARS = 200
_JOIN_TIMEOUT = 1.0

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SECRET_ENV_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASS|_PAT)$", re.IGNORECASE)
_SECRET_ENV_MIN_CHARS = 8  # shorter values are words like "name", and match everywhere
_URL_LOGIN_RE = re.compile(r"(\w://)[^/\s]+@")
_BEARER_RE = re.compile(r"(\bBearer\s+)\S+", re.IGNORECASE)
_TOKEN_RE = re.compile(
    r"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|xox[a-z]-[\w-]{10,}"
    r"|AKIA[A-Z0-9]{16}|eyJ[\w-]{10,}\.[\w.-]+)"
)


def _redact(text: str) -> str:
    """Best effort: hide secrets Kitsune knows from its environment, and common token formats."""
    secrets = [
        (value, name)
        for name, value in os.environ.items()
        if len(value) >= _SECRET_ENV_MIN_CHARS and _SECRET_ENV_RE.search(name)
    ]
    for value, name in sorted(secrets, key=lambda s: len(s[0]), reverse=True):
        text = text.replace(value, f"[redacted {name}]")
    text = _URL_LOGIN_RE.sub(r"\1[redacted]@", text)
    text = _BEARER_RE.sub(r"\1[redacted]", text)
    return _TOKEN_RE.sub("[redacted]", text)


def excerpt(text: str) -> str:
    """The last non-blank lines of *text*, without colours and known secrets, capped in size."""
    text = _CONTROL_RE.sub("", _ANSI_RE.sub("", text.replace("\r", "\n")))
    # Redact before cutting: half a secret would no longer match.
    lines = [line.rstrip() for line in _redact(text).split("\n") if line.strip()]
    return "\n".join(
        line if len(line) <= _MAX_LINE_CHARS else line[:_MAX_LINE_CHARS] + "…"
        for line in lines[-_MAX_LINES:]
    )


class StderrTail:
    """A pipe for a child's stderr: passes everything on to ours and remembers the end.

    A thread reads it until EOF, so the child never blocks on a full pipe. It is not
    an asyncio task, because a client that doesn't read our stderr would then block
    the event loop, and with it every other server.
    """

    def __init__(self) -> None:
        self._kept = b""
        read_fd, self.write_fd = os.pipe()
        self._thread = threading.Thread(
            target=self._pump, args=(read_fd,), name="kitsune-stderr", daemon=True
        )
        self._thread.start()

    def close_write_end(self) -> None:
        """Call once the child has its copy (or failed to start), or EOF never comes."""
        os.close(self.write_fd)

    def _pump(self, read_fd: int) -> None:
        try:
            while chunk := os.read(read_fd, 65536):
                self._kept = (self._kept + chunk)[-_KEEP_BYTES:]
                with contextlib.suppress(OSError):  # our stderr is closed: keep draining
                    while chunk:
                        chunk = chunk[os.write(2, chunk) :]
        finally:
            os.close(read_fd)

    async def excerpt(self) -> str:
        """What a stopped child wrote last. Waits briefly for the thread to catch up."""
        await asyncio.to_thread(self._thread.join, _JOIN_TIMEOUT)
        kept = self._kept
        if len(kept) == _KEEP_BYTES:  # cut somewhere: the first line may be half a secret
            kept = kept.partition(b"\n")[2]
        return excerpt(kept.decode(errors="replace"))
