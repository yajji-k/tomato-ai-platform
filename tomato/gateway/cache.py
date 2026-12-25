"""Semantic cache.

A cached answer is served only when all of these hold:

1. Same team, and exactly the same everything except the last user message: earlier messages,
   system prompt, model or policy, sampling settings and output format.
2. The last user message is the same, or its embedding is close enough (the team's threshold).
3. The two messages agree on what embeddings are bad at: numbers, names, negation, opposites, and
   which question is asked. "Convert USD to INR" and "Convert INR to USD" score 0.985.

Requests with tools, personal data or words such as "today" are never cached.
"""

import asyncio
import hashlib
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass

import asyncpg
import orjson
import redis.asyncio as aioredis

from tomato.common.settings import get_settings

from .embeddings import Embedder, to_pgvector
from .teams import Team

log = logging.getLogger("tomato.gateway")

# Only this many recent entries per context are compared, which bounds the cost of a lookup.
MAX_COMPARED = 1000

# Fields that don't change what the answer says.
_IGNORED = {"messages", "stream", "stream_options", "user", "metadata", "store", "n"}

_TIME_BOUND = re.compile(
    r"\b(today|tonight|tomorrow|yesterday|now|current(ly)?|latest|recent(ly)?|live|"
    r"this (week|month|year)|what time|weather)\b|आज|अभी|कल|ताज़ा",
    re.I,
)
_NEGATION = re.compile(r"\b(not|no|never|without|except|cannot|isn|aren|don|doesn|didn|can|won|"
                       r"shouldn|couldn|wouldn|wasn|weren)(?:'|’)t\b|\b(not|no|never|without|except|"
                       r"cannot|non|nor|neither)\b", re.I)  # fmt: skip
_NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_QUESTION = {
    "who": "who", "whom": "who", "whose": "who", "when": "when", "where": "where", "why": "why",
}  # fmt: skip
_OPPOSITES = [
    {"enable", "disable"}, {"ascending", "descending"}, {"increase", "decrease"},
    {"buy", "sell"}, {"open", "close"}, {"start", "stop"}, {"add", "remove"},
    {"before", "after"}, {"min", "max"}, {"minimum", "maximum"}, {"largest", "smallest"},
    {"biggest", "smallest"}, {"highest", "lowest"}, {"best", "worst"}, {"most", "least"},
    {"more", "less"}, {"first", "last"}, {"oldest", "newest"}, {"pros", "cons"},
    {"advantages", "disadvantages"}, {"benefits", "risks"}, {"encrypt", "decrypt"},
    {"encode", "decode"}, {"import", "export"}, {"upload", "download"}, {"login", "logout"},
    {"damaged", "missing"}, {"late", "early"}, {"hot", "cold"}, {"safe", "unsafe"},
    {"legal", "illegal"}, {"valid", "invalid"}, {"possible", "impossible"}, {"allow", "block"},
    {"with", "without"}, {"cancel", "place"}, {"credit", "debit"}, {"old", "new"},
    {"love", "hate"}, {"male", "female"}, {"import", "export"}, {"push", "pull"},
    {"boiling", "freezing"}, {"boiling", "melting"}, {"gain", "lose"}, {"true", "false"},
]  # fmt: skip
_STOP = set(
    "a an the of to in on for is are was were be do does did can could would should i me my you "
    "your we our it its this that how what which please tell explain give show s and or with "
    "about want need get".split()
)


def _names(text: str) -> list[str]:
    """Capitalised words that don't start a sentence, and codes such as USD or TMT-1001."""
    names = []
    for m in re.finditer(r"[A-Za-z][\w\-]*", text):
        word = m[0]
        starts_sentence = not re.search(r"[^\s\"'(]", text[: m.start()]) or re.search(
            r"[.!?:]\s*$|\n\s*$", text[: m.start()]
        )
        is_code = len(word) > 1 and (word.isupper() or re.search(r"[A-Za-z].*\d", word))
        if word != "I" and (is_code or (word[0].isupper() and not starts_sentence)):
            names.append(word.casefold())
    return names


def safe_match(a: str, b: str) -> bool:
    """Whether two similar messages also agree on the details that change the answer."""
    if sorted(_NUMBER.findall(a)) != sorted(_NUMBER.findall(b)):
        return False
    if bool(_NEGATION.search(a)) != bool(_NEGATION.search(b)):
        return False

    list_a = [w.casefold() for w in _WORD.findall(a)]
    list_b = [w.casefold() for w in _WORD.findall(b)]
    words_a, words_b = set(list_a), set(list_b)
    ask_a = {_QUESTION[w] for w in words_a if w in _QUESTION}
    ask_b = {_QUESTION[w] for w in words_b if w in _QUESTION}
    if ask_a and ask_b and ask_a != ask_b:
        return False
    for pair in _OPPOSITES:
        if (
            len(pair & words_a) == 1
            and len(pair & words_b) == 1
            and pair & words_a != pair & words_b
        ):
            return False

    names_a, names_b = _names(a), _names(b)
    low_a, low_b = a.casefold(), b.casefold()
    if any(n not in low_b for n in names_a) or any(n not in low_a for n in names_b):
        return False
    # The same names or words in another order can swap who does what to whom.
    shared = [n for n in names_a if n in names_b]
    if len(set(shared)) > 1 and shared != [n for n in names_b if n in names_a]:
        return False
    core_a = [w for w in list_a if w not in _STOP]
    core_b = [w for w in list_b if w not in _STOP]
    return core_a == core_b or sorted(core_a) != sorted(core_b)


@dataclass
class Lookup:
    """One request's place in the cache, kept so that a miss can be stored afterwards."""

    query: str
    context_key: str
    exact_key: str
    embedding: asyncio.Future | None = None
    response: dict | None = None
    similarity: float | None = None
    saved_micro_inr: int = 0


