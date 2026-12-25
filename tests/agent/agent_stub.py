import json

from aiohttp import web


def call(name: str, **arguments) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


def say(text: str) -> dict:
    return {"role": "assistant", "content": text}


class StubGateway:
    """Stands in for the gateway over real HTTP. `script` holds the replies, in order: a message,
    or an (HTTP status, error code) pair."""

    def __init__(self):
        self.script: list = []
        self.requests: list[tuple[dict, dict]] = []
        self.prompt: dict | None = None  # what the prompt registry returns

    async def chat(self, request: web.Request) -> web.Response:
        self.requests.append((dict(request.headers), await request.json()))
        reply = self.script.pop(0)
        if isinstance(reply, tuple):
            status, code = reply
            return web.json_response({"error": {"message": "x", "code": code}}, status=status)
        return web.json_response(
            {"choices": [{"message": reply}], "usage": {"total_tokens": 42}},
            headers={"X-Tomato-Trace-Id": f"tr_{len(self.requests)}", "X-Tomato-Provider": "stub"},
        )

    async def registry(self, _: web.Request) -> web.Response:
        return web.json_response(self.prompt or {}, status=200 if self.prompt else 404)
