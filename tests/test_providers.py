"""Provider differences and model choice, without a network."""

from aiohttp import ClientSession, web

from tomato.common.registry import Model, Provider, Registry, parse_size, proxy_for
from tomato.gateway.providers import GEMINI_NO_SIGNATURE, build_body, read_usage
from tomato.gateway.routing import Router

ASK = [{"role": "user", "content": "hi"}]
CALL = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}


def provider(*params: str, **options) -> Provider:
    return Provider("p", "http://x/v1", None, frozenset(params), **options)


def test_max_completion_tokens_and_developer_role_are_translated():
    request = {"messages": [{"role": "developer", "content": "x"}], "max_completion_tokens": 9}
    body = build_body(provider("max_tokens"), Model("p", "m"), request, stream=True)
    assert body["max_tokens"] == 9 and "max_completion_tokens" not in body
    assert body["messages"][0]["role"] == "system"
    assert request["messages"][0]["role"] == "developer"  # the caller's request is untouched
    assert body["stream_options"] == {"include_usage": True}


def test_tool_choice_without_provider_support():
    tools = [{"type": "function", "function": {"name": n}} for n in ("a", "b")]
    request = {"messages": ASK, "tools": tools}
    ollama, model = provider("tools"), Model("p", "m")
    named = {"type": "function", "function": {"name": "b"}}
    body = build_body(ollama, model, {**request, "tool_choice": named}, False)
    assert [t["function"]["name"] for t in body["tools"]] == ["b"]
    assert "tool_choice" not in body
    assert "tools" not in build_body(ollama, model, {**request, "tool_choice": "none"}, False)


def test_thought_signatures_go_to_gemini_only():
    signed = {**CALL, "extra_content": {"google": {"thought_signature": "s"}}}
    history = [*ASK, {"role": "assistant", "tool_calls": [signed]}]
    gemini, other = provider(keep_extra_content=True), provider()
    model = Model("p", "m")

    def sent(p, messages):
        return build_body(p, model, {"messages": messages}, False)["messages"][1]["tool_calls"][0]

    assert sent(gemini, history) == signed
    assert sent(other, history) == CALL
    plain = [*ASK, {"role": "assistant", "content": "x", "extra_content": {"google": {}}}]
    body = build_body(other, model, {"messages": plain}, False)
    assert body["messages"][1] == {"role": "assistant", "content": "x"}
    unsigned = [*ASK, {"role": "assistant", "tool_calls": [CALL]}]
    assert sent(gemini, unsigned)["extra_content"] == GEMINI_NO_SIGNATURE


def test_schema_moves_to_the_prompt_when_it_cannot_be_combined_with_tools():
    fmt = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}}
    request = {"messages": ASK, "response_format": fmt, "tools": [{"type": "function"}]}
    p = provider("response_format", "tools", schema_with_tools=False)
    body = build_body(p, Model("p", "m"), request, False)
    assert "response_format" not in body and "JSON" in body["messages"][-1]["content"]


def test_hidden_thinking_tokens_are_billed_as_output():
    assert read_usage({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 40}) == (10, 30)
    assert read_usage({"prompt_tokens": 10, "completion_tokens": 5}) == (10, 5)
    assert read_usage({}) is None


def router(*models: Model) -> Router:
    p = provider()
    p.models = {m.name: m for m in models}
    return Router(Registry({"p": p}, 90), redis=None)


def names(models: list[Model]) -> list[str]:
    return [m.name for m in models]


def test_fastest_prefers_measured_latency_over_the_guess():
    r = router(Model("p", "a", ttft_ms=900), Model("p", "b", ttft_ms=100))
    request = {"messages": ASK}
    assert names(r.rank("fastest", r.registry.models, request)) == ["b", "a"]
    r.latency = {"p/a": 50, "p/b": 4000}
    assert names(r.rank("fastest", r.registry.models, request)) == ["a", "b"]


def test_models_that_cannot_serve_a_request_are_left_out():
    r = router(
        Model("p", "plain", tools=False, context=1000, input_usd=1),
        Model("p", "thinker", reasoning=True, input_usd=2),
        Model("p", "full", vision=True, input_usd=3),
    )
    ms = r.registry.models
    assert names(r.rank("cheapest", ms, {"messages": ASK})) == ["plain", "thinker", "full"]
    assert names(r.rank("cheapest", ms, {"messages": ASK, "tools": [{}]})) == ["thinker", "full"]
    long = [{"role": "user", "content": "x" * 8000}]
    assert "plain" not in names(r.rank("cheapest", ms, {"messages": long}))
    image = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]
    assert names(r.rank("cheapest", ms, {"messages": image})) == ["full"]
    # Thinking would use up a small max_tokens.
    short = {"messages": ASK, "max_tokens": 20}
    assert names(r.rank("cheapest", ms, short)) == ["plain", "full", "thinker"]


async def test_ollama_models_are_discovered(unused_tcp_port):
    async def tags(_):
        names = [("llama3.2:3b", "3.2B"), ("nomic-embed-text", "137M"), ("qwen3:8b", "8.2B")]
        return web.json_response(
            {"models": [{"name": n, "details": {"parameter_size": s}} for n, s in names]}
        )

    async def show(request):
        name = (await request.json())["model"]
        can = {
            "llama3.2:3b": ["completion", "tools"],
            "nomic-embed-text": ["embedding"],
            "qwen3:8b": ["completion", "tools", "thinking"],
        }
        return web.json_response({"capabilities": can[name]})

    app = web.Application()
    app.add_routes([web.get("/api/tags", tags), web.post("/api/show", show)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
    p = Provider(
        "ollama", f"http://127.0.0.1:{unused_tcp_port}/v1", None, frozenset(), discover="ollama"
    )
    registry = Registry({"ollama": p}, 90)
    async with ClientSession() as session:
        await registry.discover(session)
        assert list(p.models) == ["llama3.2:3b", "qwen3:8b"]
        assert p.models["qwen3:8b"].reasoning and not p.models["llama3.2:3b"].reasoning
        assert p.models["qwen3:8b"].quality > p.models["llama3.2:3b"].quality
        await runner.cleanup()
        await registry.discover(session)  # Ollama stopped: keep what we knew
        assert len(p.models) == 2


def test_parse_size():
    assert (parse_size("8.0B"), parse_size("500M"), parse_size("")) == (8.0, 0.5, 0.0)


def test_the_proxy_comes_from_the_environment(monkeypatch):
    for name in ("no_proxy", "NO_PROXY", "https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("https_proxy", "http://me:secret@proxy.test:3128")
    monkeypatch.setenv("no_proxy", "inside.test")
    proxy_for.cache_clear()
    try:
        used = proxy_for("https://outside.test/v1")
        assert str(used["proxy"]) == "http://proxy.test:3128"
        assert used["proxy_auth"].login == "me"
        assert proxy_for("https://inside.test/v1") == {}
        assert proxy_for("http://outside.test/v1") == {}
    finally:
        proxy_for.cache_clear()


def test_reasoning_effort_default_comes_from_the_provider():
    p = Provider("p", "", None, frozenset({"reasoning_effort"}), reasoning_effort="none")
    thinker, plain = Model("p", "a", reasoning=True), Model("p", "b")
    ask = {"messages": ASK}
    assert build_body(p, thinker, ask, False)["reasoning_effort"] == "none"
    asked = {**ask, "reasoning_effort": "high"}
    assert build_body(p, thinker, asked, False)["reasoning_effort"] == "high"
    assert "reasoning_effort" not in build_body(p, plain, asked, False)
