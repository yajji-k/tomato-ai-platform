"""Finds phone numbers, emails, Aadhaar and PAN numbers, in English and Hindi text."""

import re
from collections import Counter
from collections.abc import Callable
from typing import Any

import orjson

# One character maps to one character, so match positions also hold in the original text.
_DIGITS = str.maketrans("०१२३४५६७८९０１２３４５６７８９", "0123456789" * 2)

_SEP = r"[\s\-.]?"
_EMAIL = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9\-]+(?:\.[A-Z0-9\-]+)*\.[A-Z]{2,}", re.I)
_PAN = re.compile(r"(?<![A-Z0-9])[A-Z]{5}[0-9]{4}[A-Z](?![A-Z0-9])", re.I)
# An Indian mobile number: optional +91 or 0, then ten digits from 6-9, however they are grouped.
_MOBILE = re.compile(rf"(?<![\d+])(?:\(?(?:\+|00)?91\)?[\s\-.]*|0)?[6-9](?:{_SEP}\d){{9}}(?!\d)")
_INTERNATIONAL = re.compile(
    r"(?<![\d+])\+\d{1,3}[\s\-.]?(?:\(?\d{1,4}\)?[\s\-.]?){2,4}\d{2,4}(?!\d)"
)
_AADHAAR = re.compile(r"(?<!\d)\d{4}([\s\-.]?)\d{4}\1\d{4}(?!\d)")

_DIGIT_WORDS = (
    "zero|oh|one|two|three|four|five|six|seven|eight|nine|"
    "शून्य|जीरो|ज़ीरो|एक|दो|तीन|चार|पांच|पाँच|छह|छः|छे|सात|आठ|नौ|"
    "shunya|ek|do|teen|char|chaar|paanch|panch|chhe|chah|saat|aath|nau"
)
# A phone or Aadhaar number spelled out: ten or more digit words in a row.
_SPOKEN = re.compile(
    rf"(?<!\w)(?:(?:double |triple )?(?:{_DIGIT_WORDS})[\s,\-]+){{9,}}(?:{_DIGIT_WORDS})(?!\w)",
    re.I,
)

_PATTERNS = (
    ("EMAIL", _EMAIL),
    ("PAN", _PAN),
    ("PHONE", _MOBILE),
    ("PHONE", _INTERNATIONAL),
    ("AADHAAR", _AADHAAR),
    ("PHONE", _SPOKEN),
)


def _looks_like_mobile(raw: str) -> bool:
    """Twelve digits grouped 4-4-4 are an Aadhaar number even when they start with 91."""
    return not re.fullmatch(r"\d{4}([\s\-.])\d{4}\1\d{4}", raw)


class Redactor:
    """Replaces PII with numbered placeholders. The same value gets the same placeholder within
    one request, so the model can still tell two phone numbers apart."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self._seen: dict[tuple[str, str], str] = {}

    @property
    def found(self) -> dict[str, int]:
        return {k.lower(): v for k, v in self.counts.items()}

    def _placeholder(self, kind: str, raw: str) -> str:
        value = re.sub(r"[\s\-.()]", "", raw).casefold() if kind != "EMAIL" else raw.casefold()
        if kind == "PHONE" and value[-10:].isdigit():
            value = value[-10:]
        if (kind, value) not in self._seen:
            self.counts[kind] += 1
            self._seen[kind, value] = f"[{kind}_{self.counts[kind]}]"
        return self._seen[kind, value]

    def text(self, s: str) -> str:
        if len(s) < 6:
            return s
        for kind, pattern in _PATTERNS:
            plain = s.translate(_DIGITS)
            out, last = [], 0
            for m in pattern.finditer(plain):
                if pattern is _MOBILE and not _looks_like_mobile(m[0]):
                    continue
                out += [s[last : m.start()], self._placeholder(kind, m[0])]
                last = m.end()
            if last:
                s = "".join(out) + s[last:]
        return s

    def value(self, v: Any) -> Any:
        """Redacts inside parsed JSON. A bare number that is PII becomes a string."""
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, bool):
            return v
        if isinstance(v, int) and abs(v) >= 10**9:
            clean = self.text(str(v))
            return v if clean == str(v) else clean
        if isinstance(v, list):
            return [self.value(x) for x in v]
        if isinstance(v, dict):
            return {self.text(k): self.value(x) for k, x in v.items()}
        return v

    def json_text(self, s: str) -> str:
        """For text that may hold JSON, such as tool arguments, which must stay valid JSON."""
        if s[:1] in "{[":
            try:
                parsed = orjson.loads(s)
            except orjson.JSONDecodeError:
                return self.text(s)
            clean = self.value(parsed)
            return s if clean == parsed else orjson.dumps(clean).decode()
        return self.text(s)

    def messages(self, messages: list[dict]) -> list[dict]:
        return [self._message(m) for m in messages]

    def _message(self, m: dict) -> dict:
        m = dict(m)
        content = m.get("content")
        clean: Callable[[str], str] = self.json_text if m.get("role") == "tool" else self.text
        if isinstance(content, str):
            m["content"] = clean(content)
        elif isinstance(content, list):
            m["content"] = [
                {**p, "text": clean(p["text"])}
                if isinstance(p, dict) and isinstance(p.get("text"), str)
                else p
                for p in content
            ]
        if m.get("tool_calls"):
            m["tool_calls"] = [
                {
                    **c,
                    "function": {
                        **c["function"],
                        "arguments": self.json_text(c["function"].get("arguments") or "{}"),
                    },
                }
                if isinstance(c, dict) and isinstance(c.get("function"), dict)
                else c
                for c in m["tool_calls"]
            ]
        return m


def redact(s: str) -> str:
    return Redactor().text(s)
