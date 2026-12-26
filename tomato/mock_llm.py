"""Fake OpenAI-compatible providers for development, tests and the load test.

/{name}/v1/chat/completions behaves like a provider. POST /_control/{name} makes it misbehave:
{"mode": "ok|500|429|400|timeout|cut", "delay_ms": 0, "chunks": 8, "chunk_ms": 0}. GET /_log returns what it was sent.
"""
import asyncio
import json
import re
import time
from collections import deque

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
DEFAULT = {"mode": "ok", "delay_ms": 0, "chunks": 8, "chunk_ms": 0}
control: dict[str, dict] = {}
log: deque = deque(maxlen=500)


def toks(x) -> int:
    return max(1, len(re.findall(r"\w+|[^\w\s]", x if isinstance(x, str) else json.dumps(x))))


def tool(name, **args):
    return {"id": f"call_{time.time_ns()}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def refund_agent(messages):
    """Scripted stand-in for an LLM, enough to walk the refund flow."""
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    text = messages[last_user]["content"].lower()
    done = [json.loads(m["content"]) for m in messages[last_user + 1:] if m["role"] == "tool"]
    ids = [x for m in messages if m["role"] == "user" for x in re.findall(r"TOM-\d+", m["content"], re.I)]
    reason = next((r for w, r in (("cancel", "cancelled_by_restaurant"), ("missing", "missing_item"), ("wrong", "wrong_item"), ("cold", "bad_quality"),
                                  ("never", "not_delivered"), ("late", "late_delivery")) if w in text), None)
    if not ids:
        return (None, [tool("list_orders")]) if not done else ("Which order is this about?", None)
    item = next((w for w in ("raita", "coffee", "vada", "biryani") if w in text), None)
    claim = {"order_id": ids[-1].upper(), "reason": reason, **({"item": item} if item else {})}
    if not done:
        return None, [tool("get_order", order_id=claim["order_id"])]
    if not reason or "error" in done[0]:
        return done[0].get("error") or "What went wrong with the order?", None
    if len(done) == 1:
        return None, [tool("check_refund", **claim)]
    if len(done) == 2:
        d = done[1]["decision"]
        if d == "approve":
            return None, [tool("issue_refund", **claim)]
        if d == "escalate":
            return None, [tool("escalate_to_human", order_id=claim["order_id"], summary=done[1]["why"])]
        return f"I can't refund this. {done[1]['why']}", None
    r = done[2]
    if r.get("refunded"):
        return f"Done. ₹{r['amount_inr']} is on its way. {r['why']}", None
    return f"I've passed this to a colleague. Ticket {r.get('ticket')}.", None


LABELS = [("late_delivery", ("late", "hour")), ("missing_item", ("missing", "forgot", "didn't get the")), ("wrong_item", ("wrong", "instead")),
          ("duplicate_charge", ("twice", "two times", "double")), ("bad_quality", ("cold", "stale", "burnt", "smell"))]


def sample(system):
    """An object that fits the schema the gateway put in the prompt."""
    m = re.search(r"JSON Schema:\n(\{.*\})", system, re.S)
    schema = json.JSONDecoder().raw_decode(m.group(1))[0] if m else {}
    by_type = {"string": "text", "integer": 30, "number": 1.5, "boolean": True, "array": [], "object": {}}
    return {k: (v.get("enum") or [by_type.get(v.get("type"), "text")])[0] for k, v in schema.get("properties", {}).items()} or {"ok": True}


def answer(body):
    msgs = body["messages"]
    system = " ".join(str(m["content"]) for m in msgs if m["role"] == "system")
    user = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
    user = user if isinstance(user, str) else " ".join(p.get("text", "") for p in user)
    if "content policy classifier" in system:
        d = json.loads(user)
        return json.dumps({"topic": d["blocked_topics"][0] if "FORBIDDEN" in d["message"] else None}), None
    names = [t["function"]["name"] for t in body.get("tools") or []]
    if "issue_refund" in names:
        return refund_agent(msgs)
    if names and msgs[-1]["role"] == "user":
        return None, [tool(names[0], city="Delhi")]
    if msgs[-1]["role"] == "tool":
        return f"The tool said: {msgs[-1]['content']}", None
    if (body.get("response_format") or {}).get("type") == "json_object":
        if "failed validation" in user and "NEVERVALID" not in json.dumps(msgs):
            return '{"name": "Asha", "age": 30}', None
        if "BADJSON" in user or "NEVERVALID" in json.dumps(msgs):
            return '```json\n{"name": "Asha", "age": "thirty"}\n```', None
        return json.dumps(sample(system)), None
    if "support tickets" in system:
        label = next((l for l, ws in LABELS if any(w in user.lower() for w in ws)), "other")
        return (label if "Reply with the label only" in system else f"This looks like {label.replace('_', ' ')}."), None
    return f"Echo: {user}", None


@app.post("/_control/{name}")
async def set_control(name: str, req: Request):
    control[name] = {**DEFAULT, **await req.json()}
    return control[name]


@app.post("/_reset")
async def reset():
    control.clear()
    log.clear()
    return {}


@app.get("/_log")
async def get_log():
    return list(log)


@app.post("/{name}/v1/chat/completions")
async def chat(name: str, req: Request):
    body = await req.json()
    c = control.get(name, DEFAULT)
    log.append({"provider": name, "body": body})
    if c["delay_ms"]:
        await asyncio.sleep(c["delay_ms"] / 1000)
    if c["mode"] == "timeout":
        await asyncio.sleep(60)
    if c["mode"] in ("500", "400"):
        return JSONResponse({"error": {"message": f"mock {c['mode']}"}}, int(c["mode"]))
    if c["mode"] == "429":
        return JSONResponse({"error": {"message": "mock rate limit"}}, 429, {"retry-after": "1"})
    text, calls = answer(body)
    p, q = toks(body["messages"]), toks(text or calls)
    usage = {"prompt_tokens": p, "completion_tokens": q, "total_tokens": p + q}
    base = {"id": "mock-1", "created": int(time.time()), "model": body["model"]}
    end = "tool_calls" if calls else "stop"
    if not body.get("stream"):
        return {**base, "object": "chat.completion", "usage": usage, "choices": [
            {"index": 0, "message": {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}, "finish_reason": end}]}

    async def gen():
        ev = lambda d, f=None, **k: "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": d, "finish_reason": f}], **k}) + "\n\n"
        yield ev({"role": "assistant", "content": ""})
        if calls:
            for i, t in enumerate(calls):
                a = t["function"]["arguments"]
                yield ev({"tool_calls": [{**t, "index": i, "function": {"name": t["function"]["name"], "arguments": ""}}]})
                for part in (a[:len(a) // 2], a[len(a) // 2:]):
                    yield ev({"tool_calls": [{"index": i, "function": {"arguments": part}}]})
        else:
            size = max(1, -(-len(text) // c["chunks"]))
            for n, i in enumerate(range(0, len(text), size)):
                if c["mode"] == "cut" and n == 2:
                    return
                yield ev({"content": text[i:i + size]})
                if c["chunk_ms"]:
                    await asyncio.sleep(c["chunk_ms"] / 1000)
        yield ev({}, end)
        yield "data: " + json.dumps({**base, "choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")
