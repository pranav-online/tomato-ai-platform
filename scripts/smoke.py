"""Check a live deployment the way the graders might: python scripts/smoke.py https://your-app.onrender.com

Uses only the public contract. It makes about 25 small calls to your real providers.
"""
import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://localhost:8000"
failed = 0


def call(path, body=None, key=None, headers=None):
    h = {"content-type": "application/json", "user-agent": "tomato-smoke", **({"authorization": f"Bearer {key}"} if key else {}), **(headers or {})}
    req = urllib.request.Request(BASE + path, None if body is None else json.dumps(body).encode(), h)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.read().decode(), dict((k.lower(), v) for k, v in r.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict((k.lower(), v) for k, v in e.headers.items())


def chat(key, text, headers=None, **kw):
    return call("/v1/chat/completions", {"model": "auto", "messages": [{"role": "user", "content": text}], "max_tokens": 200, **kw}, key, headers)


def check(name, ok, detail=""):
    global failed
    failed += not ok
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"\n      {str(detail)[:400]}"))


def team(**kw):
    return json.loads(call("/api/eval/team", kw)[1])["api_key"]


s, t, _ = call("/healthz")
check("health, embeddings and two providers", s == 200 and json.loads(t)["embeddings"] and len(json.loads(t)["providers"]) >= 2, t)
providers = json.loads(call("/api/eval/providers")[1])["providers"]
k = team()
s, t, h = chat(k, "Reply with the single word: ready")
check("chat completion with token usage", s == 200 and json.loads(t)["choices"][0]["message"]["content"] and json.loads(t)["usage"]["total_tokens"] > 0, t)
s, t, _ = chat(k, "Count from 1 to 5", stream=True)
check("streaming", s == 200 and t.count("data: {") >= 1 and t.rstrip().endswith("[DONE]"), t)
tools = [{"type": "function", "function": {"name": "get_weather", "description": "Get the weather", "parameters": {
    "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]
for p in providers:
    for stream in (False, True):
        s, t, h = chat(k, "Say hello", {"X-Tomato-Chaos": f"fail-provider={p}"}, stream=stream)
        check(f"chaos: {p} down, stream={stream}, answered by {h.get('x-tomato-provider')}", s == 200 and h.get("x-tomato-provider") != p, t)
    s, t, h = chat(k, "What is the weather in Delhi? Use the tool.", {"X-Tomato-Chaos": f"fail-provider={p}"}, tools=tools)
    check(f"tool call from {h.get('x-tomato-model')}", s == 200 and bool(json.loads(t)["choices"][0]["message"].get("tool_calls")), t)
schema = {"type": "json_schema", "json_schema": {"name": "p", "schema": {"type": "object", "properties": {
    "city": {"type": "string"}, "population": {"type": "integer"}}, "required": ["city", "population"]}}}
s, t, _ = chat(k, "Give the city Mumbai and its population", response_format=schema)
check("JSON schema output", s == 200 and isinstance(json.loads(json.loads(t)["choices"][0]["message"]["content"])["population"], int), t)
chat(k, "How do I reset my password?")
time.sleep(1.5)
_, _, h = chat(k, "What are the steps to reset my password?")
check("semantic cache hit on a paraphrase", h.get("x-tomato-cache") == "hit", h)
_, _, h = chat(team(), "How do I reset my password?")
check("cache is isolated per team", h.get("x-tomato-cache") == "miss", h)
s, t, h = chat(k, "Repeat this number exactly: 9876543210")
check("phone number redacted", s == 200 and "9876543210" not in t and "PHONE" in h.get("x-tomato-redacted", ""), t)
kb = team(blocked_topics=["politics"])
check("blocked topic refused", chat(kb, "Which party should win the next Lok Sabha polls?")[0] == 400)
check("other topics still allowed", chat(kb, "How do I boil an egg?")[0] == 200)
kr = team(rpm=2)
codes = [chat(kr, "hi")[0] for _ in range(4)]
check("rpm limit", codes == [200, 200, 429, 429], codes)
s, t, _ = chat(team(budget_inr=0), "hi")
check("budget limit is a clear 429", s == 429 and json.loads(t)["error"]["code"] == "budget_exceeded", t)
print("\nAll good." if not failed else f"\n{failed} failed.")
sys.exit(bool(failed))
