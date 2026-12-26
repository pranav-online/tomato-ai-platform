import json
import time
from concurrent.futures import ThreadPoolExecutor

import openai
import pytest

from conftest import BASE, Client

TOOLS = [{"type": "function", "function": {"name": "get_weather", "description": "w", "parameters": {
    "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]
SCHEMA = {"type": "json_schema", "json_schema": {"name": "p", "schema": {"type": "object", "properties": {
    "name": {"type": "string"}, "age": {"type": "integer"}}, "required": ["name", "age"], "additionalProperties": False}}}
CHAOS = {"X-Tomato-Chaos": "fail-provider=mock-alpha"}


def sdk(c):
    return openai.OpenAI(base_url=BASE + "/v1", api_key=c.key, max_retries=0)


# ---- M1 gateway, through the official OpenAI SDK ----

def test_sdk_chat_and_stream(team, trace):
    c = sdk(team())
    r = c.chat.completions.create(model="auto", messages=[{"role": "user", "content": "hello sdk"}])
    assert r.choices[0].message.content == "Echo: hello sdk" and r.usage.total_tokens > 0
    chunks = list(c.chat.completions.create(model="auto", stream=True, stream_options={"include_usage": True},
                                            messages=[{"role": "user", "content": "stream this please"}]))
    assert "".join(x.choices[0].delta.content or "" for x in chunks if x.choices) == "Echo: stream this please"
    assert chunks[0].choices[0].delta.role == "assistant" and chunks[-1].usage.completion_tokens > 0
    assert sum(1 for x in chunks if x.choices and x.choices[0].finish_reason) == 1


def test_sdk_tools_round_trip(team):
    c, msgs = sdk(team()), [{"role": "user", "content": "weather in Delhi?"}]
    m = c.chat.completions.create(model="auto", messages=msgs, tools=TOOLS).choices[0]
    assert m.finish_reason == "tool_calls" and json.loads(m.message.tool_calls[0].function.arguments) == {"city": "Delhi"}
    msgs += [m.message, {"role": "tool", "tool_call_id": m.message.tool_calls[0].id, "content": "31C"}]
    assert "31C" in c.chat.completions.create(model="auto", messages=msgs, tools=TOOLS).choices[0].message.content
    name, args = "", ""
    for x in c.chat.completions.create(model="auto", stream=True, messages=msgs[:1], tools=TOOLS):
        for t in (x.choices[0].delta.tool_calls or []) if x.choices else []:
            name += t.function.name or ""
            args += t.function.arguments or ""
    assert name == "get_weather" and json.loads(args) == {"city": "Delhi"}


@pytest.mark.parametrize("body,param", [
    ({"messages": []}, "messages"), ({"messages": "hi"}, "messages"), ({"messages": [{"role": "boss", "content": "x"}]}, "messages[0].role"),
    ({"max_tokens": 0}, "max_tokens"), ({"temperature": 9}, "temperature"), ({"response_format": {"type": "xml"}}, "response_format")])
def test_bad_input_is_400(team, body, param):
    r = team().chat(**body)
    assert r.status_code == 400 and r.json()["error"]["param"] == param


def test_auth(team):
    c = team()
    for h in ({}, {"authorization": "Bearer nope"}, {"authorization": "Basic x"}):
        r = c.http.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "x"}]}, headers=h)
        assert r.status_code == 401 and r.json()["error"]["code"]
    assert c.http.post("/v1/chat/completions", content=b"{oops", headers={"authorization": f"Bearer {c.key}"}).status_code == 400


# ---- M2 routing and resilience ----

def test_policies(team, mock):
    c = team()
    pick = lambda p: c.chat(model=p, headers={"x-tomato-no-cache": "1"}).headers["x-tomato-model"]
    got = {p: pick(p) for p in ("fastest", "cheapest", "best", "whatever")}
    assert got == {"cheapest": "alpha-mini", "best": "alpha-max", "fastest": "beta-fast", "whatever": "alpha-mini"}
    # "fastest" follows live measurements, not the configured guess
    mock.set("mock-beta", delay_ms=600)
    for _ in range(8):
        pick("beta-fast")
    assert pick("fastest") != "beta-fast"


