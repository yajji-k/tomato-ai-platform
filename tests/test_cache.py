import asyncio
from uuid import UUID

import pytest
from support import sse_chunks

from tomato.common.db import create_pool
from tomato.common.redis import create_redis
from tomato.common.settings import get_settings
from tomato.gateway.cache import SemanticCache, prepare, safe_match
from tomato.gateway.embeddings import Embedder
from tomato.gateway.teams import TeamStore

THRESHOLD = 0.87

SAME = [
    ("How do I reset my password?", "What are the steps to reset my password?"),
    ("What is the capital of France?", "Tell me the capital of France"),
    ("What is the capital of France?", "What's France's capital city?"),
    ("What is a semantic cache?", "Explain what a semantic cache is"),
    ("How can I cancel my order?", "I want to cancel my order, how do I do that?"),
    ("Explain how photosynthesis works", "How does photosynthesis work?"),
    ("What is your refund policy?", "Can you explain the refund policy?"),
    ("Who wrote Hamlet?", "Who is the author of Hamlet?"),
]
DIFFERENT = [
    ("Convert 10 USD to INR", "Convert 100 USD to INR"),
    ("Convert USD to INR", "Convert INR to USD"),
    ("Can I cancel my order?", "Can I not cancel my order?"),
    ("When was Gandhi born?", "Where was Gandhi born?"),
    ("Sort a list in python ascending", "Sort a list in python descending"),
    ("Does Tomato deliver in Delhi?", "Does Tomato deliver in Mumbai?"),
    ("Did India beat Australia?", "Did Australia beat India?"),
    ("did india beat australia", "did australia beat india"),
    ("What is the capital of France?", "What is the capital of Germany?"),
    ("Refund for a damaged item", "Refund for a missing item"),
    ("Where is order TMT-1001?", "Where is order TMT-1002?"),
    ("Translate good morning to Hindi", "Translate good morning to Tamil"),
]


@pytest.fixture(scope="module")
def embedder():
    e = Embedder.load(get_settings().embedding_dir)
    if not e:
        pytest.skip("run scripts/prepare_embedding_model.py first")
    return e


async def test_rewordings_match_and_near_misses_do_not(embedder):
    for a, b in SAME:
        assert await embedder.similarity(a, b) >= THRESHOLD, (a, b)
        assert safe_match(a, b), (a, b)
    for a, b in DIFFERENT:
        served = await embedder.similarity(a, b) >= THRESHOLD and safe_match(a, b)
        assert not served, (a, b)


async def ask_until_stored(gateway, key, text, **body):
    first = await gateway.chat(key, text, **body)
    await asyncio.sleep(0.1)  # stored after the answer is sent
    return first


async def test_exact_and_semantic_hits_are_free(gateway, new_team):
    key = await new_team()
    first = await ask_until_stored(gateway, key, "How do I reset my password?")
    assert first.headers["x-tomato-cache"] == "miss"
    spent = (await gateway.usage(key))["spend_inr"]
    for text in ("How do I reset my password?", "What are the steps to reset my password?"):
        r = await gateway.chat(key, text)
        assert r.headers["x-tomato-cache"] == "hit"
        assert r.json()["choices"][0]["message"] == first.json()["choices"][0]["message"]
        t = await gateway.trace(r)
        assert t["cost_micro_inr"] == 0 and t["saved_micro_inr"] > 0
        assert t["cache_similarity"] >= THRESHOLD
    used = await gateway.usage(key)
    assert used["spend_inr"] == spent
    assert used["cache"] == {"hits": 2, "misses": 1, "hit_rate": 2 / 3}


async def test_a_stored_answer_can_be_streamed(gateway, new_team):
    key = await new_team()
    await ask_until_stored(gateway, key, "Who wrote Hamlet and other plays?")
    r = await gateway.chat(key, "Who wrote Hamlet and other plays?", stream=True)
    assert r.headers["x-tomato-cache"] == "hit"
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in sse_chunks(r))
    assert text == "echo: Who wrote Hamlet and other plays?"


async def test_teams_never_share_answers(gateway, new_team):
    question = "What is our internal discount code policy?"
    await ask_until_stored(gateway, await new_team(), question)
    assert (await gateway.chat(await new_team(), question)).headers["x-tomato-cache"] == "miss"


async def test_context_must_match(gateway, new_team):
    key = await new_team()
    question = "What is the refund window?"
    await ask_until_stored(gateway, key, question)
    system = [{"role": "system", "content": "Be brief"}, {"role": "user", "content": question}]
    assert (await gateway.chat(key, system)).headers["x-tomato-cache"] == "miss"
    for change in ({"model": "best"}, {"temperature": 0.9}, {"max_tokens": 50}):
        assert (await gateway.chat(key, question, **change)).headers["x-tomato-cache"] == "miss"


