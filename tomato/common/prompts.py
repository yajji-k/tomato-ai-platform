"""Prompt templates: {{name}} placeholders in message content."""

import re
from typing import Any

_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class MissingVariables(ValueError):
    def __init__(self, names: list[str]):
        self.names = names
        super().__init__("missing prompt variables: " + ", ".join(names))


def find_variables(messages: list[dict]) -> list[str]:
    names: dict[str, None] = {}
    for message in messages:
        for name in _VAR.findall(message["content"]):
            names[name] = None
    return list(names)


def render(messages: list[dict], variables: dict[str, Any]) -> list[dict]:
    """Fills every placeholder in one pass, so a value holding {{x}} is never expanded again."""
    missing = [n for n in find_variables(messages) if n not in variables]
    if missing:
        raise MissingVariables(missing)
    return [
        {**m, "content": _VAR.sub(lambda found: str(variables[found[1]]), m["content"])}
        for m in messages
    ]
