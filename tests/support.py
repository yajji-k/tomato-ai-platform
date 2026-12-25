"""Shared by test files. Kept out of conftest.py because tests/ops has its own."""

import httpx
import orjson

PORTS = {"mock": 19100, "gateway": 18000, "control": 18001}


def sse_chunks(response: httpx.Response) -> list[dict]:
    lines = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    return [orjson.loads(line) for line in lines[:-1]]
