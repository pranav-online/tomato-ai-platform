"""Requests per minute and rupee/token budgets.

Both checks are Lua scripts, so they are atomic across every gateway process. A budget check reserves
the estimated cost first and swaps in the provider's real usage afterwards.
"""
import math
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..common.stores import db, rds
from .errors import ApiError

IST = ZoneInfo("Asia/Kolkata")
MICRO = 1_000_000  # money is stored as whole micro-rupees

RPM = """
local now, limit, id = tonumber(ARGV[1]), tonumber(ARGV[2]), ARGV[3]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 60000)
local n = redis.call('ZCARD', KEYS[1])
if n >= limit then
  local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  return {0, 0, first[2] and (tonumber(first[2]) + 60000 - now) or 60000}
end
redis.call('ZADD', KEYS[1], now, id)
redis.call('PEXPIRE', KEYS[1], 61000)
return {1, limit - n - 1, 0}
"""

# KEYS: used (hash inr,tok), reservations (hash id -> "inr|tok|expires")
# A request is admitted when the budget is not spent yet and, if others are in flight, when its estimate
# still fits beside theirs. So a team can overshoot by at most the last request, never by a burst.
RESERVE = """
local now, id = tonumber(ARGV[1]), ARGV[2]
local est_inr, est_tok = tonumber(ARGV[3]), tonumber(ARGV[4])
local lim_inr, lim_tok = tonumber(ARGV[5]), tonumber(ARGV[6])
local used_inr = tonumber(redis.call('HGET', KEYS[1], 'inr') or 0)
local used_tok = tonumber(redis.call('HGET', KEYS[1], 'tok') or 0)
if lim_inr >= 0 and used_inr >= lim_inr then return {0, 'budget_inr', used_inr, used_tok} end
if lim_tok >= 0 and used_tok >= lim_tok then return {0, 'budget_tokens', used_inr, used_tok} end
if id == '' then return {1, 'ok', used_inr, used_tok} end
local r_inr, r_tok, live = 0, 0, 0
local all = redis.call('HGETALL', KEYS[2])
for i = 1, #all, 2 do
  local a, b, exp = string.match(all[i+1], '([^|]+)|([^|]+)|([^|]+)')
  if tonumber(exp) < now then redis.call('HDEL', KEYS[2], all[i])
  else r_inr = r_inr + tonumber(a); r_tok = r_tok + tonumber(b); live = live + 1 end
end
if live > 0 then
  if lim_inr >= 0 and used_inr + r_inr + est_inr > lim_inr then return {0, 'reserved_inr', used_inr, used_tok} end
  if lim_tok >= 0 and used_tok + r_tok + est_tok > lim_tok then return {0, 'reserved_tokens', used_inr, used_tok} end
end
redis.call('HSET', KEYS[2], id, est_inr .. '|' .. est_tok .. '|' .. ARGV[7])
redis.call('PEXPIRE', KEYS[2], 600000)
return {1, 'ok', used_inr, used_tok}
"""

SETTLE = """
redis.call('HDEL', KEYS[2], ARGV[1])
redis.call('HINCRBY', KEYS[1], 'inr', ARGV[2])
redis.call('HINCRBY', KEYS[1], 'tok', ARGV[3])
redis.call('EXPIRE', KEYS[1], 3456000)
return 1
"""


async def check_rpm(key_id: int, rpm: int, request_id: str) -> dict:
    ok, left, wait_ms = await rds().eval(RPM, 1, f"rpm:{key_id}", int(time.time() * 1000), rpm, request_id)
    headers = {"x-ratelimit-limit-requests": str(rpm), "x-ratelimit-remaining-requests": str(left)}
    if not ok:
        wait = max(1, math.ceil(int(wait_ms) / 1000))
        raise ApiError(429, f"Rate limit reached: this key allows {rpm} requests per minute. Try again in {wait}s.",
                       "rate_limit_error", "rate_limit_exceeded",
                       {**headers, "retry-after": str(wait), "x-ratelimit-reset-requests": f"{wait}s"})
    return headers


