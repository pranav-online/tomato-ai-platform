"""Circuit breaker per model, shared by all gateway processes through Redis.

closed     calls flow. BREAKER_FAILURES failures inside BREAKER_WINDOW_S, making up at least half of the
           calls in that window, open it.
open       calls skip this model at once. After a cooldown it becomes half-open.
half-open  exactly one request goes through as a probe. Success closes the breaker. Failure reopens it
           with double the cooldown, up to 2 minutes.

Failures caused by the X-Tomato-Chaos header go to a separate breaker per team, read only by requests that
carry the header. Otherwise any caller could switch a healthy provider off for the whole company.
"""
import time

from ..common.config import settings
from ..common.stores import rds

ALLOW = """
local now = tonumber(ARGV[1])
local s = redis.call('HMGET', KEYS[1], 'state', 'until', 'probe_until')
if s[1] ~= 'open' then return {'closed', 1} end
if now < tonumber(s[2]) then return {'open', 0} end
if s[3] and now < tonumber(s[3]) then return {'half-open', 0} end
redis.call('HSET', KEYS[1], 'probe_until', now + 30000)
return {'half-open', 1}
"""

RECORD = """
local now, ok, window = tonumber(ARGV[1]), ARGV[2] == '1', tonumber(ARGV[3])
local threshold, base = tonumber(ARGV[4]), tonumber(ARGV[5])
local state = redis.call('HGET', KEYS[1], 'state')
if state == 'open' then
  if ok then redis.call('DEL', KEYS[1], KEYS[2]) return 'closed' end
  if not redis.call('HGET', KEYS[1], 'probe_until') then return 'open' end
  local cd = math.min(tonumber(redis.call('HGET', KEYS[1], 'cooldown')) * 2, 120000)
  redis.call('HSET', KEYS[1], 'until', now + cd, 'cooldown', cd)
  redis.call('HDEL', KEYS[1], 'probe_until')
  return 'open'
end
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - window)
redis.call('ZADD', KEYS[2], now, ARGV[6] .. (ok and ':1' or ':0'))
redis.call('PEXPIRE', KEYS[2], window * 2)
if ok then return 'closed' end
local fails, total = 0, 0
for _, m in ipairs(redis.call('ZRANGE', KEYS[2], 0, -1)) do
  total = total + 1
  if string.sub(m, -1) == '0' then fails = fails + 1 end
end
if fails >= threshold and fails * 2 >= total then
  redis.call('HSET', KEYS[1], 'state', 'open', 'until', now + base, 'cooldown', base, 'opened_at', now)
  redis.call('PEXPIRE', KEYS[1], 900000)
  redis.call('DEL', KEYS[2])
  return 'open'
end
return 'closed'
"""


def _keys(target: str, scope: str):
    return f"breaker:{{{scope}{target}}}", f"breaker:{{{scope}{target}}}:calls"


async def allow(target: str, scope: str = "") -> tuple[str, bool]:
    state, ok = await rds().eval(ALLOW, 1, _keys(target, scope)[0], int(time.time() * 1000))
    return state, bool(ok)


async def record(target: str, ok: bool, call_id: str, scope: str = "") -> str:
    return await rds().eval(RECORD, 2, *_keys(target, scope), int(time.time() * 1000), int(ok), int(settings.breaker_window * 1000),
                            settings.breaker_failures, int(settings.breaker_cooldown * 1000), call_id)


async def cool_down(target: str, seconds: float):
    """After a 429, leave the model alone for as long as the provider asked. This is not a breaker failure."""
    await rds().set(f"cooldown:{target}", "1", px=int(min(max(seconds, 1), 60) * 1000))


async def cooling(targets: list[str]) -> set[str]:
    vals = await rds().mget([f"cooldown:{t}" for t in targets])
    return {t for t, v in zip(targets, vals) if v}


async def states(targets: list[str]) -> dict[str, dict]:
    now, out = time.time() * 1000, {}
    for t in targets:
        h = await rds().hgetall(_keys(t, "")[0])
        is_open = h.get("state") == "open"
        out[t] = {"state": ("open" if now < float(h["until"]) else "half-open") if is_open else "closed",
                  "retry_in_s": max(0, round((float(h["until"]) - now) / 1000)) if is_open else 0}
    return out
