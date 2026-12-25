"""Finds phone numbers, emails, Aadhaar and PAN numbers, in English and Hindi text."""

import re
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any

import orjson

from . import spoken

# One character maps to one character, so match positions also hold in the original text.
# Dashes and invisible characters pasted into a number count as ordinary separators.
_FOLD = str.maketrans(
    "०१२३४५६७८९０１２３４５６７８９＋＠\u2010\u2011\u2012\u2013\u2014\u2212\u200b\u2060\ufeff",
    "0123456789" * 2 + "+@------   ",
)

_SEP = r"[\s\-.]?"
_EMAIL = re.compile(
    r"(?<![A-Z0-9._%+\-])[A-Z0-9._%+\-]+@[A-Z0-9\-]+(?:\.[A-Z0-9\-]+)*\.[A-Z]{2,}", re.I
)
_PAN = re.compile(r"(?<![A-Z0-9])[A-Z]{5}[0-9]{4}[A-Z](?![A-Z0-9])", re.I)
# An Indian mobile number: optional +91 or 0, then ten digits from 6-9, however they are grouped.
_MOBILE = re.compile(rf"(?<![\d+])(?:\(?(?:\+|00)?91\)?[\s\-.]*|0)?[6-9](?:{_SEP}\d){{9}}(?!\d)")
_INTERNATIONAL = re.compile(
    r"(?<![\d+])\+\d{1,3}[\s\-.]?(?:\(?\d{1,4}\)?[\s\-.]?){2,4}\d{2,4}(?!\d)"
)
_AADHAAR = re.compile(r"(?<!\d)\d{4}([\s\-.]?)\d{4}\1\d{4}(?!\d)")

_L = spoken.LETTER
# An address with Hindi letters in it, such as राजेश@उदाहरण.भारत.
_HINDI_EMAIL = re.compile(rf"(?<![{_L}.%+\-])[{_L}.%+\-]+@[{_L}\-]+(?:\.[{_L}\-]+)+")
# "rajesh dot k at gmail dot com", राजेश एट जीमेल डॉट कॉम. "At" is an ordinary word, so the ending
# has to be spelled out too: "order at tomato.com" is not an address.
_DOT = r"\s+(?:dot|डॉट|डाट)\s+"
_AT = r"(?:\s*@\s*|\s+(?:at(?:\s+the\s+rate)?|एट(?:\s+(?:द|दी)\s+रेट)?|ऐट(?:\s+(?:द|दी)\s+रेट)?)\s+)"
_ENDING = r"(?:com|co|in|org|net|gov|edu|कॉम|काम|कोम|को|इन|आईएन|ओआरजी|ऑर्ग|नेट|भारत)"
_SPOKEN_EMAIL = re.compile(
    rf"(?<![{_L}.+\-])[{_L}.+\-]+(?:(?:{_DOT}|\s+(?:underscore|अंडरस्कोर)\s+)[{_L}+\-]+){{0,5}}"
    rf"{_AT}[{_L}.\-]+(?:{_DOT}[{_L}\-]+){{0,3}}?(?:{_DOT}{_ENDING}(?![{_L}])){{1,2}}",
    re.I,
)
# Written with gaps, a PAN can look like ordinary words, so it needs its name in front.
_SPACED_PAN = re.compile(
    rf"(?:(?<![{_L}])[Pp][Aa][Nn]|पैन)(?![{_L}])[^\n\d]{{0,25}}?"
    r"(?<![A-Z0-9])(?P<value>(?:[A-Z][\s\-.]*){5}(?:[0-9][\s\-.]*){4}[A-Z])(?![A-Z0-9])"
)

_AT_SIGN = re.compile("@")
_SPOKEN_DOT = re.compile("dot|डॉट|डाट", re.I)
_DIGITS = re.compile(r"\d(?:.{0,8}?\d){3}", re.S)
# Kind, pattern, and a cheap check that must pass before the pattern is worth trying.
_PATTERNS = (
    ("EMAIL", _EMAIL, _AT_SIGN),
    ("EMAIL", _HINDI_EMAIL, _AT_SIGN),
    ("EMAIL", _SPOKEN_EMAIL, _SPOKEN_DOT),
    ("PAN", _PAN, _DIGITS),
    ("PAN", _SPACED_PAN, _DIGITS),
    ("PHONE", _MOBILE, _DIGITS),
    ("PHONE", _INTERNATIONAL, _DIGITS),
    ("AADHAAR", _AADHAAR, _DIGITS),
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
        plain = s.translate(_FOLD)
        for kind, pattern, hint in _PATTERNS:
            if not hint.search(plain):
                continue
            part = pattern.groupindex.get("value", 0)
            clean = self._replace(
                s,
                (
                    (*m.span(part), kind, m[part])
                    for m in pattern.finditer(plain)
                    if pattern is not _MOBILE or _looks_like_mobile(m[0])
                ),
            )
            if clean is not s:
                s, plain = clean, clean.translate(_FOLD)
        return self._replace(s, spoken.find(plain))

    def _replace(self, s: str, found: Iterable[tuple[int, int, str, str]]) -> str:
        out, last = [], 0
        for start, end, kind, raw in found:
            out += [s[last:start], self._placeholder(kind, raw)]
            last = end
        return "".join(out) + s[last:] if out else s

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
