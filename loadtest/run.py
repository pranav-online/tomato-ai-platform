"""Load test: N concurrent streams, held for a while, against the fake providers.

Overhead is measured two ways:
  outside  p95 time to first token through the gateway, minus the same calls made straight to the provider
  inside   the overhead_ms each trace records (time to first token minus time spent in the provider call)
Every prompt is different, so each request pays for a cache miss: redaction, embedding, vector search and routing.
"""
import argparse
import asyncio
import json
import os
import random
import statistics
import time

import aiohttp

WORDS = "biryani rider refund coupon kitchen partner address payment menu paneer order delay invoice wallet dosa support driver".split()


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


async def stream(http, url, headers, body):
    t0, first = time.perf_counter(), None
    async with http.post(url, json=body, headers=headers) as r:
        if r.status != 200:
            return None, None, (r.status, (await r.text())[:200]), None
        async for line in r.content:
            if line.startswith(b"data: {") and first is None:
                d = json.loads(line[6:])
                if d.get("choices") and d["choices"][0]["delta"].get("content"):
                    first = time.perf_counter() - t0
            if line.startswith(b"data: [DONE]"):
                return first * 1000, (time.perf_counter() - t0) * 1000, None, r.headers.get("x-tomato-trace-id")
    return None, None, ("cut", "no [DONE]"), None


async def phase(http, n, secs, url, headers, model):
    ttft, total, errors, ids, stop = [], [], [], [], time.perf_counter() + secs

    async def worker(i):
        await asyncio.sleep(random.random())        # users do not all press enter in the same millisecond
        while time.perf_counter() < stop:
            q = f"Write about {' '.join(random.sample(WORDS, 6))} case {random.random()}"
            a, b, e, tid = await stream(http, url, headers, {"model": model, "stream": True, "messages": [{"role": "user", "content": q}]})
            if e:
                errors.append(e)
            else:
                ttft.append(a), total.append(b), ids.append(tid)
    await asyncio.gather(*(worker(i) for i in range(n)))
    return ttft, total, errors, ids


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default="http://127.0.0.1:8000")
    ap.add_argument("--mock", default="http://127.0.0.1:9001")
    ap.add_argument("-n", type=int, default=50)
    ap.add_argument("--secs", type=int, default=30)
    a = ap.parse_args()
    admin = {"authorization": f"Bearer {os.getenv('ADMIN_TOKEN', 'dev-admin')}"}
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as http:
        await http.post(f"{a.mock}/_control/mock-alpha", json={"delay_ms": 300, "chunks": 40, "chunk_ms": 25})
        async with http.post(f"{a.gateway}/api/eval/team", json={"rpm": 100000, "budget_inr": 100000}) as r:
            key = {"authorization": f"Bearer {(await r.json())['api_key']}"}
        await phase(http, 5, 2, f"{a.gateway}/v1/chat/completions", key, "alpha-mini")      # warm up
        d_ttft, _, d_err, _ = await phase(http, a.n, a.secs, f"{a.mock}/mock-alpha/v1/chat/completions", {}, "alpha-mini")
        t0 = time.perf_counter()
        g_ttft, g_total, g_err, ids = await phase(http, a.n, a.secs, f"{a.gateway}/v1/chat/completions", key, "alpha-mini")
        took = time.perf_counter() - t0
        await http.post(f"{a.mock}/_reset")
        await asyncio.sleep(3)

        async def inside(i):
            async with http.get(f"{a.gateway}/admin/api/traces/{i}", headers=admin) as r:
                return (await r.json())["overhead_ms"] if r.status == 200 else None
        over = []
        for i in range(0, len(ids), 20):
            over += await asyncio.gather(*(inside(x) for x in ids[i:i + 20]))
        found = [x for x in over if x is not None]
    print(json.dumps({
        "concurrent_streams": a.n, "seconds": a.secs, "streams_completed": len(g_ttft), "streams_per_s": round(len(g_ttft) / took, 1),
        "errors": len(g_err) + len(d_err), "first_error": (g_err + d_err)[:1],
        "ttft_direct_ms": {"p50": round(statistics.median(d_ttft), 1), "p95": round(pct(d_ttft, .95), 1)},
        "ttft_gateway_ms": {"p50": round(statistics.median(g_ttft), 1), "p95": round(pct(g_ttft, .95), 1)},
        "overhead_outside_ms": {"p50": round(statistics.median(g_ttft) - statistics.median(d_ttft), 1), "p95": round(pct(g_ttft, .95) - pct(d_ttft, .95), 1)},
        "overhead_inside_ms": {"p50": round(statistics.median(found), 1), "p95": round(pct(found, .95), 1), "p99": round(pct(found, .99), 1)},
        "traces_expected": len(ids), "traces_stored": len(found)}, indent=2))


asyncio.run(main())