@pytest.mark.parametrize(
    ("text", "body"),
    [
        ("Call me on 9876543210 about refunds", {}),
        ("What is the weather today?", {}),
        ("Look up my order", {"tools": [{"type": "function", "function": {"name": "f"}}]}),
    ],
)
async def test_some_requests_are_never_cached(gateway, new_team, text, body):
    key = await new_team()
    for _ in range(2):
        r = await ask_until_stored(gateway, key, text, **body)
        assert r.headers["x-tomato-cache"] == "bypass"


async def test_ttl_threshold_flush_and_off(gateway, control, admin_team):
    a, b = "How do I reset my password?", "What are the steps to reset my password?"
    team_id, key = await admin_team(cache_ttl_s=1, cache_threshold=1)
    await ask_until_stored(gateway, key, a)
    assert (await gateway.chat(key, b)).headers["x-tomato-cache"] == "miss"
    assert (await gateway.chat(key, a)).headers["x-tomato-cache"] == "hit"
    await asyncio.sleep(1.1)
    assert (await gateway.chat(key, a)).headers["x-tomato-cache"] == "miss"

    team_id, key = await admin_team()
    await ask_until_stored(gateway, key, a)
    stats = (await control.get(f"/api/admin/teams/{team_id}/cache")).json()
    assert stats["entries"] == 1
    await control.post(f"/api/admin/teams/{team_id}/cache/flush")
    await asyncio.sleep(0.1)
    assert (await gateway.chat(key, a)).headers["x-tomato-cache"] == "miss"
    await control.patch(f"/api/admin/teams/{team_id}", json={"cache_enabled": False})
    await asyncio.sleep(0.1)
    assert (await gateway.chat(key, a)).headers["x-tomato-cache"] == "off"


@pytest.fixture
async def two_gateways(services, embedder):
    """The caches of two gateway processes, which share Postgres and Redis but not memory."""
    pool, clients = await create_pool(), [create_redis(), create_redis()]
    yield pool, [SemanticCache(client, pool, embedder) for client in clients]
    for client in clients:
        await client.aclose()
    await pool.close()


def looked_up(team, text):
    body = {"model": "auto", "messages": [{"role": "user", "content": text}]}
    return prepare(team, body, has_pii=False)


async def test_a_new_answer_reaches_the_other_gateway_at_once(two_gateways, new_team):
    pool, (a, b) = two_gateways
    team = await TeamStore(pool).by_key(await new_team())
    pairs = [SAME[0], SAME[4], SAME[5], SAME[6]]
    for number, (stored, reworded) in enumerate(pairs):  # b already holds the earlier ones
        await a.store(team, looked_up(team, stored), {"content": str(number)}, 7)
        lookup = looked_up(team, reworded)
        assert await b._find(team, lookup), reworded
    for number, (_, reworded) in enumerate(pairs):
        found = await b._find(team, looked_up(team, reworded))
        assert found["response"] == {"content": str(number)} and found["cost_micro_inr"] == 7


async def test_an_answer_deleted_everywhere_is_not_served_from_memory(two_gateways, new_team):
    pool, (a, _) = two_gateways
    team = await TeamStore(pool).by_key(await new_team())
    stored, reworded = SAME[0]
    lookup = looked_up(team, stored)
    await a.store(team, lookup, {"content": "x"}, 1)
    assert await a._find(team, looked_up(team, reworded))
    await a.redis.delete(lookup.exact_key)
    assert await a._find(team, looked_up(team, reworded))  # Postgres still has it
    await pool.execute("DELETE FROM semantic_cache WHERE team_id = $1", UUID(team.id))
    assert await a._find(team, looked_up(team, reworded)) is None


async def test_a_lookup_that_would_wait_too_long_is_a_miss_at_once(
    two_gateways, new_team, monkeypatch
):
    pool, (a, _) = two_gateways
    team = await TeamStore(pool).by_key(await new_team())
    stored, reworded = SAME[0]
    await a.store(team, looked_up(team, stored), {"content": "x"}, 1)
    monkeypatch.setattr(a.embedder, "queue_ms", lambda: 1000.0)
    lookup = looked_up(team, reworded)
    assert not await a.find(team, lookup)
    assert lookup.embedding is None
    exact = looked_up(team, stored)
    assert await a.find(team, exact) and exact.similarity == 1.0


async def test_a_failed_embedding_does_not_stop_the_next(embedder, monkeypatch):
    def fail(texts):
        raise ValueError("broken")

    with monkeypatch.context() as m:
        m.setattr(embedder, "_embed", fail)
        with pytest.raises(ValueError, match="broken"):
            await embedder.embed("one")
    many = await asyncio.gather(*(embedder.embed(f"question {i}") for i in range(20)))
    alone = await embedder.embed("question 7")
    assert all(v is not None for v in many) and float(many[7] @ alone) > 0.98
    assert embedder._submitted == embedder._finished
