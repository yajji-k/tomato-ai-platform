import asyncio
from uuid import UUID

import cache_pairs
import pytest
from support import sse_chunks

from tomato.common.db import create_pool
from tomato.common.redis import create_redis
from tomato.common.settings import get_settings
from tomato.gateway.cache import SemanticCache, prepare
from tomato.gateway.embeddings import Embedder
from tomato.gateway.meaning import essence, same_question
from tomato.gateway.teams import TeamStore

THRESHOLD = 0.87

SAME = cache_pairs.TUNING_SAME


@pytest.fixture(scope="module")
def embedder():
    e = Embedder.load(get_settings().embedding_dir)
    if not e:
        pytest.skip("run scripts/prepare_embedding_model.py first")
    return e


async def test_known_rewordings_match(embedder):
    close = [await embedder.similarity(a, b) >= THRESHOLD for a, b in SAME]
    assert sum(close) >= 12
    for a, b in SAME:
        assert same_question(a, b), (a, b)


@pytest.mark.parametrize("name", ["TUNING", "HELD_OUT", "FINAL"])
def test_near_misses_never_match(name):
    """Whatever the threshold, because teams can set it to 0."""
    for a, b in getattr(cache_pairs, f"{name}_DIFFERENT"):
        assert not same_question(a, b), (a, b)
        assert not same_question(b, a), (b, a)


@pytest.mark.parametrize(("name", "at_least"), [("HELD_OUT", 24), ("FINAL", 21)])
async def test_unseen_rewordings_still_hit(embedder, name, at_least):
    pairs = getattr(cache_pairs, f"{name}_SAME")
    hits = [same_question(a, b) and await embedder.similarity(a, b) >= THRESHOLD for a, b in pairs]
    assert sum(hits) >= at_least


def test_texts_without_meaning_or_too_long_match_nothing():
    assert not same_question("What is it?", "What is this?")
    assert not same_question("?", "?")
    assert essence("word " * 1000) == ()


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


async def test_a_near_miss_gets_its_own_answer(gateway, new_team):
    key = await new_team()
    await ask_until_stored(gateway, key, "Is chocolate safe for dogs?")
    r = await gateway.chat(key, "Is chocolate safe for cats?")
    assert r.headers["x-tomato-cache"] == "miss"
    assert "cats" in r.json()["choices"][0]["message"]["content"]


async def test_changing_a_route_leaves_its_old_answers_behind(gateway, control, admin_team):
    team_id, key = await admin_team()
    small, large = "alpha-small", "alpha-large"
    path = f"/api/admin/teams/{team_id}/routes"

    async def ask(model):
        r = await ask_until_stored(gateway, key, "How do I reset my password?", model=model)
        return r.headers["x-tomato-cache"]

    async def put(name, **route):
        assert (await control.put(f"{path}/{name}", json=route)).status_code == 200
        await asyncio.sleep(0.1)

    first = {"policy": "cheapest", "models": [small]}
    await put("help", **first)
    await put("other", **first)
    assert [await ask("help"), await ask("help"), await ask("other")] == ["miss", "hit", "miss"]
    await put("help", policy="cheapest", models=[large])
    assert [await ask("help"), await ask("help")] == ["miss", "hit"]
    await put("help", policy="best", models=[large])
    assert await ask("help") == "miss"
    assert await ask("other") == "hit"  # the team's other routes keep theirs
    await put("help", **first)
    assert await ask("help") == "hit"  # the same route as at first, so its answers fit again
    await control.delete(f"{path}/help")
    await asyncio.sleep(0.1)
    assert await ask("help") == "miss"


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
