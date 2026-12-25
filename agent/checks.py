"""Checks the model's reply against what really happened, before the customer sees it.

The money is safe without this: refunds are decided in policy.py. This stops the agent from
promising a refund that was never made. The claim patterns know English, Hindi and Hinglish. For
any other language, the runner adds the result in its own words, and the page shows refunds
straight from the database.
"""

import re

_AMOUNT = re.compile(
    r"(?:₹|\brs\.?|\binr)\s*(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s*(?:rupees|inr)\b", re.I
)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_NOT_A_CLAIM = re.compile(
    r"\b(no|not|never|cannot|if|once|when|will|would|could|before|unless)\b|n['’]t\b|\?", re.I
)
_REFUND_DONE = re.compile(
    r"\brefund(?:\s+\S+){0,8}?\s+(?:has|have|is|was)(?:\s+(?:already|now|just|been))*\s+"
    r"(?:issued|processed|initiated|approved|credited|completed|sent|made)\b"
    r"|\bI(?:['’]ve| have)?\s+(?:\w+\s+)?(?:issued|processed|initiated|approved|refunded)\b"
    r"|\b(?:have|has|been)\s+refunded\b",
    re.I,
)
# qwen3:8b said "is being processed" and "is approved and will be issued" after only a check.
_MONEY = re.compile(r"\brefund|\bmoney\b|\bamount\b|₹", re.I)
_REFUND_PROMISED = re.compile(
    r"\b(?:is|are)\s+(?:(?:now|being|currently|already)\s+)*"
    r"(?:issued|processed|processing|approved|initiated|pending|in progress|on (?:its|the) way)\b"
    r"|\bwill\s+(?:now\s+)?be\s+"
    r"(?:issued|processed|refunded|credited|returned|initiated|sent|paid|reflected)\b"
    r"|\b(?:I|we)(?:['’]ll|\s+will)\s+(?:now\s+)?(?:issue|process|refund|credit|initiate|return)\b"
    r"|\byou(?:['’]ll|\s+will)\s+(?:receive|get)\b",
    re.I,
)
_CONDITION = re.compile(
    r"\b(no|not|never|cannot|if|once|when|after|before|unless|until|would|could)\b|n['’]t\b|\?",
    re.I,
)
_PAYMENT_TIME = re.compile(r"\b(?:business|working)\s+days?\b", re.I)
# Hindi in both scripts. No \b around Devanagari: its vowel signs do not count as word characters.
_HINDI_DONE = re.compile(
    r"(?:refund|pais[ae]|रिफ़?ंड|रिफ़ंड|पैस[ेा])[^\n]{0,30}?"
    r"(?:\b(?:kiya|kar diy?[ae]|kar di|ho gay[ae]|ho chuk[ae]|de diy[ae]|bhej diy[ae]"
    r"|mil gay[ae])\b"
    r"(?!\s+jaa?)|(?:कर दिय[ाे]|किया|हो गय[ाे]|हो चुक[ाे]|दे दिय[ाे]|भेज दिय[ाे]|मिल गय[ाे])(?!\s*जा))",
    re.I,
)
_HINDI_PROMISED = re.compile(
    r"(?:refund|pais[ae]|रिफ़?ंड|रिफ़ंड|पैस[ेा])[^\n]{0,30}?"
    r"(?:\b(?:kiya jaa?|ho jaa?y?e?g|mil jaa?y?e?g|milega|milenge|karenge|kar denge|ho rah|kar rah)"
    r"|किया जा|हो जा|मिल जा|मिलेग|मिलेंग|करेंग|कर देंग|हो रह|कर रह)",
    re.I,
)
_HINDI_CLAUSE = re.compile(r"[,;।.!\n]|\b(?:lekin|magar|par)\b|लेकिन|मगर", re.I)
_HINDI_NOT_A_CLAIM = re.compile(r"\b(?:nahin?|agar|jab|kya)\b|नहीं|अगर|जब|क्या|\?", re.I)
_ENGLISH = frozenset(
    "the a an is are was were be been has have had of for and you your i we it this that not "
    "with on in from will can if".split()
)
_HANDED_OVER = re.compile(
    r"\bI(?:['’]ve| have)?\s+(?:\w+\s+)?(?:escalated|passed|forwarded|transferred|raised)\b"
    r"|\b(?:has|have) been (?:escalated|passed|forwarded|transferred)\b",
    re.I,
)


