"""Fuzz target: the JSON-RPC / SSE body parser (`kitsune_mcp.transport`).

Everything a remote MCP server sends goes through `_parse_rpc_body`.
Property: it never raises on any input, and what it returns is either None
or a JSON-RPC response object (no `method`, has `result` or `error`).

Run (Linux x86_64, atheris installed):
    python tests/fuzz/fuzz_rpc_parser.py -max_total_time=60
"""

import sys


def check(data: bytes) -> None:
    from kitsune_mcp.transport import _parse_rpc_body

    text = data.decode("utf-8", "replace")
    for request_id in (None, 1):
        msg = _parse_rpc_body(text, request_id)
        if msg is None:
            continue
        assert isinstance(msg, dict), msg
        assert "method" not in msg, msg
        assert "result" in msg or "error" in msg, msg
        assert request_id is None or msg.get("id") == request_id, msg


def main() -> None:
    import atheris

    with atheris.instrument_imports():
        import kitsune_mcp.transport  # noqa: F401
    atheris.Setup(sys.argv, check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
