"""Decides which requests take part in an experiment. In memory only, on the hot path."""

import hashlib
from dataclasses import dataclass, replace

from tomato.common.registry import Model, Registry

from .routing import Plan, estimate_tokens, fits, has_images
from .teams import Experiment, Team


@dataclass(frozen=True)
class Assignment:
    experiment: Experiment
    arm: str  # control or candidate

    @property
    def tags(self) -> dict[str, str]:
        return {"experiment": self.experiment.id, "arm": self.arm}

    @property
    def label(self) -> str:
        """Also part of the cache key, so one arm is never served the other arm's answer."""
        return f"{self.experiment.id}/{self.arm}"


def running(team: Team, kind: str, route: str) -> Experiment | None:
    """An experiment on this route wins over one on all traffic."""
    found = [e for e in team.experiments if e.kind == kind and e.route in (route, None)]
    return min(found, key=lambda e: e.route is None, default=None)


def share(experiment: Experiment, unit: str) -> float:
    """A fixed point from 0 to 100 for this unit. Raising the percentage keeps those already in."""
    digest = hashlib.blake2b(f"{experiment.id}:{unit}".encode(), digest_size=8).digest()
    return int.from_bytes(digest) / 2**64 * 100


def can_answer(registry: Registry, name: str, request: dict) -> Model | None:
    model = registry.find(name)
    prompt, _ = estimate_tokens(request)
    return model if model and fits(model, request, prompt, has_images(request)) else None


def assign(
    team: Team, plan: Plan, request: dict, unit: str, registry: Registry
) -> tuple[Plan, Assignment | None]:
    """Puts a request in one arm of the team's A/B test. A conversation stays in its arm."""
    if not team.experiments or plan.pinned:
        return plan, None
    experiment = running(team, "ab", plan.route)
    # A request the candidate can't take is left out of both arms, or they would not compare.
    candidate = experiment and can_answer(registry, experiment.candidate, request)
    if not candidate:
        return plan, None
    if share(experiment, unit) >= experiment.percent:
        return plan, Assignment(experiment, "control")
    models = [candidate] + [m for m in plan.models if m != candidate]
    return replace(plan, models=models), Assignment(experiment, "candidate")
