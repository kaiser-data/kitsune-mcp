"""Run the atheris fuzz targets' property checks under plain pytest.

atheris only ships Linux x86_64 wheels, so coverage-guided fuzzing runs in its
own CI workflow (.github/workflows/fuzz.yml). Here the same `check()` functions
run on a seed corpus plus seeded random inputs, so a broken property fails the
normal suite on every platform.
"""

import os
import random
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "fuzz"))

import fuzz_env_entry  # noqa: E402
import fuzz_rpc_parser  # noqa: E402
import fuzz_url_guard  # noqa: E402

_DEEP = b"[" * 100_000

SEEDS = {
    fuzz_url_guard: [
        b"https://example.com/x",
        b"https://127.1/",
        b"https://0x7f.0.0.1/",
        b"https://2130706433/",
        b"https://[::1]/",
        b"https://[::ffff:127.0.0.1]/",
        b"https://localhost./",
        b"https://a.localhost/",
        b"https://224.0.0.1/",
        b"http://example.com/",
        b"https://user@10.0.0.1:443/",
        b"https://%31%32%37.0.0.1/",
        b"https://[",
        b"",
    ],
    fuzz_env_entry: [
        b"\x07API_KEYsecret",
        b"\x07API_KEYa'b\\c#d e",
        b"\x07API_KEY'",
        b"\x07API_KEY\\",
        b"\x07API_KEYx\nKITSUNE_SANDBOX=off",
        b"\x07API_KEY${HOME}",
        b"\x07API_KEY$HOME",
        b"\x07API_KEY\x0bv\x0cw",
        b"\x07API_KEY\xe2\x80\xa8u",
        b"\x02A1 ",
        b"",
    ],
    fuzz_rpc_parser: [
        b'{"jsonrpc":"2.0","id":1,"result":{}}',
        b'[{"id":1,"method":"x"},{"id":1,"error":{}}]',
        b'data: {"id":1,"result":1}\n\n',
        b"event: message\ndata: [1,2\ndata: ]\n\n",
        b"data: null\n\n",
        _DEEP,
        b"data: " + _DEEP + b"\n\n",
        b"\xff\xfe",
        b"",
    ],
}

_RANDOM_CASES = 2000


def _random_inputs(seed: int):
    rng = random.Random(seed)
    alphabet = b"[]{}\":,\n\r\x00\\'$#=. /:@%[]0123456789abcxyzAPI_dataevent"
    for _ in range(_RANDOM_CASES):
        n = rng.randint(0, 80)
        if rng.random() < 0.5:
            yield bytes(rng.choice(alphabet) for _ in range(n))
        else:
            yield bytes(rng.getrandbits(8) for _ in range(n))


@pytest.mark.parametrize("target", list(SEEDS), ids=lambda m: m.__name__)
def test_seed_corpus(target):
    for data in SEEDS[target]:
        target.check(data)


@pytest.mark.parametrize("target", list(SEEDS), ids=lambda m: m.__name__)
def test_random_inputs(target):
    for data in _random_inputs(seed=1234):
        target.check(data)