def _hash(*parts: bytes) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(len(part).to_bytes(8) + part)
    return h.hexdigest()


def last_user_text(messages: list[dict]) -> str | None:
    last = messages[-1]
    if last.get("role") != "user":
        return None
    content = last.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(p.get("type") == "text" for p in content):
        return "\n".join(p.get("text", "") for p in content)
    return None


def prepare(team: Team, request: dict, has_pii: bool, variant: str = "") -> Lookup | None:
    """None when this request must not be cached. Each `variant` has answers of its own."""
    text = last_user_text(request["messages"])
    if not text or not text.strip() or has_pii or request.get("tools"):
        return None
    if (request.get("n") or 1) != 1 or request.get("logprobs") or _TIME_BOUND.search(text):
        return None
    settings = {k: v for k, v in request.items() if k not in _IGNORED and v is not None}
    context = _hash(
        orjson.dumps(settings, option=orjson.OPT_SORT_KEYS),
        orjson.dumps(request["messages"][:-1], option=orjson.OPT_SORT_KEYS),
        orjson.dumps([team.policy, team.cache_epoch, variant]),
    )
    exact = _hash(context.encode(), text.encode())
    return Lookup(text, context, f"cache:{team.id}:{team.cache_epoch}:{exact}")


def _mostly_english(text: str) -> bool:
    """The embedding model only knows English. Other scripts get exact matches only."""
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and sum(c.isascii() for c in letters) / len(letters) > 0.9


def _ignore_result(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()  # read, so that asyncio doesn't report it as lost


class SemanticCache:
    def __init__(self, redis: aioredis.Redis, pool: asyncpg.Pool, embedder: Embedder | None):
        self.redis, self.pool, self.embedder = redis, pool, embedder

    async def find(self, team: Team, lookup: Lookup) -> bool:
        """Fills in lookup.response on a hit."""
        try:
            # The embedding needs the CPU, so a burst makes lookups queue. Past the limit a request
            # goes ahead as a miss. The lookup is left to finish, not cancelled: cancelling a
            # Postgres query costs more than its answer, and the embedding is needed to store.
            search = asyncio.ensure_future(self._find(team, lookup))
            done, _ = await asyncio.wait({search}, timeout=get_settings().cache_wait_ms / 1000)
            if done:
                found = search.result()
            else:
                found = None
                search.add_done_callback(_ignore_result)
            if found:
                lookup.response = found["response"]
                lookup.similarity = round(found["similarity"], 4)
                lookup.saved_micro_inr = found["cost_micro_inr"]
            hit = found is not None
            await self.redis.hincrby(f"cachestats:{team.id}", "hit" if hit else "miss", 1)
            return hit
        except (aioredis.RedisError, asyncpg.PostgresError, OSError, TimeoutError) as e:
            log.warning("cache lookup failed: %s", type(e).__name__)
            return False

    @staticmethod
    def _context(team: Team, lookup: Lookup) -> str:
        """Set while Postgres holds at least one answer for this context."""
        return f"cachectx:{team.id}:{lookup.context_key}"

    async def _find(self, team: Team, lookup: Lookup) -> Mapping | None:
        raw, comparable = await self.redis.mget(lookup.exact_key, self._context(team, lookup))
        if raw:
            return {**orjson.loads(raw), "similarity": 1.0}
        if not comparable:
            return None  # nothing stored for this context yet, so there is no need to embed
        if not self.embedder or not _mostly_english(lookup.query):
            return None
        lookup.embedding = asyncio.ensure_future(self.embedder.embed(lookup.query))
        vector = await lookup.embedding
        if vector is None:
            return None
        rows = await self.pool.fetch(
            "SELECT query, response, cost_micro_inr, 1 - (embedding <=> $3::vector) AS similarity "
            "FROM (SELECT * FROM semantic_cache WHERE team_id = $1 AND context_key = $2 "
            "ORDER BY created_at DESC LIMIT $4) recent WHERE expires_at > now() "
            "ORDER BY embedding <=> $3::vector LIMIT 5",
            team.id, lookup.context_key, to_pgvector(vector), MAX_COMPARED,
        )  # fmt: skip
        for row in rows:
            if row["similarity"] < team.cache_threshold:
                break
            if safe_match(lookup.query, row["query"]):
                return row
        return None

    async def store(self, team: Team, lookup: Lookup, response: dict, cost_micro_inr: int) -> None:
        try:
            await self.redis.set(
                lookup.exact_key,
                orjson.dumps({"response": response, "cost_micro_inr": cost_micro_inr}),
                ex=team.cache_ttl_s,
            )
            if not self.embedder or not _mostly_english(lookup.query):
                return
            vector = await (lookup.embedding or self.embedder.embed(lookup.query))
            if vector is not None:
                await self.pool.execute(
                    "INSERT INTO semantic_cache (team_id, context_key, query, embedding, response, "
                    "cost_micro_inr, expires_at) VALUES ($1, $2, $3, $4::vector, $5, $6, "
                    "now() + make_interval(secs => $7))",
                    team.id, lookup.context_key, lookup.query, to_pgvector(vector), response,
                    cost_micro_inr, team.cache_ttl_s,
                )  # fmt: skip
                await self.redis.set(self._context(team, lookup), 1, ex=team.cache_ttl_s)
        except (aioredis.RedisError, asyncpg.PostgresError, OSError, TimeoutError) as e:
            log.warning("cache store failed: %s", type(e).__name__)

    async def purge_expired(self) -> None:
        await self.pool.execute("DELETE FROM semantic_cache WHERE expires_at < now()")
