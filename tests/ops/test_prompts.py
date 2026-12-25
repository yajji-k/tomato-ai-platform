import asyncio
import json

from tomato.control.seed import seed

V1 = {"messages": [{"role": "system", "content": "Help {{customer}}"}]}


async def make(api, name="greet"):
    r = await api.post("/api/admin/prompts", json={"name": name, **V1})
    assert r.status_code == 201, r.text


async def test_promote_and_roll_back_without_a_deploy(api, team):
    await make(api)
    v2 = {
        "messages": [{"role": "user", "content": "Be kind to {{customer}}"}],
        "params": {"temperature": 0},
    }
    r = await api.post("/api/admin/prompts/greet/versions", json=v2)
    assert r.json()["version"] == 2

    async def live():
        return (await api.get("/api/prompts/greet", headers=team.headers)).json()

    assert (await live())["version"] == 1
    for version in (2, 2, 1):
        r = await api.post("/api/admin/prompts/greet/promote", json={"version": version})
        assert r.status_code == 200 and (await live())["version"] == version
    detail = (await api.get("/api/admin/prompts/greet")).json()
    moves = [(h["from_version"], h["to_version"]) for h in detail["history"]]
    assert moves == [(2, 1), (1, 2), (None, 1)]
    assert detail["versions"][0]["variables"] == ["customer"]


async def test_live_prompt_needs_a_team_key_and_renders(api, team):
    await make(api)
    assert (await api.get("/api/prompts/greet")).status_code == 401
    url = "/api/prompts/greet/render"
    r = await api.post(url, headers=team.headers, json={"variables": {"customer": "Asha"}})
    assert r.json()["messages"][0]["content"] == "Help Asha" and r.json()["label"] == "production"
    assert (await api.post(url, headers=team.headers, json={})).status_code == 422
    r = await api.get("/api/prompts/greet?label=staging", headers=team.headers)
    assert r.status_code == 404


async def test_refusals(api):
    await make(api)
    post = api.post
    assert (await post("/api/admin/prompts", json={"name": "greet", **V1})).status_code == 409
    assert (await post("/api/admin/prompts", json={"name": "Bad Name", **V1})).status_code == 422
    bad = {**V1, "params": {"stream": True}}
    assert (await post("/api/admin/prompts/greet/versions", json=bad)).status_code == 422
    for version in (9, 2**40):
        r = await post("/api/admin/prompts/greet/promote", json={"version": version})
        assert r.status_code == 404


async def test_parallel_versions_get_different_numbers(api):
    await make(api)
    replies = await asyncio.gather(
        *(api.post("/api/admin/prompts/greet/versions", json=V1) for _ in range(6))
    )
    assert sorted(r.json()["version"] for r in replies) == [2, 3, 4, 5, 6, 7]


async def test_seed_leaves_existing_prompts_alone(api, pool, tmp_path):
    item = {"name": "seeded", "production": 2, "versions": [
        {"version": 1, "variables": ["customer"], **V1}, {"version": 2, **V1}]}  # fmt: skip
    cases = {"name": "set", "prompt": "seeded", "cases": [
        {"name": "x", "variables": {"customer": "A"}, "expected": {"equals": "a"}}]}  # fmt: skip
    (tmp_path / "a.json").write_text(json.dumps([item]))
    (tmp_path / "b.json").write_text(json.dumps(cases))
    assert await seed(pool, tmp_path) == ["prompt seeded", "dataset set"]
    await api.post("/api/admin/prompts/seeded/promote", json={"version": 1})
    assert await seed(pool, tmp_path) == []
    detail = (await api.get("/api/admin/prompts/seeded")).json()
    assert detail["labels"][0]["version"] == 1
