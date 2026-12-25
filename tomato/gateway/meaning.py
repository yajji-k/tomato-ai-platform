"""Whether two questions ask for the same thing, word by word.

Embeddings say that two texts are about the same subject. They can't say that the answer is the
same: "Is chocolate safe for dogs?" and the same question about cats score 0.89, higher than many
real rewordings. No threshold separates the two.

So each text is reduced to the words that decide its answer, in order. Politeness, articles and
known synonyms are ironed out, and two texts match only if nothing else differs. An unknown word is
always a difference, so a rewording this doesn't know is a miss and costs one model call, instead
of someone getting the answer to another question.
"""

import re
from functools import lru_cache

MAX_CHARS = 2000  # longer texts match exactly or not at all


def _verb(gerund: str) -> str:
    """deleting -> delete, tracking -> track, resetting -> reset."""
    base = gerund[:-3]
    if len(base) > 2 and base[-1] == base[-2] and base[-1] not in "sz":
        return base[:-1]
    return base + "e" if re.search(r"(?:[aeu]t|[aiu]r|ak|as|[cgivuz])$", base) else base


_HOW_TO = r"(?:do|can|could) (?:i|we|one)|to"

# Applied in this order, to a lowercase text with single spaces.
_REWRITE = [
    (re.compile(pattern), replacement)
    for pattern, replacement in [
        (r"\b(can|won|shan)'?t\b", r"\1 not"),
        (
            r"\b(is|are|was|were|do|does|did|has|have|had|could|would|should|must|need)n'?t\b",
            r"\1 not",
        ),
        (r"\bcannot\b", "can not"),
        (r"\b(what|who|where|when|how|why|that|it|there|here)'s\b", r"\1 is"),
        (r"\bwhats\b", "what is"),
        (r"\bi'm\b", "i am"),
        (r"\b(\w+)'re\b", r"\1 are"),
        (r"\b(\w+)'ll\b", r"\1 will"),
        (r"\b(\w+)'ve\b", r"\1 have"),
        (r"\b(\w+)'d\b", r"\1 would"),
        # Greetings and thanks.
        (r"^(?:(?:hi|hello|hey)(?: there)?[,.!] ?)+", ""),
        (r"^please,? |,? please(?=[.!?]*$)", ""),
        (r"[,.!?]? (?:thanks|thank you)(?=[.!]*$)", ""),
        # Ways to ask for an answer that say nothing about it.
        (
            r"^(?:can|could|would|will) you (?:please |kindly )?(?=(?:tell|explain|give|show|"
            r"write|describe|list|summari[sz]e|translate|define)\b)",
            "",
        ),
        (r"^i (?:want|need|would like) to know ", ""),
        # "Tell me the price" asks what it is. "Tell me a joke" doesn't ask what a joke is.
        (
            r"^(?:tell|show|give) (?:me |us )?(?:about |(?=(?:the|a recipe|how|what|which|why|when|"
            r"where|who|if|whether|my|your)\b))",
            "",
        ),
        (r"^(?:explain|describe)(?: to me)? ", ""),
        (r"^(write|list|tell|show|give) (?:me|us) ", r"\1 "),
        (r"^(?:if|whether) (.+?) (is|are|can|will|should)\b", r"\2 \1"),
        (r"^is it possible (?:for me )?to ", "can i "),
        # "I want to cancel my order, how do I do that?"
        (
            r"^i (?:want|need|would like) to (.+?)[,.;]? (?:and )?how (?:do|can) i do "
            r"(?:that|it|this)\b",
            r"how do i \1",
        ),
        # "What can I do if my food is cold?" is "My food is cold, what can I do?"
        (r"^what (can|should) i do (?:if|when) (.+?)([.?!]*)$", r"\2, what \1 i do\3"),
        # "In Python, how do I ..." and "Python: how do I ..."
        (r"^([\w+#.]+(?: [\w+#.]+)?): (?=(?:how|what|why|when|where|who)\b)", r"in \1, "),
        (r"^((?:in|on|for|with) [^,:?.!]{1,40}), (.+?)([.?!]*)$", r"\2 \1\3"),
        # Other ways to ask the same.
        (r"^what (?:is|are) the (?:steps?|process|procedure|way) to ", "how to "),
        (
            r"^what (?:is|are) the (?:steps?|process|procedure|way) (?:for|of) (\w+ing)\b",
            lambda m: f"how to {_verb(m[1])}",
        ),
        (r"^what (?:should|do|must) i do to ", "how to "),
        (r"\bwhat is the reason(?: why| that)? ", "why "),
        (r"\bhow much (?:do|does|is|are) (.+?) cost\b", r"what is the price of \1"),
        (r"\bhow much do you charge for ", "what is the price of "),
        (r"\bhow many people live in ", "what is the population of "),
        (r"\bwhat (?:do|does) (.+?) mean\b", r"what is the meaning of \1"),
        (r"^define ", "what is "),
        (r"^how do (.+?) and (.+?) differ\b", r"what is the difference between \1 and \2"),
        (r"\bis the (?:author|writer) of ", "wrote "),
        (r"\b(?:is|was) the (invent|creat|discover|found)[eo]r of ", r"\1ed "),
        (r"^which (\w+) is the (\w+est)\b", r"what is the \2 \1"),
        (r"^where (?:can|do) i (?:see|find|view|check) ", "where find "),
        (r"\bupdate (my (?:\w+ )?(?:address|number|email|name|password|details))\b", r"change \1"),
        (r"\bcapital city\b", "capital"),
        (r"\bin simple (?:terms|words)\b", "simply"),
        # "France's capital" and "the capital of France"
        (r"\b(\w+)'s (?=\w)", r"\1 "),
        (
            r"\b(capital|price|cost|meaning|definition|population|recipe) (?:of|for) "
            r"((?:(?!(?:in|on|at|for|with|and|or|to|from|of|by)\b)[\w\-]+ ?){1,5})",
            lambda m: f"{m[2].strip()} {m[1]} ",
        ),
    ]
]