def period_start(period: str) -> datetime:
    now = datetime.now(IST)
    if period == "daily":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "monthly":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return datetime(2020, 1, 1, tzinfo=IST)


def _next_reset(period: str) -> int | None:
    start = period_start(period)
    if period == "daily":
        end = start + timedelta(days=1)
    elif period == "monthly":
        end = (start + timedelta(days=32)).replace(day=1)
    else:
        return None
    return int((end - datetime.now(IST)).total_seconds())


def _keys(team: dict) -> tuple[str, str]:
    p = team["budget_period"]
    tag = {"daily": "%Y%m%d", "monthly": "%Y%m"}.get(p)
    suffix = datetime.now(IST).strftime(tag) if tag else "all"
    return f"budget:{{{team['id']}}}:{p}:{suffix}", f"budget:{{{team['id']}}}:reserved"


async def _hydrate(team: dict, used_key: str):
    """Rebuild counters from traces if Redis lost them, so a Redis restart does not reset budgets."""
    row = await (await db()).fetchrow(
        "SELECT COALESCE(sum(cost_inr),0) AS inr, COALESCE(sum(prompt_tokens+completion_tokens),0) AS tok "
        "FROM traces WHERE team_id=$1 AND ts >= $2 AND kind='chat'", team["id"], period_start(team["budget_period"]))
    async with rds().pipeline() as p:
        p.hsetnx(used_key, "inr", int(row["inr"] * MICRO))
        p.hsetnx(used_key, "tok", int(row["tok"]))
        await p.execute()


class Budget:
    """One request's hold on its team's budget. Call reserve(), then settle() exactly once."""

    def __init__(self, team: dict, request_id: str):
        self.team, self.id = team, request_id
        self.used_key, self.resv_key = _keys(team)
        self.open = False

    async def _run(self, rid: str, est_inr: float, est_tok: int):
        t = self.team
        lim_inr = -1 if t["budget_inr"] is None else int(float(t["budget_inr"]) * MICRO)
        lim_tok = -1 if t["budget_tokens"] is None else int(t["budget_tokens"])
        if not await rds().hexists(self.used_key, "tok"):
            await _hydrate(t, self.used_key)
        now = int(time.time() * 1000)
        ok, why, used_inr, used_tok = await rds().eval(
            RESERVE, 2, self.used_key, self.resv_key, now, rid, math.ceil(est_inr * MICRO), est_tok, lim_inr, lim_tok, now + 300_000)
        if ok:
            return
        if why.startswith("reserved"):
            raise ApiError(429, "Requests already running for this team have reserved the rest of its budget. "
                                "Retry when they finish.", "insufficient_quota", "budget_reserved", {"retry-after": "2"})
        what = (f"₹{lim_inr / MICRO:g} {t['budget_period']} budget is used up (₹{int(used_inr) / MICRO:.4f} spent)" if why == "budget_inr"
                else f"{lim_tok:,} token {t['budget_period']} budget is used up ({int(used_tok):,} used)")
        reset = _next_reset(t["budget_period"])
        raise ApiError(429, f"Team '{t['name']}' {what}.", "insufficient_quota", "budget_exceeded",
                       {"retry-after": str(reset)} if reset else {})

    async def check(self):
        await self._run("", 0, 0)

    async def reserve(self, est_inr: float, est_tok: int):
        await self._run(self.id, est_inr, est_tok)
        self.open = True

    async def settle(self, cost_inr: float, tokens: int):
        if self.open:
            self.open = False
            await rds().eval(SETTLE, 2, self.used_key, self.resv_key, self.id, round(cost_inr * MICRO), tokens)


async def usage(team: dict) -> dict:
    used, _ = _keys(team)
    if not await rds().hexists(used, "tok"):
        await _hydrate(team, used)
    h = await rds().hgetall(used)
    return {"inr": int(h.get("inr", 0)) / MICRO, "tokens": int(h.get("tok", 0))}
