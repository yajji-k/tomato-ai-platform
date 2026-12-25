"""The gateway's memory of keys and team settings, with a stand-in for Postgres."""

import asyncio

import pytest

from tomato.gateway import teams
from tomato.gateway.teams import Team, TeamStore


def team(name: str) -> Team:
    return Team("t1", "k1", name, 60, "best", "month", None, None, (), True, True, 0.9, 60, 0)


class Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(teams, "time", clock)
    return clock


@pytest.fixture
def store(monkeypatch):
    store = TeamStore(None)
    store.reads, store.answer, store.gate = 0, team("old"), asyncio.Event()
    store.gate.set()

    async def load(_):
        store.reads += 1
        answer = store.answer
        await store.gate.wait()
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(store, "_load", load)
    return store


async def test_a_burst_with_a_new_key_reads_it_once(store, clock):
    found = await asyncio.gather(*(store.by_key("k") for _ in range(50)))
    assert {t.name for t in found} == {"old"} and store.reads == 1


async def test_a_key_in_use_is_renewed_without_waiting(store, clock):
    await store.by_key("k")
    store.gate.clear()
    store.answer = team("new")
    clock.now += teams.RENEW_AGE_S + 1
    async with asyncio.timeout(1):  # answers while the read is still held up
        assert [(await store.by_key("k")).name for _ in range(3)] == ["old"] * 3
    store.gate.set()
    await asyncio.sleep(0.01)
    assert (await store.by_key("k")).name == "new" and store.reads == 2


async def test_old_settings_are_never_used_past_the_limit(store, clock):
    await store.by_key("k")
    store.answer = ConnectionError("Postgres is down")
    clock.now += teams.RENEW_AGE_S + 1
    assert await store.by_key("k")
    await asyncio.sleep(0.01)
    clock.now += teams.MAX_AGE_S
    with pytest.raises(ConnectionError):
        await store.by_key("k")
    store.answer = None  # the key was revoked
    assert await store.by_key("k") is None


async def test_a_change_during_a_read_is_not_overwritten_by_it(store, clock):
    store.gate.clear()
    before = asyncio.ensure_future(store.by_key("k"))
    await asyncio.sleep(0.01)
    store.answer = team("new")
    store.forget("t1")
    after = asyncio.ensure_future(store.by_key("k"))
    await asyncio.sleep(0.01)
    store.gate.set()
    assert (await before).name == "old" and (await after).name == "new"
    assert (await store.by_key("k")).name == "new"
