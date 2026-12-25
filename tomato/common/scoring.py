"""Scores a model's answer against an eval case's `expected` object.

    {"equals": "refund"}               the whole answer, ignoring case and outer space
    {"contains": ["₹250", "sorry"]}    each phrase must appear, ignoring case
    {"not_contains": ["guarantee"]}    no phrase may appear
    {"json": {"decision": "approve"}}  the answer is a JSON object holding these values

Inside "json", nested objects must match exactly and lists may be in any order.

Keys combine. Each phrase and each JSON field is one check. The score is the share of checks
that pass, and the case passes when all of them do.
"""

import json
import re
from typing import Any

KINDS = ("equals", "contains", "not_contains", "json")
_FENCE = re.compile(r"^```(?:json)?\s*\n(.*?)\n?```$", re.DOTALL)


def validate_expected(expected: dict) -> None:
    unknown = set(expected) - set(KINDS)
    if unknown:
        raise ValueError(f"unknown check {sorted(unknown)[0]!r}; use {', '.join(KINDS)}")
    if "equals" in expected and not isinstance(expected["equals"], str | int | float):
        raise ValueError("equals must be text or a number")
    for kind in ("contains", "not_contains"):
        phrases = expected.get(kind, [])
        if not isinstance(phrases, list) or not all(isinstance(p, str) and p for p in phrases):
            raise ValueError(f"{kind} must be a list of non-empty strings")
    if not isinstance(expected.get("json", {}), dict):
        raise ValueError("json must be an object")
    if not any(expected.get(k) not in (None, [], {}) for k in KINDS):
        raise ValueError("expected needs at least one check")


def _same(actual: Any, wanted: Any) -> bool:
    if isinstance(actual, bool) or isinstance(wanted, bool):
        return actual is wanted
    if isinstance(actual, int | float) and isinstance(wanted, int | float):
        return abs(actual - wanted) < 1e-6
    if isinstance(actual, str) and isinstance(wanted, str):
        return actual.strip().casefold() == wanted.strip().casefold()
    if isinstance(actual, dict) and isinstance(wanted, dict):
        return actual.keys() == wanted.keys() and all(_same(actual[k], wanted[k]) for k in wanted)
    if isinstance(actual, list) and isinstance(wanted, list):
        left = list(actual)
        for item in wanted:
            match = next((i for i, other in enumerate(left) if _same(other, item)), None)
            if match is None:
                return False
            left.pop(match)
        return not left
    return actual == wanted


def _parse_object(output: str) -> dict | None:
    text = output.strip()
    if fenced := _FENCE.match(text):
        text = fenced[1]
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def score(output: str, expected: dict) -> tuple[float, bool, list[dict]]:
    """Returns the score from 0 to 1, whether the case passed, and each check."""
    checks = []

    def add(name: str, ok: bool, got: Any = None) -> None:
        checks.append({"check": name, "ok": ok} | ({} if ok or got is None else {"got": got}))

    low = output.casefold()
    if "equals" in expected:
        add(f"equals {expected['equals']}", _same(output.strip(), str(expected["equals"])))
    for phrase in expected.get("contains", []):
        add(f"contains {phrase}", phrase.casefold() in low)
    for phrase in expected.get("not_contains", []):
        add(f"does not contain {phrase}", phrase.casefold() not in low)
    if expected.get("json"):
        found = _parse_object(output)
        for key, wanted in expected["json"].items():
            shown = json.dumps(wanted, ensure_ascii=False)
            if found is None:
                add(f"{key} = {shown}", False, "not a JSON object")
            else:
                add(f"{key} = {shown}", _same(found.get(key), wanted), found.get(key, "missing"))
    good = sum(c["ok"] for c in checks)
    return good / len(checks), good == len(checks), checks