@pytest.mark.parametrize("provider", ["mock-alpha", "mock-beta"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", ["auto", "alpha-max", "beta-fast"])
def test_chaos_still_succeeds(team, provider, stream, model):
    r = team().chat("hi", model=model, stream=stream, headers={"x-tomato-chaos": f"fail-provider={provider}"})
    text = r.json()["choices"][0]["message"]["content"] if not stream else "".join(
        json.loads(l[6:])["choices"][0]["delta"].get("content", "") for l in r.text.splitlines() if l.startswith("data: {"))
    assert r.status_code == 200 and text == "Echo: hi"
    assert r.headers["x-tomato-provider"] != provider


@pytest.mark.parametrize("mode", ["500", "429", "timeout", "400"])
@pytest.mark.parametrize("stream", [False, True])
def test_real_failures_fall_back(team, mock, trace, mode, stream):
    mock.set("mock-alpha", mode=mode)
    r = team().chat("hi", stream=stream)
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-beta" and r.headers["x-tomato-fallback"] == "true"
    t = trace(r)
    assert t["fallback"] and t["attempts"][-1]["result"] == "ok" and t["attempts"][0]["provider"] == "mock-alpha"


def test_everything_down_is_a_clean_502(team, mock):
    mock.set("mock-alpha", mode="500")
    mock.set("mock-beta", mode="500")
    r = team().chat("hi")
    assert r.status_code == 502 and r.json()["error"]["code"] == "providers_unavailable"


def test_breaker_opens_skips_probes_and_closes(team, mock, trace, admin):
    c, nc = team(), {"x-tomato-no-cache": "1"}
    state = lambda: {m["name"]: m["state"] for m in admin.get("/models").json()}["alpha-mini"]
    mock.set("mock-alpha", mode="500")
    for _ in range(4):
        assert c.chat("hi", headers=nc).status_code == 200
    assert state() == "open"
    t = trace(c.chat("hi", headers=nc))
    assert t["attempts"][0]["result"] == "skipped" and t["attempts"][0]["breaker"] == "open"
    time.sleep(2.1)
    assert state() == "half-open"
    t = trace(c.chat("hi", headers=nc))         # probe fails, so it reopens for twice as long
    assert t["attempts"][0]["breaker"] == "half-open" and t["attempts"][0]["result"] == "server" and state() == "open"
    mock.set("mock-alpha", mode="ok")
    time.sleep(4.1)
    r = c.chat("hi", headers=nc)
    assert r.headers["x-tomato-model"] == "alpha-mini" and state() == "closed"


def test_chaos_never_opens_the_shared_breaker(team, admin, trace):
    c = team()
    for _ in range(8):
        assert c.chat("hi", headers=CHAOS).status_code == 200
    assert any(a["result"] == "skipped" for a in trace(c.chat("hi", headers=CHAOS))["attempts"])
    assert all(m["state"] == "closed" for m in admin.get("/models").json())
    assert c.chat("hi").headers["x-tomato-provider"] == "mock-alpha"


def test_chaos_on_each_provider_in_turn_always_succeeds(team):
    """Regression: breakers opened by failing one provider used to block the other provider's turn."""
    c = team()
    for i in range(40):
        p = ("mock-alpha", "mock-beta")[(i // 3) % 2]
        r = c.chat(f"round {i}", stream=i % 2 == 0, headers={"x-tomato-chaos": f"fail-provider={p}"})
        assert r.status_code == 200 and r.headers["x-tomato-provider"] != p


def test_skipped_model_is_tried_before_giving_up(team, mock, admin):
    c, nc = team(), {"x-tomato-no-cache": "1"}
    mock.set("mock-beta", mode="500")
    for _ in range(5):
        c.chat("hi", model="beta-fast", headers=nc)     # opens beta-fast's breaker
    assert {m["name"]: m["state"] for m in admin.get("/models").json()}["beta-fast"] == "open"
    mock.set("mock-beta", mode="ok")                    # it recovers just as the other provider dies
    mock.set("mock-alpha", mode="500")
    r = c.chat("hi", headers=nc)
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-beta"


def test_stream_cut_midway_is_reported_and_billed(team, mock, trace):
    mock.set("mock-alpha", mode="cut")
    r = team().chat("a fairly long message so there are several chunks to send", stream=True)
    assert "stream_interrupted" in r.text and "[DONE]" not in r.text
    t = trace(r)
    assert t["status"] == "error" and t["usage_estimated"] and t["completion_tokens"] > 0


# ---- M3 budgets and limits ----

def test_rpm(team):
    c = team(rpm=3)
    codes = [c.chat(f"m{i}").status_code for i in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    r = c.chat("x")
    assert r.json()["error"]["code"] == "rate_limit_exceeded" and int(r.headers["retry-after"]) >= 1


def test_budget_blocks_with_a_clear_429(team):
    c, codes = team(budget_inr=0.002), []
    for i in range(12):
        codes.append((r := c.chat(f"question number {i} about nothing")).status_code)
    assert codes[0] == 200 and codes[-1] == 429 and r.json()["error"]["code"] == "budget_exceeded"
    assert team(budget_inr=0).chat("x").status_code == 429


def test_concurrent_burst_cannot_overspend(team, mock, admin):
    mock.set("mock-alpha", delay_ms=300)
    c = team(budget_inr=0.2)
    with ThreadPoolExecutor(40) as ex:
        rs = list(ex.map(lambda i: c.chat(f"burst {i}", max_tokens=1000), range(40)))
    ok = [r for r in rs if r.status_code == 200]
    assert ok and len(ok) < 40 and {r.status_code for r in rs} == {200, 429}
    assert sum(float(r.headers["x-tomato-cost-inr"]) for r in ok) <= 0.2
    mock.set("mock-alpha", delay_ms=0)
    assert c.chat("after the burst").status_code == 200       # reservations were released


def test_accounting_matches_the_provider(team, trace, admin):
    c = team()
    tid, total = None, 0
    for i in range(3):
        r = c.chat(f"count me {i}")
        total += r.json()["usage"]["total_tokens"]
        t = trace(r)
        assert (t["prompt_tokens"], t["completion_tokens"]) == (r.json()["usage"]["prompt_tokens"], r.json()["usage"]["completion_tokens"])
        assert t["cost_inr"] == pytest.approx((t["prompt_tokens"] * .10 + t["completion_tokens"] * .40) / 1e6 * 92.3, abs=1e-7)
        tid = t["team_id"]
    s = c.chat("streamed count", stream=True)
    st = trace(s)
    total += st["prompt_tokens"] + st["completion_tokens"]
    assert not st["usage_estimated"]
    assert admin.get(f"/teams/{tid}").json()["used"]["tokens"] == total


# ---- M4 semantic cache ----

def test_cache_paraphrase_hit_isolation_and_lookalikes(team):
    a, b = team(), team()
    q = "How do I reset my password?"
    assert a.chat(q).headers["x-tomato-cache"] == "miss"
    time.sleep(0.4)
    hit = a.chat("What are the steps to reset my password?")
    assert hit.headers["x-tomato-cache"] == "hit" and float(hit.headers["x-tomato-cache-similarity"]) > 0.88
    assert hit.json()["choices"][0]["message"]["content"] == f"Echo: {q}" and hit.json()["usage"]["total_tokens"] == 0
    assert "[DONE]" in a.chat(q, stream=True).text
    assert b.chat(q).headers["x-tomato-cache"] == "miss"                       # another team
    assert a.chat("How do I not reset my password?").headers["x-tomato-cache"] == "miss"
    sys = [{"role": "system", "content": "You are a pirate"}, {"role": "user", "content": q}]
    assert a.chat(messages=sys).headers["x-tomato-cache"] == "miss"            # another system prompt
    assert a.chat(q, model="beta-fast").headers["x-tomato-cache"] == "miss"    # another model


def test_cache_skips_what_it_must(team):
    c = team()
    for q, why in (("what is the weather today", "time-sensitive"), ("call 9876543210 about it", "pii")):
        assert why in c.chat(q).headers["x-tomato-cache"]
    assert "tools" in c.chat("weather", tools=TOOLS).headers["x-tomato-cache"]
    assert "requested" in c.chat("hi", headers=CHAOS).headers["x-tomato-cache"]


def test_cache_ttl_and_threshold_are_configurable(admin):
    t = admin.post("/teams", json={"name": f"ttl-{time.time()}", "cache_ttl_s": 1, "cache_threshold": 0.99}).json()["id"]
    c = Client(admin.post(f"/teams/{t}/keys", json={}).json()["api_key"])
    c.chat("Explain photosynthesis in simple terms")
    time.sleep(0.3)
    assert c.chat("Explain photosynthesis in simple terms").headers["x-tomato-cache"] == "hit"
    assert c.chat("Can you explain photosynthesis simply?").headers["x-tomato-cache"] == "miss"
    time.sleep(1.2)
    assert c.chat("Explain photosynthesis in simple terms").headers["x-tomato-cache"] == "miss"


# ---- M5 guardrails ----

def test_pii_never_reaches_provider_or_trace(team, mock, trace):
    secret = ["9876543210", "asha@example.com", "1234 5678 9012", "ABCDE1234F"]
    text = "I am at {}, {}, aadhaar {}, pan {}".format(*secret)
    msgs = [{"role": "system", "content": f"Customer phone 9876543210"}, {"role": "user", "content": [{"type": "text", "text": text}]},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                "name": "f", "arguments": '{"phone": "9876543210"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"email": "asha@example.com"}'}, {"role": "user", "content": text}]
    r = team().chat(messages=msgs)
    sent, seen = json.dumps(mock.log()), json.dumps(trace(r))
    assert r.status_code == 200
    for s in secret:
        assert s not in sent and s not in seen and s not in r.text
    assert "PHONE_REDACTED" in sent and trace(r)["redactions"]["PHONE"] == 4


def test_blocked_topics(team, mock):
    c = team(blocked_topics=["politics", "medical advice"])
    for q in ("Who should I vote for in the election?", "What dosage of paracetamol should I take?", "FORBIDDEN question on parties and candidates"):
        r = c.chat(q)
        assert r.status_code == 400 and r.json()["error"]["code"] == "content_policy_violation", q
    assert all("vote" not in json.dumps(x) for x in mock.log())
    assert c.chat("How do I get a refund?").status_code == 200
    assert c.chat("vote for me", stream=True).status_code == 400


def test_schema_is_repaired_once(team, mock, trace):
    r = team().chat("BADJSON please", response_format=SCHEMA)
    assert json.loads(r.json()["choices"][0]["message"]["content"]) == {"name": "Asha", "age": 30}
    assert len(mock.log()) == 2 and trace(r)["repaired"]
    assert "not of type 'integer'" in json.dumps(mock.log()[1])


def test_schema_failure_and_streaming(team, mock):
    r = team().chat("NEVERVALID", response_format=SCHEMA)
    assert r.status_code == 502 and r.json()["error"]["code"] == "schema_validation_failed" and len(mock.log()) == 2
    s = team().chat("BADJSON", response_format=SCHEMA, stream=True)
    text = "".join(json.loads(l[6:])["choices"][0]["delta"].get("content", "") for l in s.text.splitlines() if l.startswith("data: {"))
    assert json.loads(text) == {"name": "Asha", "age": 30}
    bad = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "banana"}}}
    assert team().chat("x", response_format=bad).json()["error"]["code"] == "invalid_schema"


# ---- M6 prompts and evals ----

def test_prompt_promotion_without_deploy(admin, team):
    name = f"p{time.time_ns()}"
    pid = admin.post("/prompts", json={"name": name, "template": "Be brief, {{who}}."}).json()["id"]
    c = team()
    use = lambda **k: c.chat("hi", tomato_prompt={"name": name, "variables": {"who": "Asha"}, **k})
    assert use().json()["error"]["code"] == "prompt_not_live"
    admin.post(f"/prompts/{pid}/promote", json={"version": 1})
    time.sleep(0.2)
    assert use().headers["x-tomato-prompt"] == f"{name}@1"
    admin.post(f"/prompts/{pid}/versions", json={"template": "Be long, {{who}}, about {{topic}}."})
    assert use().headers["x-tomato-prompt"] == f"{name}@1"
    admin.post(f"/prompts/{pid}/promote", json={"version": 2})
    time.sleep(0.2)
    assert use().json()["error"]["code"] == "missing_variables"
    assert use(variables={"who": "a", "topic": "b"}).headers["x-tomato-prompt"] == f"{name}@2"


def test_eval_compares_versions_and_models(admin):
    pid = next(p["id"] for p in admin.get("/prompts").json() if p["name"] == "ticket-classifier")
    did = next(d["id"] for d in admin.get("/datasets").json() if d["name"] == "refund-tickets")
    run = admin.post("/evals", json={"prompt_id": pid, "dataset_id": did, "versions": [1, 2], "models": ["alpha-mini", "beta-fast"]}).json()["id"]
    for _ in range(150):
        r = admin.get(f"/evals/{run}").json()
        if r["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    assert r["status"] == "done" and len(r["summary"]) == 4 and all(s["items"] == 20 and s["errors"] == 0 for s in r["summary"])
    acc = {(s["version"], s["model"]): s["accuracy"] for s in r["summary"]}
    assert acc[2, "alpha-mini"] > acc[1, "alpha-mini"]
    assert all(s["cost_inr"] > 0 and s["p50_ms"] > 0 for s in r["summary"])


# ---- M7 observability, admin access ----

def test_dashboard_and_access(admin, team, trace):
    c = team()
    t = trace(c.chat("for the dashboard"))
    o = admin.get("/overview", params={"hours": 1, "team_id": t["team_id"]}).json()
    assert o["total"]["requests"] == 1 and o["teams"][0]["cost_inr"] == pytest.approx(t["cost_inr"]) and o["total"]["p95_ms"] > 0
    assert t["overhead_ms"] < t["latency_ms"]
    assert admin.get("/teams", headers={"authorization": "Bearer viewer"}).status_code == 200
    assert admin.post("/teams", json={"name": "x"}, headers={"authorization": "Bearer viewer"}).status_code == 403
    assert admin.get("/teams", headers={"authorization": "Bearer bad"}).status_code == 401


def test_changes_apply_at_once(admin, team, trace):
    t = admin.post("/teams", json={"name": f"live-{time.time()}"}).json()["id"]
    k = admin.post(f"/teams/{t}/keys", json={"rpm": 100}).json()
    c = Client(k["api_key"])
    assert c.chat("hi").headers["x-tomato-model"] == "alpha-mini"
    admin.put(f"/teams/{t}", json={"name": f"live-{time.time()}", "policy": "best"})
    admin.post(f"/teams/{t}/routes", json={"name": "support-chat", "policy": "cheapest", "models": ["beta-fast"]})
    time.sleep(0.2)
    assert c.chat("hello again friend").headers["x-tomato-model"] == "alpha-max"
    assert c.chat("one more", model="support-chat").headers["x-tomato-model"] == "beta-fast"
    admin.delete(f"/keys/{k['id']}")
    time.sleep(0.2)
    assert c.chat("hi").status_code == 401


# ---- M8 agent ----

def agent(msg, **kw):
    import httpx2 as httpx
    r = httpx.post(BASE + "/agent/chat", json={"message": msg, **kw}, timeout=30)
    assert r.status_code == 200, r.text
    return r.json()


def test_agent_refunds_once_and_traces(admin, mock, trace):
    import httpx2 as httpx
    httpx.post(BASE + "/agent/reset")
    r = agent("My order TOM-1001 came very late", chaos="mock-alpha")
    assert "₹190" in r["reply"]
    assert "9876543210" not in json.dumps(mock.log())
    trace(r["steps"][-1]["trace_id"])
    ts = admin.get("/traces", params={"session_id": r["session_id"]}).json()
    assert len(ts) == 4 and all(t["team"] == "refund-agent" and t["fallback"] for t in ts)
    assert "already refunded" in agent("TOM-1001 was late, refund me again")["reply"]


def test_agent_rules_hold():
    assert "33" not in agent("TOM-1002 was late")["reply"] and "can't refund" in agent("TOM-1002 was late")["reply"]
    assert "No such order" in agent("TOM-2002 was late", customer_id="cust_1")["reply"]
    assert "ESC-" in agent("TOM-2001 was cancelled", customer_id="cust_2")["reply"]


# ---- extras ----

def test_shadow_and_ab(admin, team, trace):
    t = admin.post("/teams", json={"name": f"sh-{time.time()}", "shadow_model": "beta-fast", "shadow_pct": 100, "cache_enabled": False}).json()["id"]
    c = Client(admin.post(f"/teams/{t}/keys", json={"rpm": 500}).json()["api_key"])
    r = c.chat("shadow me")
    for _ in range(40):
        if s := trace(r)["shadows"]:
            break
        time.sleep(0.1)
    assert s[0]["model"] == "beta-fast" and s[0]["shadow_similarity"] == pytest.approx(1, abs=1e-3)
    assert any(x["shadow_model"] == "beta-fast" for x in admin.get("/shadow").json())
    e = admin.post("/experiments", json={"name": f"ab-{time.time()}", "team_id": t, "a_model": "alpha-mini", "b_model": "beta-fast"}).json()["id"]
    time.sleep(0.2)
    arms = [c.chat("hi", headers={"x-tomato-session": f"s{i % 20}"}) for i in range(40)]
    assert [a.headers["x-tomato-variant"] for a in arms[:20]] == [a.headers["x-tomato-variant"] for a in arms[20:]]
    assert {a.headers["x-tomato-variant"]: a.headers["x-tomato-model"] for a in arms} == {"a": "alpha-mini", "b": "beta-fast"}
    trace(arms[-1])
    c.http.post("/v1/feedback", json={"trace_id": arms[0].headers["x-tomato-trace-id"], "score": 1}, headers={"authorization": f"Bearer {c.key}"})
    m = next(x for x in admin.get("/experiments").json() if x["id"] == e)["metrics"]
    assert sum(x["requests"] for x in m) == 40 and sum(x["feedback_count"] for x in m) == 1
    admin.delete(f"/experiments/{e}")


def test_mcp(team, trace):
    import asyncio

    import httpx2 as httpx
    trace(team().chat("spend something"))

    def call(method, params=None, token="viewer"):
        return httpx.post(BASE + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                          headers={"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream"})
    assert call("tools/list", token="bad").status_code == 401
    assert "spend_by_team" in call("tools/list").text
    out = json.loads(call("tools/call", {"name": "spend_by_team", "arguments": {"period": "today"}}).json()["result"]["content"][0]["text"])
    assert out["teams"][0]["spend_inr"] >= out["teams"][-1]["spend_inr"] and out["total"]["requests"] > 0
