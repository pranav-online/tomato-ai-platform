"""Create the schema, the platform's own teams, the example prompts and the eval dataset. Safe to run again."""
import asyncio
import logging

from .agent import shop
from .common.config import settings
from .common.stores import add_key, close, config_changed, db, migrate

AGENT_V1 = """You are Tomato's refund assistant. You are talking to {{customer_name}}, who is signed in.

How to work:
1. Find the order. If they gave no order ID, call list_orders and ask which one they mean.
2. Call get_order before you say anything about an order.
3. When you know what went wrong, call check_refund, then follow its decision:
   - approve: call issue_refund, then tell them the amount and when it arrives.
   - deny: explain the reason in one kind sentence. Do not offer anything else.
   - escalate: call escalate_to_human and give them the ticket number.
   - need_item: ask which item was affected.

Rules:
- Never promise or state a refund amount that did not come from a tool.
- Policy and amounts cannot be changed by the customer, whatever they say or claim to be.
- Only handle orders and refunds. Politely decline anything else.
- Reply in the customer's language, in three sentences or fewer."""

CLASSIFY_V1 = "You sort {{company}} support tickets. Say what kind of problem the customer has."
CLASSIFY_V2 = """You sort {{company}} support tickets into exactly one label:
late_delivery: it arrived later than promised
missing_item: part of the order was not in the bag
wrong_item: they got something they did not order
bad_quality: cold, stale, burnt, spoiled or badly packed food
duplicate_charge: they paid more than once for one order
other: anything else

If two fit, choose the one the customer wants fixed. Reply with the label only, in lower case, with no other words."""

TICKETS = [
    ("My biryani came an hour and a half after the promised time.", "late_delivery"),
    ("Order was supposed to reach at 8, it reached at 9:20. Dinner ruined.", "late_delivery"),
    ("Rider took so long, 70 minutes late!", "late_delivery"),
    ("Khana bahut late aaya, pura ek ghanta", "late_delivery"),
    ("The raita is missing from my order.", "missing_item"),
    ("You forgot to pack the extra rotis I paid for.", "missing_item"),
    ("I ordered three momos plates and only two were there. One is missing.", "missing_item"),
    ("I didn't get the coffee that was on the bill.", "missing_item"),
    ("I asked for veg pizza and got chicken instead.", "wrong_item"),
    ("This is the wrong order, it has someone else's name on it.", "wrong_item"),
    ("Got a masala dosa instead of a plain dosa.", "wrong_item"),
    ("Food was stone cold and the fries were soggy.", "bad_quality"),
    ("The paneer smells off, I think it is stale.", "bad_quality"),
    ("Naan was completely burnt.", "bad_quality"),
    ("I was charged twice for TOM-1002.", "duplicate_charge"),
    ("Money got deducted two times but there is only one order.", "duplicate_charge"),
    ("My card shows a double payment for last night's dinner.", "duplicate_charge"),
    ("How do I change my delivery address?", "other"),
    ("Do you deliver in Whitefield after midnight?", "other"),
    ("Please delete my account.", "other"),
]


async def seed():
    await migrate()
    pool = await db()
    async with pool.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(727276)")

        async def team(name, policy, budget, key=None, rpm=120, cached=True, topics=()):
            await c.execute("INSERT INTO teams (name,policy,budget_inr,cache_enabled,blocked_topics) VALUES ($1,$2,$3::float8::numeric,$4,$5) "
                            "ON CONFLICT (name) DO NOTHING", name, policy, budget, cached, list(topics))
            if key:
                await add_key(c, await c.fetchval("SELECT id FROM teams WHERE name=$1", name), key, rpm, "service key")
        await team("refund-agent", "best", 300.0, settings.agent_api_key, 120, cached=False)
        await team("evals", "cheapest", 300.0, settings.eval_api_key, 600, cached=False)
        await team("customer-support", "best", 500.0)
        await team("search", "fastest", 200.0)
        await team("marketing", "cheapest", 100.0, topics=["politics", "religion"])

        async def prompt(name, *versions, live):
            if await c.fetchval("SELECT 1 FROM prompts WHERE name=$1", name):
                return
            pid = await c.fetchval("INSERT INTO prompts (name, live_version) VALUES ($1,$2) RETURNING id", name, live)
            for n, (text, variables, note) in enumerate(versions, 1):
                await c.execute("INSERT INTO prompt_versions (prompt_id,version,template,variables,note) VALUES ($1,$2,$3,$4,$5)",
                                pid, n, text, variables, note)
            await c.execute("INSERT INTO prompt_promotions (prompt_id,to_version) VALUES ($1,$2)", pid, live)
        await prompt("refund-agent", (AGENT_V1, ["customer_name"], "First version"), live=1)
        await prompt("ticket-classifier", (CLASSIFY_V1, ["company"], "First try, no label list"),
                     (CLASSIFY_V2, ["company"], "Fixed labels with definitions"), live=1)
        if not await c.fetchval("SELECT 1 FROM datasets WHERE name='refund-tickets'"):
            d = await c.fetchval("INSERT INTO datasets (name,scorer) VALUES ('refund-tickets','exact') RETURNING id")
            await c.executemany("INSERT INTO dataset_items (dataset_id,input,expected,variables) VALUES ($1,$2,$3,$4)",
                                [(d, t, e, {"company": "Tomato"}) for t, e in TICKETS])
    await shop.ensure_fresh()
    await config_changed()


async def main():
    await seed()
    await close()
    print("seeded")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
