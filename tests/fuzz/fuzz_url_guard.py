"""Fuzz target: the SSRF URL guard (`kitsune_mcp.utils._is_safe_url`).

Property: it never raises, and a URL it accepts is https with a non-empty,
non-localhost host whose literal-IP form (if any, legacy spellings included)
is a public address.

Run (Linux x86_64, atheris installed):
    python tests/fuzz/fuzz_url_guard.py -max_total_time=60
"""

import sys
from urllib.parse import urlparse


def check(data: bytes) -> None:
    from kitsune_mcp.utils import _is_public_ip, _is_safe_url, _literal_ip

    url = data.decode("utf-8", "replace")
    if not _is_safe_url(url):
        return
    p = urlparse(url)
    assert p.scheme == "https", url
    host = (p.hostname or "").rstrip(".").lower()
    assert host, url
    assert host != "localhost" and not host.endswith(".localhost"), url
    addr = _literal_ip(host)
    assert addr is None or _is_public_ip(addr), url


def main() -> None:
    import atheris

    with atheris.instrument_imports():
        import kitsune_mcp.utils  # noqa: F401
    atheris.Setup(sys.argv, check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
