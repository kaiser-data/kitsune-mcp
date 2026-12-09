"""Fuzz target: the .env writer (`kitsune_mcp.credentials`).

Property: if `invalid_env_entry(name, value)` accepts a pair, the line
`_save_to_env` writes for it (`NAME=<_dotenv_quote(value)>`) reads back through
python-dotenv as exactly {name: value} — the value survives unchanged and
cannot smuggle in a second variable (e.g. KITSUNE_SANDBOX=off).

Run (Linux x86_64, atheris installed):
    python tests/fuzz/fuzz_env_entry.py -max_total_time=60
"""

import io
import sys


def split(data: bytes) -> tuple[str, str]:
    """First byte = name length; the rest splits into name and value."""
    if not data:
        return "", ""
    n = data[0] % 32
    return (
        data[1 : 1 + n].decode("utf-8", "replace"),
        data[1 + n :].decode("utf-8", "replace"),
    )


def check(data: bytes) -> None:
    from dotenv import dotenv_values

    from kitsune_mcp.credentials import _dotenv_quote, invalid_env_entry

    name, value = split(data)
    if invalid_env_entry(name, value) is not None:
        return
    line = f"{name}={_dotenv_quote(value)}\n"
    parsed = dict(dotenv_values(stream=io.StringIO(line)))
    assert parsed == {name: value}, (line, parsed)


def main() -> None:
    import atheris

    with atheris.instrument_imports():
        import kitsune_mcp.credentials  # noqa: F401
    atheris.Setup(sys.argv, check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
