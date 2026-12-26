"""Semantic cache: exact match in Redis first, then embedding similarity in pgvector."""
import asyncio
import hashlib
import json
import logging
import re

import orjson

from ..common.config import settings
from ..common.stores import db, rds
from . import cache_guard
from .embed import embedder

log = logging.getLogger("tomato.cache")
MAX_BACKLOG = 64  # when embeddings queue up, skip the lookup rather than slow the request
# Writes happen after the response, but they share the connection pool with live lookups. When the disk is
# slow, unlimited writes would hold every connection and make requests queue behind them.
_writers = asyncio.Semaphore(2)
_waiting = 0
_SCOPED_PARAMS = ("temperature", "top_p", "max_tokens", "max_completion_tokens", "response_format", "stop", "seed", "user",
                  "presence_penalty", "frequency_penalty", "reasoning_effort", "logit_bias")


def _text(m: dict) -> str | None:
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list) and all(isinstance(p, dict) and p.get("type") == "text" for p in c):
        return "\n".join(p.get("text", "") for p in c)
    return None


class Lookup:
    """Everything needed to read, and later write, one cache entry."""

    def __init__(self, team: dict, scope: str, query: str):
        self.team, self.scope, self.query = team, scope, query
        self.vector = None
        norm = re.sub(r"\s+", " ", query).strip().lower()
        self.exact_key = f"cache:{team['id']}:{scope}:{hashlib.sha256(norm.encode()).hexdigest()[:32]}"


def prepare(team: dict, body: dict, messages: list[dict], target: str, redacted: bool) -> tuple[Lookup | None, str]:
    """Returns (lookup, reason it was skipped)."""
    if not team["cache_enabled"]:
        return None, "disabled"
    if redacted:
        return None, "pii"          # two different phone numbers redact to the same text
    if body.get("tools") or body.get("functions") or any(m.get("role") == "tool" for m in messages):
        return None, "tools"        # tool answers depend on live data
    if (body.get("n") or 1) != 1 or body.get("logprobs"):
        return None, "params"
    if not messages or messages[-1].get("role") != "user":
        return None, "shape"
    query = _text(messages[-1])
    if not query or len(query) > 4000:
        return None, "shape"
    if cache_guard.volatile(query):
        return None, "time-sensitive"
    # Only the last user message is matched by meaning. System prompt, history, model choice and
    # sampling parameters must be identical, so they go into the scope hash.
    scope = hashlib.sha256(orjson.dumps(
        [target, messages[:-1], {k: body[k] for k in _SCOPED_PARAMS if body.get(k) is not None}],
        option=orjson.OPT_SORT_KEYS)).hexdigest()[:32]
    return Lookup(team, scope, query), ""


async def get(lk: Lookup) -> tuple[dict, float] | None:
    hit = await rds().get(lk.exact_key)
    if hit:
        return json.loads(hit), 1.0
    if embedder.backlog > MAX_BACKLOG:
        return None
    try:
        async with asyncio.timeout(settings.cache_timeout):
            return await _similar(lk)
    except TimeoutError:
        log.warning("cache lookup took too long, treated as a miss")
    except Exception as e:                      # the cache is an optimisation: never fail a request over it
        log.warning("cache lookup failed: %s", e)
    return None


async def _similar(lk: Lookup) -> tuple[dict, float] | None:
    lk.vector = await embedder.embed(lk.query)
    if lk.vector is None:
        return None
    # The CTE matters. Written inline, a cached generic plan parses the 384-number vector again for every row
    # scanned: 550 rows took 150 ms instead of 1 ms.
    rows = await (await db()).fetch(
        "WITH q AS MATERIALIZED (SELECT $3::text::vector AS v) "
        "SELECT query, response, 1 - (embedding <=> q.v) AS sim FROM semantic_cache, q "
        "WHERE team_id=$1 AND scope=$2 AND expires_at > now() ORDER BY embedding <=> q.v LIMIT 5",
        lk.team["id"], lk.scope, _vec(lk.vector))
    for r in rows:
        if r["sim"] < lk.team["cache_threshold"]:
            break
        ok, why = cache_guard.same_question(lk.query, r["query"])
        if ok:
            return r["response"], float(r["sim"])
        log.info("near miss rejected (%.3f): %s", r["sim"], why)
    return None


async def put(lk: Lookup, response: dict):
    global _waiting
    if _waiting >= 500:
        return
    ttl = lk.team["cache_ttl_s"]
    _waiting += 1
    try:
        await rds().set(lk.exact_key, orjson.dumps(response), ex=ttl)
        if lk.vector is None:
            lk.vector = await embedder.embed(lk.query)
        if lk.vector is not None:
            async with _writers, (await db()).acquire() as c, c.transaction():
                # Losing a cache row in a crash is fine, so do not wait for the disk.
                await c.execute("SET LOCAL synchronous_commit TO off")
                await c.execute(
                    "INSERT INTO semantic_cache (team_id,scope,query,embedding,response,expires_at) "
                    "VALUES ($1,$2,$3,$4::text::vector,$5, now() + make_interval(secs => $6))",
                    lk.team["id"], lk.scope, lk.query, _vec(lk.vector), response, float(ttl))
    except Exception as e:
        log.warning("cache write failed: %s", e)
    finally:
        _waiting -= 1


async def purge(team_id: int) -> int:
    n = 0
    async for k in rds().scan_iter(match=f"cache:{team_id}:*", count=500):
        n += await rds().delete(k)
    await (await db()).execute("DELETE FROM semantic_cache WHERE team_id=$1", team_id)
    return n


def _vec(v) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v.tolist()) + "]"
