"""Postgres and Redis connections, shared by every service."""
import asyncio
import hashlib
import json
import logging
import secrets

import asyncpg
import redis.asyncio as aioredis

from .config import ROOT, settings

log = logging.getLogger("tomato.stores")
_pool: asyncpg.Pool | None = None
_redis: aioredis.Redis | None = None
CONFIG_CHANNEL = "tomato:config-changed"


async def _init(conn):
    await conn.set_type_codec("jsonb", encoder=lambda v: json.dumps(v, ensure_ascii=False, default=str),
                              decoder=json.loads, schema="pg_catalog")


async def db() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        for attempt in range(30):
            try:
                _pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=settings.db_pool,
                                                  init=_init, command_timeout=30)
                break
            except (OSError, asyncpg.CannotConnectNowError):
                if attempt == 29:
                    raise
                await asyncio.sleep(1)
    return _pool


def rds() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(settings.redis_url, decode_responses=True, health_check_interval=30,
                                   socket_connect_timeout=3, max_connections=200)
    return _redis


async def close():
    global _pool, _redis
    if _pool:
        await _pool.close()
    if _redis:
        await _redis.aclose()
    _pool = _redis = None


async def config_changed():
    """Tell every gateway to drop its in-process config cache. This is why promotion needs no deploy."""
    await rds().publish(CONFIG_CHANNEL, "1")


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return "tmt_" + secrets.token_urlsafe(30)


async def add_key(conn, team_id: int, key: str, rpm: int, label: str = "default") -> int:
    return await conn.fetchval(
        "INSERT INTO api_keys (team_id,label,key_hash,prefix,rpm) VALUES ($1,$2,$3,$4,$5) "
        "ON CONFLICT (key_hash) DO UPDATE SET revoked_at=NULL RETURNING id",
        team_id, label, hash_key(key), key[:8], rpm)


async def migrate():
    pool = await db()
    async with pool.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(727274)")
        await c.execute((ROOT / "db" / "schema.sql").read_text())
