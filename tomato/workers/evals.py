"""Eval runner: takes queued runs from Postgres and sends every item through the gateway."""
import asyncio
import json
import logging
import re
import time

import aiohttp

from ..common.config import settings
from ..common.stores import db, migrate

log = logging.getLogger("tomato.evals")
PARALLEL = 4


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", (s or "").lower())).strip()


def _json_in(s: str):
    m = re.search(r"\{.*\}", s or "", re.S)
    return json.loads(m.group()) if m else None


async def score(scorer: str, output: str, expected: str, question: str, ask) -> bool:
    if scorer == "exact":
        return _norm(output) == _norm(expected)
    if scorer == "contains":
        return _norm(expected) in _norm(output)
    if scorer == "json":            # every expected field must match; extra fields are fine
        try:
            got, want = _json_in(output), json.loads(expected)
            return isinstance(got, dict) and all(got.get(k) == v for k, v in want.items())
        except ValueError:
            return False
    verdict = await ask("You grade answers. Reply PASS if the answer agrees with the reference on every fact, otherwise FAIL. One word only.",
                        f"Question: {question}\nReference: {expected}\nAnswer: {output}")
    return _norm(verdict).startswith("pass")


class Gateway:
    def __init__(self, http: aiohttp.ClientSession):
        self.http = http

    async def chat(self, body: dict, **headers) -> tuple[dict, dict, float]:
        # Evals measure the model that was asked for: no cache, no fallback, no A/B arm.
        h = {"authorization": f"Bearer {settings.eval_api_key}", "x-tomato-no-cache": "1", "x-tomato-no-experiment": "1", **headers}
        for attempt in range(5):
            t0 = time.perf_counter()
            async with self.http.post(f"{settings.gateway_url}/v1/chat/completions", json=body, headers=h) as r:
                data = await r.json(content_type=None)
                ms = (time.perf_counter() - t0) * 1000
                if r.status == 200:
                    return data, dict(r.headers), ms
                code = data.get("error", {}).get("code")
                if r.status in (429, 502, 503, 504) and code != "budget_exceeded" and attempt < 4:
                    await asyncio.sleep(min(float(r.headers.get("retry-after", 2 ** attempt)), 30))
                    continue
                raise RuntimeError(data.get("error", {}).get("message", f"HTTP {r.status}"))
        raise RuntimeError("unreachable")

    async def ask(self, system: str, user: str) -> str:
        data, _, _ = await self.chat({"model": "best", "temperature": 0,
                                      "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        return data["choices"][0]["message"]["content"] or ""


async def run_one(run: dict):
    pool = await db()
    prompt = await pool.fetchval("SELECT name FROM prompts WHERE id=$1", run["prompt_id"])
    scorer = await pool.fetchval("SELECT scorer FROM datasets WHERE id=$1", run["dataset_id"])
    items = await pool.fetch("SELECT * FROM dataset_items WHERE dataset_id=$1 ORDER BY id", run["dataset_id"])
    finished = {(r["item_id"], r["version"], r["model"]) for r in await pool.fetch("SELECT item_id,version,model FROM eval_results WHERE run_id=$1", run["id"])}
    # Interleave the arms, so a slow minute at one provider does not land on a single prompt version.
    jobs = [(i, v, m) for i in items for v in run["versions"] for m in run["models"] if (i["id"], v, m) not in finished]
    gate = asyncio.Semaphore(PARALLEL)

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as http:
        gw = Gateway(http)

        async def job(item, version, model):
            async with gate:
                out = err = trace = None
                ok, ms, tokens, cost = False, None, 0, 0.0
                try:
                    data, h, ms = await gw.chat({
                        "model": model, "temperature": 0, "messages": [{"role": "user", "content": item["input"]}],
                        "tomato_prompt": {"name": prompt, "version": version, "variables": item["variables"]}}, **{"x-tomato-no-fallback": "1"})
                    out = data["choices"][0]["message"]["content"] or ""
                    trace, tokens, cost = h.get("x-tomato-trace-id"), data["usage"]["total_tokens"], float(h.get("x-tomato-cost-inr", 0))
                    ok = await score(scorer, out, item["expected"], item["input"], gw.ask)
                except Exception as e:
                    err = str(e)[:500]
                await pool.execute(
                    "INSERT INTO eval_results (run_id,item_id,version,model,output,correct,latency_ms,tokens,cost_inr,trace_id,error) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::float8::numeric,$10,$11) ON CONFLICT DO NOTHING",
                    run["id"], item["id"], version, model, (out or "")[:4000], ok, ms, tokens, cost, trace, err)
                await pool.execute("UPDATE eval_runs SET heartbeat_at=now() WHERE id=$1", run["id"])
        await asyncio.gather(*(job(*j) for j in jobs))
    await pool.execute("UPDATE eval_runs SET status='done', finished_at=now() WHERE id=$1", run["id"])


async def main():
    await migrate()
    while True:
        try:
            pool = await db()
            # Also picks up a run whose worker died. Finished items are skipped, so it resumes.
            run = await pool.fetchrow(
                "UPDATE eval_runs SET status='running', heartbeat_at=now() WHERE id = (SELECT id FROM eval_runs WHERE status='queued' "
                "OR (status='running' AND heartbeat_at < now() - interval '5 minutes') ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *")
            if not run:
                await asyncio.sleep(1)
                continue
            try:
                await run_one(dict(run))
            except Exception as e:
                log.exception("eval run %s failed", run["id"])
                await pool.execute("UPDATE eval_runs SET status='failed', error=$2, finished_at=now() WHERE id=$1", run["id"], str(e)[:500])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("eval worker error, retrying: %s", e)
            await asyncio.sleep(2)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
