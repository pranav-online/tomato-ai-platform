"""Trace worker: Redis Stream -> Postgres in batches. Run as many copies as you like."""
import asyncio
import json
import logging
import os
import socket
from datetime import datetime

from redis.exceptions import ResponseError

from ..common.stores import db, migrate, rds

log = logging.getLogger("tomato.traces")
STREAM, GROUP = "traces", "trace-writers"
COLS = ["id", "ts", "team_id", "key_id", "session_id", "kind", "route", "requested_model", "provider", "model", "status", "http_status",
        "error", "stream", "prompt_tokens", "completion_tokens", "usage_estimated", "cost_inr", "latency_ms", "ttft_ms", "overhead_ms",
        "cache", "cache_similarity", "fallback", "attempts", "repaired", "redactions", "prompt_name", "prompt_version", "experiment_id",
        "variant", "shadow_of", "shadow_similarity", "input_preview", "output_preview"]
DEFAULTS = {"kind": "chat", "stream": False, "prompt_tokens": 0, "completion_tokens": 0, "usage_estimated": False, "cost_inr": 0,
            "fallback": False, "attempts": [], "repaired": False, "redactions": {}, "status": "ok"}
SQL = (f"INSERT INTO traces ({','.join(COLS)}) VALUES ({','.join(f'${i+1}' for i in range(len(COLS)))}) ON CONFLICT (id) DO NOTHING")


def to_row(raw: str) -> tuple:
    t = {**DEFAULTS, **{k: v for k, v in json.loads(raw).items() if v is not None}}
    t["ts"] = datetime.fromisoformat(t["ts"])
    for k in ("input_preview", "output_preview", "error"):
        if t.get(k):
            t[k] = t[k].replace("\x00", "")
    return tuple(t.get(c) for c in COLS)


async def write(entries: list[tuple[str, dict]]):
    rows, ids = [], [i for i, _ in entries]
    for i, f in entries:
        try:
            rows.append(to_row(f["t"]))
        except Exception as e:
            log.error("unreadable trace %s: %s", i, e)
    pool = await db()
    try:
        await pool.executemany(SQL, rows)
    except (OSError, ConnectionError):
        raise                                   # database down: leave unacknowledged, it will be redelivered
    except Exception:
        for r in rows:                          # one bad row must not lose the batch
            try:
                await pool.execute(SQL, *r)
            except Exception as e:
                log.error("trace %s rejected: %s", r[0], e)
    # Acknowledge only after the insert. A crash in between redelivers, and ON CONFLICT ignores the duplicate.
    async with rds().pipeline(transaction=False) as p:
        p.xack(STREAM, GROUP, *ids)
        p.xdel(STREAM, *ids)
        await p.execute()


async def main():
    await migrate()
    me = f"{socket.gethostname()}-{os.getpid()}"
    loops = 0
    while True:
        try:
            try:
                await rds().xgroup_create(STREAM, GROUP, id="0", mkstream=True)
            except ResponseError as e:
                if "BUSYGROUP" not in str(e):
                    raise
            while True:
                if loops % 30 == 0:             # take over entries a dead worker left behind
                    _, stale, *_ = await rds().xautoclaim(STREAM, GROUP, me, min_idle_time=30_000, count=200)
                    if stale := [(i, f) for i, f in stale if f]:
                        await write(stale)
                if loops % 3600 == 0:
                    await (await db()).execute("DELETE FROM semantic_cache WHERE expires_at < now()")
                loops += 1
                got = await rds().xreadgroup(GROUP, me, {STREAM: ">"}, count=500, block=1000)
                if got:
                    await write(got[0][1])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("trace worker error, retrying: %s", e)
            await asyncio.sleep(1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
