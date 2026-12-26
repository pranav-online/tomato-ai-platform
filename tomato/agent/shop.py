"""Mock orders database and the refund rules.

The rules live here, not in the prompt. The model can ask for a refund but never chooses the amount,
so a persuasive customer or a confused model cannot pay out more than the policy allows.
"""
from datetime import datetime, timedelta, timezone

import asyncpg

from ..common.stores import db

REASONS = ["late_delivery", "missing_item", "wrong_item", "bad_quality", "not_delivered", "cancelled_by_restaurant"]
WINDOW = timedelta(hours=48)
AUTO_LIMIT_INR = 1000
MAX_REFUNDS_30D = 3


def _orders(now: datetime):
    h, m = lambda x: timedelta(hours=x), lambda x: timedelta(minutes=x)
    #     id, customer, name, phone, restaurant, items, status, placed, promised after, delivered after
    raw = [
        ("TOM-1001", "cust_1", "Asha Rao", "9876543210", "Biryani House", [("Chicken biryani", 320), ("Raita", 60)], "delivered", h(5), m(40), m(125)),
        ("TOM-1002", "cust_1", "Asha Rao", "9876543210", "Dosa Corner", [("Masala dosa", 140), ("Filter coffee", 60), ("Vada", 80)], "delivered", h(20), m(35), m(33)),
        ("TOM-1003", "cust_1", "Asha Rao", "9876543210", "Pizza Point", [("Farmhouse pizza", 450)], "delivered", h(120), m(45), m(50)),
        ("TOM-2001", "cust_2", "Vikram Shah", "9123456780", "Tandoor Nights", [("Party platter", 1850)], "cancelled_by_restaurant", h(3), m(60), None),
        ("TOM-2002", "cust_2", "Vikram Shah", "9123456780", "Green Bowl", [("Paneer salad", 260), ("Cold-pressed juice", 120)], "delivered", h(10), m(30), m(28)),
        ("TOM-3001", "cust_3", "Meera Iyer", "9988776655", "Momo Hut", [("Veg momos", 160), ("Thukpa", 210)], "out_for_delivery", h(3), m(40), None),
        ("TOM-3002", "cust_3", "Meera Iyer", "9988776655", "Curry Leaf", [("Thali", 240)], "delivered", h(26), m(40), m(85)),
    ]
    for i, c, n, p, r, items, st, ago, prom, deliv in raw:
        placed = now - ago
        yield (i, c, n, p, r, [{"name": a, "price_inr": b} for a, b in items], sum(b for _, b in items), st, placed, placed + prom,
               placed + deliv if deliv else None)


async def reset():
    """Restore the demo orders, dated relative to now, and clear refunds."""
    pool = await db()
    async with pool.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(727275)")
        await c.execute("TRUNCATE shop.refunds, shop.escalations, shop.orders CASCADE")
        await c.executemany("INSERT INTO shop.orders (id,customer_id,customer_name,phone,restaurant,items,total_inr,status,placed_at,promised_at,"
                            "delivered_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)", list(_orders(datetime.now(timezone.utc))))


async def ensure_fresh():
    newest = await (await db()).fetchval("SELECT max(placed_at) FROM shop.orders")
    if newest is None or datetime.now(timezone.utc) - newest > timedelta(hours=20):
        await reset()


async def _order(customer: str, order_id: str):
    # The customer id comes from the session, not from the model, so one customer can never reach another's order.
    return await (await db()).fetchrow("SELECT * FROM shop.orders WHERE id=$1 AND customer_id=$2", (order_id or "").strip().upper(), customer)


def _view(o) -> dict:
    late = None
    if o["delivered_at"]:
        late = max(0, round((o["delivered_at"] - o["promised_at"]).total_seconds() / 60))
    return {"order_id": o["id"], "restaurant": o["restaurant"], "items": o["items"], "total_inr": float(o["total_inr"]), "status": o["status"],
            "minutes_late": late, "hours_since_delivery": round((datetime.now(timezone.utc) - o["delivered_at"]).total_seconds() / 3600, 1)
            if o["delivered_at"] else None, "phone": o["phone"]}


async def list_orders(customer: str) -> dict:
    rows = await (await db()).fetch("SELECT * FROM shop.orders WHERE customer_id=$1 ORDER BY placed_at DESC LIMIT 10", customer)
    return {"orders": [{k: v for k, v in _view(o).items() if k in ("order_id", "restaurant", "items", "total_inr", "status", "minutes_late")} for o in rows]}