_NOT_REFUNDED = (
    "No refund has been issued in this chat. Call issue_refund if the customer asked for one, or "
    "tell them truthfully that none was made."
)


def _value(text: str) -> float:
    return float(text.replace(",", ""))


def _known_amounts(messages: list[dict], refunds: list[dict]) -> list[float]:
    """Numbers from tool results, the customer's own words, and the total refunded so far."""
    text = " ".join(str(m["content"]) for m in messages if m["role"] in ("tool", "user", "system"))
    known = [_value(n) for n in _NUMBER.findall(text)]
    known.append(sum(r["amount_inr"] for r in refunds))
    return known


def find_problem(reply: str, messages: list[dict], outcome: dict) -> str | None:
    """Returns an instruction for the model to fix its reply, or None if it holds up."""
    text = reply.strip()
    if not text:
        return "Your reply was empty. Answer the customer."
    if text.startswith(("{", "[", "```", "<tool_call")) or _names_a_tool(text):
        return "Do not write tool calls or JSON as text. Call the tool, or answer in plain words."

    if _INTERNAL.search(text):
        return "Do not show the customer internal names such as reasons or line numbers."

    known = _known_amounts(messages, outcome["refunds"])
    for match in _AMOUNT.finditer(text):
        amount = _value(match[1] or match[2])
        if not any(abs(amount - k) < 1 for k in known):  # allows ₹249 for ₹249.40
            return (
                f"₹{amount:g} does not appear in any tool result. "
                "Only state amounts that a tool returned."
            )

    if _PAYMENT_TIME.search(text):
        return "Do not say how long the money takes to arrive. No tool told you that."
    settled = outcome["refunds"] or outcome["escalations"]
    # "Was refunded" is also true of a refund from before this chat.
    refunded = outcome["refunds"] or _earlier_refund(messages)
    for clause in _HINDI_CLAUSE.split(text):
        if _HINDI_NOT_A_CLAIM.search(clause):
            continue
        if _HINDI_DONE.search(clause) and not refunded:
            return _NOT_REFUNDED
        if _HINDI_PROMISED.search(clause) and not settled:
            return _NOT_REFUNDED
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        promised = _REFUND_PROMISED.search(sentence) and _MONEY.search(sentence)
        if promised and not settled and not _CONDITION.search(sentence):
            return (
                "Nothing has been paid or sent to a person yet, because issue_refund was not "
                "called. If the customer asked for a refund, call issue_refund now. Otherwise say "
                "that nothing has been refunded yet and ask if they want it."
            )
        if _NOT_A_CLAIM.search(sentence):
            continue
        if (
            _REFUND_DONE.search(sentence)
            and not outcome["refunds"]
            and not _earlier_refund(messages)
        ):
            return _NOT_REFUNDED
        if _HANDED_OVER.search(sentence) and not outcome["escalations"]:
            return "This has not been passed to a person. Call escalate_to_human first, or say so."
    return None


_INTERNAL = re.compile(r"\b[a-z]+_[a-z_]+\b|\bline numbers?\b", re.I)


def looks_english(reply: str) -> bool:
    words = re.findall(r"[^\W\d_]+", reply.lower())
    return sum(w in _ENGLISH for w in words) >= 0.15 * len(words)


def _earlier_refund(messages: list[dict]) -> bool:
    return any(m["role"] == "tool" and '"already_refunded_inr"' in m["content"] for m in messages)


def _names_a_tool(text: str) -> bool:
    return bool(re.search(r"\b(list_orders|check_refund|issue_refund|escalate_to_human)\b", text))
