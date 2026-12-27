"""The reviewer login reads everything an admin can and changes nothing."""

import httpx
import pytest
from support import PORTS

from tomato.control.app import app
from tomato.control.deps import require_admin

READS = ["teams", "providers", "traces", "prompts", "evals/datasets", "evals/runs", "experiments",
         "metrics?range=24h"]  # fmt: skip


@pytest.fixture
async def reviewer(services):
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{PORTS['control']}/api/admin/",
        headers={"Authorization": "Bearer test-reviewer"},
        trust_env=False,
    ) as c:
        yield c


@pytest.mark.parametrize("path", READS)
async def test_reviewer_can_open_every_section(reviewer, path):
    assert (await reviewer.get(path)).status_code == 200


async def test_reviewer_can_change_nothing(reviewer, admin_team, control):
    team_id, _ = await admin_team(budget_inr=10)
    for method, path, body in [
        ("POST", "teams", {"name": "sneaky"}),
        ("PATCH", f"teams/{team_id}", {"budget_inr": 9999}),
        ("POST", f"teams/{team_id}/keys", {}),
        ("PUT", f"teams/{team_id}/routes/x", {"policy": "best"}),
        ("DELETE", f"teams/{team_id}", None),
    ]:
        reply = await reviewer.request(method, path, json=body)
        assert reply.status_code == 403, (method, path)
    team = (await control.get(f"/api/admin/teams/{team_id}")).json()
    assert team["budget_inr"] == 10


def _flat(routes):
    for r in routes:
        inner = getattr(r, "original_router", None)
        yield from _flat(inner.routes) if inner else [r]


def test_every_admin_endpoint_checks_the_login():
    admin = [r for r in _flat(app.routes) if getattr(r, "path", "").startswith("/api/admin")]
    assert len(admin) > 30
    for route in admin:
        assert require_admin in [d.call for d in route.dependant.dependencies], route.path


async def test_wrong_and_missing_tokens_are_refused(reviewer):
    for headers in ({"Authorization": "Bearer nope"}, {"Authorization": ""}):
        assert (await reviewer.get("teams", headers=headers)).status_code == 401