async def get_order(customer: str, order_id: str) -> dict:
    o = await _order(customer, order_id)
    return _view(o) if o else {"error": "No such order on this customer's account."}


async def decide(customer: str, order_id: str, reason: str, item: str | None = None) -> dict:
    """The refund policy. Returns a decision: approve (with an amount), deny or escalate."""
    o = await _order(customer, order_id)
    if not o:
        return {"decision": "deny", "why": "No such order on this customer's account."}
    if reason not in REASONS:
        return {"decision": "deny", "why": f"reason must be one of {REASONS}"}
    pool, now, total = await db(), datetime.now(timezone.utc), float(o["total_inr"])
    if r := await pool.fetchrow("SELECT amount_inr FROM shop.refunds WHERE order_id=$1", o["id"]):
        return {"decision": "deny", "why": f"This order was already refunded ₹{float(r['amount_inr']):g}."}
    if reason == "cancelled_by_restaurant":
        if o["status"] != reason:
            return {"decision": "deny", "why": f"The order was not cancelled. Its status is {o['status']}."}
        amount, why = total, "The restaurant cancelled, so the full amount is due."
    elif reason == "not_delivered":
        if o["delivered_at"]:
            return {"decision": "escalate", "why": "Our records show it was delivered, so a person has to check."}
        if (now - o["promised_at"]) < timedelta(minutes=60):
            return {"decision": "deny", "why": "It is still on the way and less than 60 minutes late."}
        amount, why = total, "More than 60 minutes late and still not delivered."
    else:
        if not o["delivered_at"]:
            return {"decision": "deny", "why": f"The order has not been delivered. Its status is {o['status']}."}
        if now - o["delivered_at"] > WINDOW:
            return {"decision": "deny", "why": "Claims close 48 hours after delivery."}
        if reason == "late_delivery":
            late = (o["delivered_at"] - o["promised_at"]).total_seconds() / 60
            if late < 30:
                return {"decision": "deny", "why": f"It arrived {max(0, round(late))} minutes late. Refunds start at 30 minutes."}
            pct = 50 if late >= 60 else 20
            amount, why = round(total * pct / 100), f"It arrived {round(late)} minutes late, which refunds {pct}%."
        else:
            hits = [i for i in o["items"] if item and (item.lower() in i["name"].lower() or i["name"].lower() in item.lower())]
            if len(hits) != 1:
                return {"decision": "need_item", "why": "Which item was affected?", "items": [i["name"] for i in o["items"]]}
            amount, why = hits[0]["price_inr"], f"The price of {hits[0]['name']}."
    if amount > AUTO_LIMIT_INR:
        return {"decision": "escalate", "why": f"₹{amount:g} is above the ₹{AUTO_LIMIT_INR} automatic limit.", "amount_inr": amount}
    recent = await pool.fetchval("SELECT count(*) FROM shop.refunds r JOIN shop.orders o ON o.id=r.order_id WHERE o.customer_id=$1 "
                                 "AND r.at > now() - interval '30 days'", customer)
    if recent >= MAX_REFUNDS_30D:
        return {"decision": "escalate", "why": "This customer has had several recent refunds.", "amount_inr": amount}
    return {"decision": "approve", "amount_inr": amount, "why": why}


async def issue_refund(customer: str, session: str, order_id: str, reason: str, item: str | None = None) -> dict:
    d = await decide(customer, order_id, reason, item)
    if d["decision"] != "approve":
        return {"refunded": False, **d}
    try:
        await (await db()).execute("INSERT INTO shop.refunds (order_id,amount_inr,reason,session_id) VALUES ($1,$2::float8::numeric,$3,$4)",
                                   order_id.strip().upper(), float(d["amount_inr"]), reason, session)
    except asyncpg.UniqueViolationError:
        return {"refunded": False, "decision": "deny", "why": "This order was already refunded."}
    return {"refunded": True, "amount_inr": d["amount_inr"], "why": d["why"], "arrives": "3 to 5 business days, to the original payment method"}


async def escalate(customer: str, session: str, order_id: str | None, summary: str) -> dict:
    o = await _order(customer, order_id) if order_id else None
    n = await (await db()).fetchval("INSERT INTO shop.escalations (order_id,summary,session_id) VALUES ($1,$2,$3) RETURNING id",
                                    o["id"] if o else None, summary[:1000], session)
    return {"escalated": True, "ticket": f"ESC-{n}", "reply_within": "4 hours"}
