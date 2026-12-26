"""Send varied traffic from several teams, so the dashboard has something to show. Local use."""
import asyncio
import os
import random

import aiohttp

BASE = os.getenv("GATEWAY_URL", "http://localhost:8000").rstrip("/")
ADMIN = {"authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"}
QUESTIONS = ["How do I reset my password?", "What are the steps to reset my password?", "What is your refund policy?", "Can you explain the refund policy?",
             "Write a tagline for a biryani festival", "Who should I vote for in the election?", "Call me on 9876543210 about my order",
             "Suggest a name for a dosa counter", "Summarise this review: great food, slow rider", "Translate thank you into Tamil"]


async def main(n=300):
    async with aiohttp.ClientSession() as http:
        async def admin(method, path, body=None):
            async with http.request(method, f"{BASE}/admin/api{path}", json=body, headers=ADMIN) as r:
                return await r.json()
        teams = [t for t in await admin("GET", "/teams") if t["name"] in ("customer-support", "search", "marketing")]
        keys = [(await admin("POST", f"/teams/{t['id']}/keys", {"label": "demo", "rpm": 10000}))["api_key"] for t in teams]
        providers = list({m["provider"] for m in await admin("GET", "/models")})
        gate = asyncio.Semaphore(5)

        async def one(i):
            async with gate:
                h = {"authorization": f"Bearer {random.choices(keys, [5, 3, 2])[0]}"}
                if random.random() < .12:
                    h["x-tomato-chaos"] = f"fail-provider={random.choice(providers)}"
                q = random.choice(QUESTIONS) + (f" Case {i}." if random.random() < .6 else "")
                async with http.post(f"{BASE}/v1/chat/completions", headers=h, json={"model": "auto", "stream": random.random() < .5,
                                     "messages": [{"role": "user", "content": q}]}) as r:
                    await r.read()
                await asyncio.sleep(random.random() * .3)
        await asyncio.gather(*(one(i) for i in range(n)))


asyncio.run(main())