# Numbers, then words (also node.js), then every other sign on its own: "5 + 3" and "5 - 3", or C++
# and C#, differ in nothing else.
_TOKEN = re.compile(r"\d+(?:[.,:]\d+)*|[^\W\d_](?:[\w']|[._](?=\w))*|\S")
_QUIET = set("\"'“”`,;…")
_ENDS = set(".!?:,;")

# Not the prepositions: a letter to my boss is not a letter about my boss.
_FILLER = set(
    "a an the of is are am be do does what which i me my you your we our us it its this that "
    "there".split()
)
_AUXILIARY = set("is are am was were do does did can could will would should may must".split())
_MODAL = set("can could will would should may must".split())
_FIRST, _SECOND = set("i me my we our us mine".split()), set("you your yours".split())

_SYNONYMS = (
    "price cost charge fee",
    "buy purchase",
    "start begin",
    "delete remove",
    "change modify",
    "fix repair",
    "phone telephone",
    "photo picture",
    "film movie",
    "example sample",
    "info information",
    "big large",
    "minimum min",
    "maximum max",
    "advantage benefit",
    "disadvantage drawback",
    "previous past",
    "meaning definition",
    "with using via",
    "color colour",
    "favorite favourite",
    "summarize summarise",
    "have has",
    "go goes",
    "and &",
    *"0 zero,1 one,2 two,3 three,4 four,5 five,6 six,7 seven,8 eight,9 nine,10 ten".split(","),
    *"11 eleven,12 twelve".split(","),
)
_CLASS = {word: group.split()[0] for group in _SYNONYMS for word in group.split()}
# Not plurals, or plurals with a meaning of their own.
_WHOLE = set(
    "his hers yes always across news goods customs arms glasses pants jeans clothes savings "
    "earnings shorts means windows series species lens does".split()
)


def _singular(word: str) -> str:
    """The only ending removed. A bank is not banking, and refundable is not refunded."""
    if word in _WHOLE or len(word) < 4 or not word.endswith("s") or word[-2] in "sui'":
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    return word[:-2] if re.search(r"(?:ss|x|ch|sh)es$", word) else word[:-1]


@lru_cache(maxsize=4096)
def essence(text: str) -> tuple[str, ...]:
    """The words that decide the answer, in order. Empty when there are none."""
    if len(text) > MAX_CHARS:
        return ()
    text = " ".join(text.replace("’", "'").replace("‘", "'").split())
    # "US" is not "us", and vitamin A is not a vitamin.
    codes = {} if text.isupper() else {c.lower() for c in re.findall(r"\b[A-Z]{2,}\b", text)}
    letters = {m[0] for m in re.finditer(r"(?<=[\w,] )[A-Z]\b(?!')", text)} - {"I"}
    text = text.casefold()
    for pattern, replacement in _REWRITE:
        text = pattern.sub(replacement, text)
    # "How do I", "how can we" and "how to" are the same, but "how do you" can mean the company.
    text, how_to = re.subn(rf"\bhow (?:{_HOW_TO})\b", "how", text)

    tokens = [(m[0], m.start(), m.end()) for m in _TOKEN.finditer(text)]
    while tokens and tokens[-1][0] in _ENDS:
        tokens.pop()
    words: list[str] = []
    helpers: set[str] = set()  # may move within a question: "why was it" and "why it was"
    people = ""
    for i, (token, start, end) in enumerate(tokens):
        before = text[max(0, start - 10) : start]
        after = text[end : end + 1]
        if token in _QUIET and not before[-1:].isdigit():
            continue
        # Punctuation counts only inside something, as in "a != b".
        if token in _ENDS and (after in " \"')" or after in _ENDS):
            continue
        # A hyphen joins words, unless it is a minus.
        if token in "-–—" and not re.search(r"[\d=(*/+] ?$", before):
            if not after.isdigit() or before[-1:].isalpha():
                continue
        if token in codes:
            words.append(token)
            continue
        if token in _FIRST or token in _SECOND:
            person = "1" if token in _FIRST else "2"
            people += person if people[-1:] != person else ""
            if token == "you" and i and tokens[i - 1][0] in _AUXILIARY:
                words.append(token)
        if token in _MODAL or token in ("did", "was", "were"):
            helpers.add(token if token in _MODAL else "past")
        elif token not in _FILLER or (i == len(tokens) - 1 and token in ("do", "be", "a")):
            if re.fullmatch(r"\d{1,3}(,\d{2,3})+(\.\d+)?", token):
                token = token.replace(",", "")
            singular = _singular(token)
            words.append(_CLASS.get(token) or _CLASS.get(singular) or singular)
    if not words:
        return ()
    if tokens[0][0] in _AUXILIARY:
        words.insert(0, "yes or no")
    # "Your policy" is "the policy", and "how do I reset my password" is "how to reset a password",
    # but my name is not your name.
    if people and people != ("1" if how_to else "2"):
        words.append(f"people {people}")
    return (*words, *sorted(helpers), *sorted(letters))


def same_question(a: str, b: str) -> bool:
    words = essence(a)
    return bool(words) and words == essence(b)
