"""Reads phone and Aadhaar numbers written as words, the way speech-to-text and people type them.

Hindi speakers often say a number in pairs: अट्ठानवे सतहत्तर is 9877. So every Hindi number from
0 to 99 is here, with its common spellings, as well as single digits in English and Hinglish.
"""

import re
from collections.abc import Iterator

# Letters of a Hindi word. Python's \w leaves out the vowel signs, so \b and (?!\w) cut words short.
LETTER = r"\w\u0900-\u0963\u0970-\u097F"

_LATIN = {
    "zero": 0, "oh": 0, "shunya": 0, "shoonya": 0, "one": 1, "ek": 1, "two": 2, "do": 2,
    "three": 3, "teen": 3, "four": 4, "char": 4, "chaar": 4, "five": 5, "paanch": 5, "panch": 5,
    "six": 6, "chhe": 6, "chah": 6, "chhah": 6, "che": 6, "seven": 7, "saat": 7, "eight": 8,
    "aath": 8, "nine": 9, "nau": 9, "nou": 9,
}  # fmt: skip

# Line n holds the numbers from 10n on. "/" separates spellings of one number.
_HINDI_LINES = """
शून्य/जीरो एक/वन दो/टू तीन/थ्री चार/फोर पांच/फाइव/पाच छह/छः/छ:/छे/छै/सिक्स सात/सेवन आठ/एट नौ/नाइन
दस ग्यारह बारह तेरह चौदह पंद्रह/पन्द्रह सोलह सत्रह/सतरह अठारह/अट्ठारह उन्नीस
बीस इक्कीस बाईस/बाइस तेईस/तेइस चौबीस पच्चीस छब्बीस सत्ताईस/सत्ताइस अट्ठाईस/अठाईस/अट्ठाइस उनतीस/उन्तीस
तीस इकतीस/इकत्तीस बत्तीस तैंतीस/तेतीस चौंतीस पैंतीस छत्तीस सैंतीस अड़तीस उनतालीस/उन्तालीस
चालीस इकतालीस बयालीस तैंतालीस चौवालीस/चवालीस पैंतालीस छियालीस सैंतालीस अड़तालीस उनचास
पचास इक्यावन बावन तिरपन/तिरेपन चौवन पचपन छप्पन सत्तावन अट्ठावन/अठावन उनसठ
साठ इकसठ बासठ तिरसठ/तिरेसठ चौंसठ/चौसठ पैंसठ छियासठ सड़सठ अड़सठ उनहत्तर
सत्तर इकहत्तर बहत्तर तिहत्तर चौहत्तर पचहत्तर छिहत्तर सतहत्तर अठहत्तर उन्यासी/उनासी
अस्सी इक्यासी बयासी तिरासी चौरासी पचासी छियासी सत्तासी/सतासी अट्ठासी/अठासी नवासी
नब्बे इक्यानवे बानवे तिरानवे चौरानवे पचानवे/पंचानवे/पिचानवे छियानवे सत्तानवे/सतानवे अट्ठानवे/अठानवे निन्यानवे
"""

_REPEAT = {"double": 2, "triple": 3, "डबल": 2, "ट्रिपल": 3}
_NUKTA = "\u093c"
# Letters with a built-in dot, as one character each, to the same letter without it.
_PLAIN = dict(zip(range(0x0958, 0x0960), map(ord, "कखगजडढफय"), strict=True))
_PLAIN[ord("ँ")] = ord("ं")


def _key(word: str) -> str:
    """One spelling for words that differ only in dots, nasal marks or case."""
    return word.translate(_PLAIN).replace(_NUKTA, "").lower()


def _hindi() -> dict[str, str]:
    words = {}
    for tens, line in enumerate(_HINDI_LINES.strip().splitlines()):
        for ones, spellings in enumerate(line.split()):
            for word in spellings.split("/"):
                digits = str(ones) if tens == 0 else f"{tens}{ones}"
                words[_key(word)] = digits
                if word.endswith("नवे"):
                    words[_key(word[:-2] + "बे")] = digits
    return words


_WORDS = {w: str(d) for w, d in _LATIN.items()} | _hindi()
_REPEATS = {_key(w): n for w, n in _REPEAT.items()}


def _either_spelling(word: str) -> str:
    """A pattern for a word from _key that also matches it with dots and nasal marks."""
    out = ""
    for c in word:
        dotted = "".join(chr(k) for k, v in _PLAIN.items() if v == ord(c))
        out += f"[{c}{dotted}]" if dotted else c
        out += f"{_NUKTA}?" if dotted and c != "ं" else ""
    return out


def _run(words: list[str], repeats: list[str]) -> re.Pattern:
    """Three or more number words or short digit groups in a row."""
    some = "|".join(map(_either_spelling, sorted(words, key=len, reverse=True)))
    twice = "|".join(repeats)
    item = rf"(?:(?:(?:{twice})[ \-]+)?(?:{some}|[0-9])|[0-9]{{2,6}})(?![{LETTER}])"
    gap = r"[\s,\-.।]+"
    return re.compile(rf"(?<![{LETTER}])(?:{item}{gap}){{2,}}{item}", re.I)


_LATIN_RUN = _run(list(_LATIN), ["double", "triple"])
_ANY_RUN = _run(list(_WORDS), list(_REPEATS))
_TOKEN = re.compile(rf"[{LETTER}]+:?")
_AADHAAR_HINT = re.compile(r"आधार|aadha*r|adhar", re.I)


def _tokens(run: str) -> list[tuple[int, int, str, bool]]:
    """(start, end, digits, is a word) for each number in the run."""
    out: list[tuple[int, int, str, bool]] = []
    repeat, start = 1, None
    for m in _TOKEN.finditer(run):
        word = _key(m[0])
        if word in _REPEATS:
            repeat, start = _REPEATS[word], m.start()
            continue
        digits = _WORDS.get(word) or _WORDS.get(word.rstrip(":"))
        begin = m.start() if start is None else start
        out.append((begin, m.end(), (digits or m[0]) * repeat, digits is not None or repeat > 1))
        repeat, start = 1, None
    return out


def _is_mobile(digits: str) -> bool:
    return re.fullmatch(r"(?:0|(?:00)?91)?[6-9]\d{9}", digits) is not None


def find(text: str) -> Iterator[tuple[int, int, str, str]]:
    """Yields (start, end, kind, digits) for each phone or Aadhaar number said in words."""
    for run in (_LATIN_RUN if text.isascii() else _ANY_RUN).finditer(text):
        tokens = _tokens(run[0])
        if not any(t[3] for t in tokens):
            continue  # Only digits: the ordinary patterns judge those.
        base = run.start()
        hinted = _AADHAAR_HINT.search(text, max(0, base - 40), base) is not None
        whole = "".join(t[2] for t in tokens)
        # Six pairs can be someone counting in tens, so a short run needs the word Aadhaar near it.
        if len(whole) == 12 and not _is_mobile(whole) and (hinted or len(tokens) >= 10):
            yield base, run.end(), "AADHAAR", whole
            continue
        found, i = False, 0
        while i < len(tokens):
            digits, best = "", None
            for j in range(i, len(tokens)):
                digits += tokens[j][2]
                if len(digits) > 14:
                    break
                if _is_mobile(digits) and any(t[3] for t in tokens[i : j + 1]):
                    best = j, digits
            if best:
                j, digits = best
                yield base + tokens[i][0], base + tokens[j][1], "PHONE", digits
                found, i = True, j
            i += 1
        if not found and sum(t[3] for t in tokens) >= 10:
            yield base, run.end(), "PHONE", whole
