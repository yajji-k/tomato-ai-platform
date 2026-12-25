"""The gateway's memory of keys and team settings, with a stand-in for Postgres."""

import asyncio

import pytest

from tomato.common.settings import get_settings
from tomato.gateway import teams
from tomato.gateway.teams import Team, TeamStore, TeamsUnavailable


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


async def test_a_known_key_works_while_postgres_is_down(store, clock):
    await store.by_key("k")
    store.answer = ConnectionError("Postgres is down")
    clock.now += teams.MAX_AGE_S + 1
    assert (await store.by_key("k")).name == "old"
    with pytest.raises(TeamsUnavailable):
        await store.by_key("unknown")

    store.gate.clear()  # now it hangs: nobody waits, and it is not asked for every request
    reads = store.reads
    clock.now += teams.RETRY_S
    async with asyncio.timeout(0.5):
        assert [(await store.by_key("k")).name for _ in range(20)] == ["old"] * 20
    await asyncio.sleep(0.01)
    assert store.reads == reads + 1

    clock.now += get_settings().key_grace_s
    store.gate.set()
    with pytest.raises(TeamsUnavailable):
        await store.by_key("k")


async def test_a_hanging_postgres_is_not_waited_for_long(store, clock, monkeypatch):
    monkeypatch.setattr(teams, "RENEW_WAIT_S", 0.02)
    monkeypatch.setattr(teams, "READ_WAIT_S", 0.04)
    await store.by_key("k")
    store.gate.clear()
    clock.now += teams.MAX_AGE_S + 1
    async with asyncio.timeout(1):
        assert (await store.by_key("k")).name == "old"
        with pytest.raises(TeamsUnavailable):
            await store.by_key("unknown")
    store.gate.set()


async def test_settings_are_read_again_once_postgres_is_back(store, clock):
    await store.by_key("k")
    store.answer = ConnectionError("Postgres is down")
    clock.now += teams.MAX_AGE_S + 1
    await store.by_key("k")
    store.answer = None  # it is back, and the key was revoked
    clock.now += teams.RETRY_S
    await store.by_key("k")  # starts the read
    await asyncio.sleep(0.01)
    assert await store.by_key("k") is None


async def test_a_revoked_key_stops_at_once_when_only_this_gateway_is_cut_off(store, clock):
    await store.by_key("k")
    store.answer = ConnectionError("Postgres is out of reach")
    clock.now += teams.MAX_AGE_S + 1
    assert await store.by_key("k")
    store.forget("t1")  # the control plane's notice still arrives, through Redis
    with pytest.raises(TeamsUnavailable):
        await store.by_key("k")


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
