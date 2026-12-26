"""In-process copy of control-plane config, so the hot path does not read Postgres for every request.

Entries live 10 seconds, and any admin change publishes a message that clears them at once.
"""
import asyncio
import hashlib
import logging
import re
import time

from ..common.stores import CONFIG_CHANNEL, db, hash_key, rds
from .errors import ApiError, bad_request

log = logging.getLogger("tomato.state")
TTL = 10.0
_cache: dict[str, tuple[float, object]] = {}
_VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")


async def _cached(key: str, load):
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    value = await load()
    if value is not None:
        if len(_cache) > 20_000:
            _cache.clear()
        _cache[key] = (time.monotonic() + TTL, value)
    return value


async def listen():
    while True:
        try:
            async with rds().pubsub() as ps:
                await ps.subscribe(CONFIG_CHANNEL)
                _cache.clear()
                async for _ in ps.listen():
                    _cache.clear()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("config channel lost (%s), reconnecting", e)
            _cache.clear()
            await asyncio.sleep(1)


async def authenticate(header: str | None) -> dict:
    scheme, _, key = (header or "").partition(" ")
    key = key.strip()
    if scheme.lower() != "bearer" or not key:
        raise ApiError(401, "Missing API key. Send it as 'Authorization: Bearer <key>'.", "invalid_request_error", "missing_api_key",
                       {"www-authenticate": "Bearer"})
    h = hash_key(key)

    async def load():
        pool = await db()
        row = await pool.fetchrow(
            "SELECT k.id AS key_id, k.rpm, t.* FROM api_keys k JOIN teams t ON t.id=k.team_id "
            "WHERE k.key_hash=$1 AND k.revoked_at IS NULL", h)
        if not row:
            return None
        team = dict(row)
        routes = await pool.fetch("SELECT name, policy, models FROM routes WHERE team_id=$1", team["id"])
        return {"key_id": team.pop("key_id"), "rpm": team.pop("rpm"), "team": team, "routes": {r["name"]: dict(r) for r in routes}}

    auth = await _cached("key:" + h, load)
    if auth is None:
        raise ApiError(401, "Invalid or revoked API key.", "invalid_request_error", "invalid_api_key", {"www-authenticate": "Bearer"})
    return auth


async def experiments() -> list[dict]:
    async def load():
        return [dict(r) for r in await (await db()).fetch("SELECT * FROM experiments WHERE active ORDER BY id")]
    return await _cached("experiments", load)


def pick_variant(exps: list[dict], team_id: int, prompt_name: str | None, unit: str) -> tuple[dict, str] | None:
    """The same user or session always lands in the same arm."""
    for e in exps:
        if e["team_id"] not in (None, team_id) or (e["prompt_name"] and e["prompt_name"] != prompt_name):
            continue
        bucket = int(hashlib.sha256(f"{e['id']}:{unit}".encode()).hexdigest()[:8], 16) % 100
        return e, "b" if bucket < e["split_b"] else "a"
    return None


async def render_prompt(name: str, version: int | None, variables: dict) -> tuple[str, int]:
    async def load():
        pool = await db()
        p = await pool.fetchrow("SELECT id, live_version FROM prompts WHERE name=$1", name)
        if not p:
            return None
        rows = await pool.fetch("SELECT version, template FROM prompt_versions WHERE prompt_id=$1", p["id"])
        return {"live": p["live_version"], "versions": {r["version"]: r["template"] for r in rows}}

    p = await _cached("prompt:" + name, load)
    if not p:
        raise bad_request(f"Prompt '{name}' does not exist.", "prompt_not_found", "tomato_prompt")
    v = version or p["live"]
    if v is None:
        raise bad_request(f"Prompt '{name}' has no live version yet. Promote one, or pass a version.", "prompt_not_live", "tomato_prompt")
    if v not in p["versions"]:
        raise bad_request(f"Prompt '{name}' has no version {v}.", "prompt_not_found", "tomato_prompt")
    template = p["versions"][v]
    missing = sorted({x for x in _VAR.findall(template) if x not in variables})
    if missing:
        raise bad_request(f"Prompt '{name}' needs these variables: {', '.join(missing)}.", "missing_variables", "tomato_prompt")
    return _VAR.sub(lambda m: str(variables[m.group(1)]), template), v
