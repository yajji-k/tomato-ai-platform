"""A gateway that loses Postgres while it is running."""

import asyncio
import uuid
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
import pytest

from tomato.common.db import _setup
from tomato.common.settings import get_settings
from tomato.gateway import app as gateway_app
from tomato.gateway import teams


class Cable:
    """A TCP proxy in front of Postgres that can be pulled out."""

    def __init__(self, host: str, port: int):
        self.target = host, port
        self.connected = True
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _serve(self, reader, writer) -> None:
        if not self.connected:
            writer.close()
            return
        up_reader, up_writer = await asyncio.open_connection(*self.target)
        self._writers += [writer, up_writer]

        async def copy(source, sink) -> None:
            try:
                while data := await source.read(65536):
                    sink.write(data)
            except OSError:
                pass
            sink.close()

        await asyncio.gather(copy(reader, up_writer), copy(up_reader, writer))

    def pull(self) -> None:
        self.connected = False
        for writer in self._writers:
            writer.close()
        self._writers.clear()

    def plug_in(self) -> None:
        self.connected = True


@pytest.fixture
async def cable(services, monkeypatch):
    url = urlsplit(get_settings().database_url)
    cable = Cable(url.hostname, url.port or 5432)
    port = await cable.start()
    through = urlunsplit(url._replace(netloc=f"{url.username}:{url.password}@127.0.0.1:{port}"))

    async def create_pool(min_size=1):
        return await asyncpg.create_pool(through, min_size=min_size, max_size=10, init=_setup)

    monkeypatch.setattr(gateway_app, "create_pool", create_pool)
    monkeypatch.setattr(teams, "MAX_AGE_S", 0.2)
    monkeypatch.setattr(teams, "RENEW_AGE_S", 0.1)
    monkeypatch.setattr(teams, "RETRY_S", 0.1)
    yield cable
    cable.pull()
    cable.server.close()


@pytest.fixture
async def ask(cable, mock):
    app = gateway_app.app
    async with app.router.lifespan_context(app):
        # As a server would: the client sees the answer, not the exception behind it.
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:

            async def ask(key: str, text: str | None = None, path="/v1/chat/completions"):
                headers = {"Authorization": f"Bearer {key}"}
                if text is None:
                    return await client.get(path, headers=headers)
                body = {"model": "auto", "messages": [{"role": "user", "content": text}]}
                return await client.post(path, json=body, headers=headers)

            yield ask


async def test_known_keys_keep_working_without_postgres(ask, cable, new_team, admin_team, control):
    key, stranger = await new_team(rpm=6), await new_team()
    team_id, revoked = await admin_team()
    for k in (key, revoked):
        assert (await ask(k, "Hello there")).status_code == 200
    cable.pull()
    await asyncio.sleep(0.3)  # what is in memory is now too old to use without asking
    for text in ("Hello there", "How do I bake bread?", "What are the steps to bake bread?"):
        r = await ask(key, text)
        assert r.status_code == 200, r.text
    assert (await ask(key, path="/v1/models")).status_code == 200

    # Limits live in Redis, so they still hold.
    codes = [(await ask(key, f"more {i}")).status_code for i in range(3)]
    assert codes == [200, 200, 429]

    r = await ask(stranger, "Hello there")
    assert r.status_code == 503 and r.headers["retry-after"]
    error = r.json()["error"]
    assert error["code"] == "key_check_unavailable" and error["type"] == "server_error"
    assert set(error) == {"message", "type", "param", "code"}

    # The control plane still reaches Postgres here, and its notice comes through Redis.
    keys = (await control.get(f"/api/admin/teams/{team_id}/keys")).json()["keys"]
    assert (await ask(revoked, "Hello again")).status_code == 200
    await control.delete(f"/api/admin/keys/{keys[0]['id']}")
    await asyncio.sleep(0.1)
    assert (await ask(revoked, "Hello again")).status_code == 503

    cable.plug_in()
    await asyncio.sleep(0.2)
    assert (await ask(stranger, "Hello there")).status_code == 200
    assert (await ask(revoked, "Hello again")).status_code == 401


async def test_spend_from_an_outage_is_not_lost(ask, cable, admin_team, redis, db):
    """With the counters gone too, the budget can't be checked, but nothing is forgotten."""
    team_id, key = await admin_team(budget_inr=1, default_rpm=3)
    assert (await ask(key, "Hello there")).status_code == 200
    await db.execute(
        "INSERT INTO traces (trace_id, ts, team_id, route, requested_model, status, http_status, "
        "cost_micro_inr, latency_ms) VALUES ($1, now(), $2, 'default', 'auto', 'ok', 200, "
        "5000000, 1)",
        f"tr_{uuid.uuid4().hex}", uuid.UUID(team_id),
    )  # fmt: skip
    async for name in redis.scan_iter(f"budget:{team_id}:*"):
        await redis.delete(name)
    cable.pull()
    await asyncio.sleep(0.3)
    assert (await ask(key, "one")).status_code == 200
    assert not [k async for k in redis.scan_iter(f"budget:{team_id}:*")]
    assert (await ask(key, "two")).status_code == 200
    assert (await ask(key, "three")).json()["error"]["code"] == "rate_limit_exceeded"

    cable.plug_in()
    await asyncio.sleep(0.2)
    async for name in redis.scan_iter("rpm:*"):
        await redis.delete(name)
    await ask(key, "four")  # may be the one that finds Postgres back
    assert (await ask(key, "five")).json()["error"]["code"] == "budget_exceeded"


async def test_an_unexpected_error_has_openais_shape(ask, new_team, monkeypatch):
    key = await new_team()

    async def broken(*_):
        raise RuntimeError("a bug")

    monkeypatch.setattr(teams.TeamStore, "by_key", broken)
    for r in (await ask(key, "Hello"), await ask(key, path="/v1/models")):
        assert r.status_code == 500
        assert r.json()["error"]["code"] == "internal_error" and "a bug" not in r.text
