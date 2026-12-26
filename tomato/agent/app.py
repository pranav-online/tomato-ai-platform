"""Refund-resolution agent. It holds no provider keys: every LLM call goes through the gateway."""
import json
import logging
import uuid
from contextlib import asynccontextmanager

import aiohttp
from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, Field

from ..common import stores
from ..common.config import settings
from ..common.pii import redact_messages
from . import shop

log = logging.getLogger("tomato.agent")
router = APIRouter(prefix="/agent")
MAX_STEPS = 8
CUSTOMERS = {"cust_1": "Asha", "cust_2": "Vikram", "cust_3": "Meera"}


def _fn(name, description, props=None, required=()):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": props or {}, "required": list(required)}}}


_ORDER = {"order_id": {"type": "string", "description": "Like TOM-1001"}}
_CLAIM = {**_ORDER, "reason": {"type": "string", "enum": shop.REASONS},
          "item": {"type": "string", "description": "The affected item. Needed for missing_item, wrong_item and bad_quality."}}
TOOLS = [
    _fn("list_orders", "List this customer's recent orders. Use it when they have not given an order ID."),
    _fn("get_order", "Get one order: items, status and how late it was.", _ORDER, ["order_id"]),
    _fn("check_refund", "Check a claim against the refund policy without paying anything.", _CLAIM, ["order_id", "reason"]),
    _fn("issue_refund", "Pay the refund the policy allows. The amount is calculated for you.", _CLAIM, ["order_id", "reason"]),
    _fn("escalate_to_human", "Hand the case to a person.", {**_ORDER, "summary": {"type": "string"}}, ["summary"]),
]


async def run_tool(name: str, args: dict, customer: str, session: str) -> dict:
    a = {k: v for k, v in args.items() if isinstance(v, str)}
    try:
        if name == "list_orders":
            return await shop.list_orders(customer)
        if name == "get_order":
            return await shop.get_order(customer, a["order_id"])
        if name == "check_refund":
            return await shop.decide(customer, a["order_id"], a["reason"], a.get("item"))
        if name == "issue_refund":
            return await shop.issue_refund(customer, session, a["order_id"], a["reason"], a.get("item"))
        if name == "escalate_to_human":
            return await shop.escalate(customer, session, a.get("order_id"), a["summary"])
        return {"error": f"There is no tool called {name}."}
    except KeyError as e:
        return {"error": f"Missing argument: {e.args[0]}"}


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    customer_id: str = "cust_1"
    session_id: str | None = Field(None, max_length=100)
    chaos: str | None = Field(None, max_length=100, description="Provider to fail, to demonstrate fallback")


_http: aiohttp.ClientSession | None = None


def http() -> aiohttp.ClientSession:
    global _http
    if _http is None or _http.closed:
        _http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120))
    return _http


async def llm(messages, session, customer, chaos) -> tuple[dict, dict]:
    headers = {"authorization": f"Bearer {settings.agent_api_key}", "x-tomato-session": session}
    if chaos:
        headers["x-tomato-chaos"] = f"fail-provider={chaos}"
    body = {"model": "auto", "messages": messages, "tools": TOOLS, "temperature": 0, "max_tokens": 800,
            "tomato_prompt": {"name": "refund-agent", "variables": {"customer_name": CUSTOMERS[customer]}}}
    async with http().post(f"{settings.gateway_url}/v1/chat/completions", json=body, headers=headers) as r:
        data = await r.json(content_type=None)
        if r.status != 200:
            e = data.get("error", {})
            log.error("gateway %s: %s", r.status, e.get("message"))
            raise HTTPException(429 if r.status == 429 else 502, e.get("message") or "The AI gateway returned an error.")
        h = r.headers
        return data["choices"][0], {"trace_id": h.get("x-tomato-trace-id"), "provider": h.get("x-tomato-provider"), "model": h.get("x-tomato-model"),
                                    "fallback": h.get("x-tomato-fallback") == "true", "prompt": h.get("x-tomato-prompt"),
                                    "cost_inr": float(h.get("x-tomato-cost-inr", 0)), "tokens": data["usage"]["total_tokens"]}


@router.post("/chat")
async def chat(b: ChatIn):
    if b.customer_id not in CUSTOMERS:
        raise HTTPException(422, f"customer_id must be one of {', '.join(CUSTOMERS)}")
    await shop.ensure_fresh()
    pool = await stores.db()
    sid = b.session_id or "ses_" + uuid.uuid4().hex[:16]
    row = await pool.fetchrow("SELECT customer_id, messages FROM shop.sessions WHERE id=$1", sid)
    if row and row["customer_id"] != b.customer_id:
        raise HTTPException(403, "That conversation belongs to another customer.")
    messages = (row["messages"] if row else []) + [{"role": "user", "content": b.message}]
    steps, reply = [], None
    for _ in range(MAX_STEPS):
        choice, meta = await llm(messages, sid, b.customer_id, b.chaos)
        msg = choice["message"]
        messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
        steps.append({"type": "llm", **meta})
        if not msg.get("tool_calls"):
            reply = msg.get("content")
            break
        for call in msg["tool_calls"]:
            f = call.get("function", {})
            try:
                args = json.loads(f.get("arguments") or "{}")
                result = await run_tool(f.get("name"), args if isinstance(args, dict) else {}, b.customer_id, sid)
            except ValueError:
                args, result = f.get("arguments"), {"error": "The arguments were not valid JSON."}
            steps.append({"type": "tool", "name": f.get("name"), "args": args, "result": result})
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": json.dumps(result, ensure_ascii=False)})
    if not reply:
        ticket = await shop.escalate(b.customer_id, sid, None, f"The agent could not finish. Customer said: {b.message}")
        reply = f"I couldn't finish this one, so I've passed it to a colleague. Your ticket is {ticket['ticket']} and they'll reply within {ticket['reply_within']}."
        messages.append({"role": "assistant", "content": reply})
    # Stored conversations are redacted too.
    clean, _ = redact_messages(messages)
    await pool.execute("INSERT INTO shop.sessions (id,customer_id,messages) VALUES ($1,$2,$3) ON CONFLICT (id) DO UPDATE SET messages=$3, updated_at=now()",
                       sid, b.customer_id, clean[-60:] if clean[-60:][0]["role"] == "user" else clean)
    return {"session_id": sid, "reply": reply, "steps": steps}


@router.get("/customers")
async def customers():
    await shop.ensure_fresh()
    return [{"id": c, "name": n, "orders": (await shop.list_orders(c))["orders"]} for c, n in CUSTOMERS.items()]


@router.post("/reset")
async def reset():
    await shop.reset()
    return {"ok": True}


async def aclose():
    if _http and not _http.closed:
        await _http.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await stores.migrate()
    await shop.ensure_fresh()
    yield
    await aclose()
    await stores.close()


app = FastAPI(title="Tomato Refund Agent", lifespan=lifespan)
app.include_router(router)


@app.get("/healthz")
async def healthz():
    return {"ok": True}
