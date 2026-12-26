"""The request path: auth, limits, guardrails, cache, budget, routing, response, trace."""
import asyncio
import json
import re
import time
import uuid
from datetime import datetime, timezone

import orjson
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..common.config import Model, catalogue, settings
from ..common.pii import redact, redact_messages
from . import cache, guardrails, limits, router, state
from .embed import embedder
from .errors import ApiError, ProviderError, bad_request
from .tracing import tracer

ROLES = {"system", "developer", "user", "assistant", "tool", "function"}
_background: set[asyncio.Task] = set()
_shadow_slots = asyncio.Semaphore(10)
DEFAULT_OUTPUT_ESTIMATE = 512


def spawn(coro):
    """Run after the response. Keeps a reference so the task is not garbage collected."""
    t = asyncio.create_task(coro)
    _background.add(t)
    t.add_done_callback(_background.discard)
    return t


def sse(obj) -> bytes:
    return b"data: " + orjson.dumps(obj) + b"\n\n"


def rough_tokens(obj) -> int:
    n = len(obj) if isinstance(obj, str) else len(orjson.dumps(obj))
    return n // 4 + 1


def read_usage(u: dict | None) -> tuple[int, int] | None:
    if not u or u.get("prompt_tokens") is None:
        return None
    prompt, completion = int(u["prompt_tokens"]), int(u.get("completion_tokens") or 0)
    # Gemini leaves thinking tokens out of completion_tokens but bills them, and includes them in the total.
    return prompt, max(completion, int(u.get("total_tokens") or 0) - prompt)


def usage_json(p: int, c: int) -> dict:
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def parse_chaos(header: str | None) -> set[str]:
    if not header or not settings.chaos_enabled:
        return set()
    names = re.findall(r"fail-provider\s*=\s*([\w.\-]+(?:\s*,\s*[\w.\-]+(?!\s*=))*)", header, re.I)
    return {n.strip().lower() for group in names for n in group.split(",") if n.strip()}


def validate_body(body) -> None:
    if not isinstance(body, dict):
        raise bad_request("The request body must be a JSON object.")
    msgs = body.get("messages")
    if not isinstance(msgs, list) or (not msgs and not body.get("tomato_prompt")):
        raise bad_request("'messages' must be a non-empty array.", param="messages")
    for i, m in enumerate(msgs):
        if not isinstance(m, dict) or m.get("role") not in ROLES:
            raise bad_request(f"messages[{i}] needs a valid role.", param=f"messages[{i}].role")
        c = m.get("content")
        if c is not None and not isinstance(c, str) and not (isinstance(c, list) and all(isinstance(p, dict) for p in c)):
            raise bad_request(f"messages[{i}].content must be a string or an array of parts.", param=f"messages[{i}].content")
        if c is None and not m.get("tool_calls") and m["role"] != "assistant":
            raise bad_request(f"messages[{i}].content is required.", param=f"messages[{i}].content")
        if m.get("tool_calls") is not None and not isinstance(m["tool_calls"], list):
            raise bad_request(f"messages[{i}].tool_calls must be an array.", param=f"messages[{i}].tool_calls")
    if not isinstance(body.get("model", "auto"), str):
        raise bad_request("'model' must be a string.", param="model")
    if not isinstance(body.get("stream") or False, bool):
        raise bad_request("'stream' must be a boolean.", param="stream")
    for k in ("max_tokens", "max_completion_tokens"):
        v = body.get(k)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 1):
            raise bad_request(f"'{k}' must be a positive integer.", param=k)
    t = body.get("temperature")
    if t is not None and (not isinstance(t, (int, float)) or isinstance(t, bool) or not 0 <= t <= 2):
        raise bad_request("'temperature' must be between 0 and 2.", param="temperature")
    n = body.get("n")
    if n is not None and (not isinstance(n, int) or not 1 <= n <= 8):
        raise bad_request("'n' must be between 1 and 8.", param="n")
    if body.get("tools") is not None and not isinstance(body["tools"], list):
        raise bad_request("'tools' must be an array.", param="tools")
    tp = body.get("tomato_prompt")
    if tp is not None and (not isinstance(tp, dict) or not isinstance(tp.get("name"), str) or not isinstance(tp.get("variables", {}), dict)):
        raise bad_request("'tomato_prompt' needs a name and, optionally, a version and variables.", param="tomato_prompt")


class Chat:
    def __init__(self, request: Request):
        self.req, self.t0 = request, time.perf_counter()
        self.id = "tr_" + uuid.uuid4().hex[:24]
        self.headers = {"x-tomato-trace-id": self.id}
        self.trace = {"id": self.id, "ts": datetime.now(timezone.utc).isoformat(), "kind": "chat", "status": "ok", "http_status": 200,
                      "prompt_tokens": 0, "completion_tokens": 0, "cost_inr": 0.0, "attempts": [], "cache": "bypass", "stream": False}
        self.budget: limits.Budget | None = None
        self.auth = None
        self.done = False
        self.cost = 0.0
        self.tokens = [0, 0]
        self.provider_ms = 0.0

    # ---- entry ----

    async def handle(self) -> Response:
        try:
            return await self._handle()
        except ApiError as e:
            status = {"rate_limit_exceeded": "rate_limited", "budget_exceeded": "over_budget", "budget_reserved": "over_budget",
                      "content_policy_violation": "blocked"}.get(e.code, "error" if e.status >= 500 or e.code == "schema_validation_failed"
                                                                 or e.code == "providers_rate_limited" else "invalid")
            await self.finish(status, e.status, f"{e.code}: {e.message}")
            return JSONResponse(e.body(), e.status, {**self.headers, **e.headers})
        except asyncio.CancelledError:
            spawn(self.finish("cancelled", 499))
            raise
        except Exception:
            await self.finish("error", 500, "internal error")
            raise

    async def _handle(self) -> Response:
        self.auth = auth = await state.authenticate(self.req.headers.get("authorization"))
        team = self.team = auth["team"]
        self.trace.update(team_id=team["id"], key_id=auth["key_id"])
        self.headers |= await limits.check_rpm(auth["key_id"], auth["rpm"], self.id)
        try:
            body = orjson.loads(await self.req.body())
        except orjson.JSONDecodeError:
            raise bad_request("The request body is not valid JSON.") from None
        validate_body(body)
        self.body, self.stream = body, bool(body.get("stream"))
        self.want_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        schema = guardrails.schema_from(body)
        requested = body.get("model") or "auto"
        h = self.req.headers
        session = (h.get("x-tomato-session") or "")[:100] or None
        chaos = parse_chaos(h.get("x-tomato-chaos"))
        self.trace.update(requested_model=requested[:100], stream=self.stream, session_id=session)

        # Prompt registry and A/B assignment
        messages, pin = list(body["messages"]), None
        tp = body.get("tomato_prompt")
        arm = state.pick_variant(await state.experiments(), team["id"], tp and tp["name"], session or str(body.get("user") or self.id))
        if arm and (h.get("x-tomato-no-experiment") or (requested in catalogue() and arm[0][f"{arm[1]}_model"])):
            arm = None      # an explicitly named model is respected
        version = tp.get("version") if tp else None
        if arm:
            e, v = arm
            pin = e[f"{v}_model"] if e[f"{v}_model"] in catalogue() else None
            version = version or e[f"{v}_version"]
            self.trace.update(experiment_id=e["id"], variant=v)
            self.headers["x-tomato-variant"] = v
        if tp:
            text, version = await state.render_prompt(tp["name"], version, tp.get("variables", {}))
            messages.insert(0, {"role": "system", "content": text})
            self.trace.update(prompt_name=tp["name"], prompt_version=version)
            self.headers["x-tomato-prompt"] = f"{tp['name']}@{version}"

        # Input guardrails. From here on only the redacted messages exist.
        messages, found = redact_messages(messages)
        self.messages = messages
        self.trace["redactions"] = dict(found)
        if found:
            self.headers["x-tomato-redacted"] = ",".join(f"{k}={n}" for k, n in found.items())
        texts = guardrails._user_texts(messages)
        self.trace["input_preview"] = texts[-1][:500] if texts else ""

        self.budget = limits.Budget(team, self.id)
        await self.budget.check()
        await guardrails.check_topics(messages, team["blocked_topics"], self._classifier(chaos))

        # Cache. Chaos requests skip it, because their point is to exercise fallback.
        lookup = None
        if chaos or "no-cache" in (h.get("cache-control") or "") or h.get("x-tomato-no-cache"):
            skip = "requested"
        else:
            lookup, skip = cache.prepare(team, body, messages, pin or requested, bool(found))
        if lookup:
            if hit := await cache.get(lookup):
                return await self._from_cache(*hit)
            self.trace["cache"] = "miss"
        self.headers["x-tomato-cache"] = self.trace["cache"] if lookup else f"bypass; reason={skip}"

        # Routing and budget
        est_in = rough_tokens(messages) + (rough_tokens(body["tools"]) if body.get("tools") else 0)
        est_out = min(body.get("max_tokens") or body.get("max_completion_tokens") or DEFAULT_OUTPUT_ESTIMATE, 4096)
        models, label, _ = await router.candidates(requested, team, auth["routes"], router.needs(body, messages), est_in, est_out, pin, self.stream)
        self.trace["route"] = label
        await self.budget.reserve(models[0].cost_inr(est_in, est_out), est_in + est_out)
        self.fallback_ok = not h.get("x-tomato-no-fallback")
        self.models, self.chaos, self.lookup, self.schema = models, chaos, lookup, schema

        if self.stream and schema is None:
            return await self._stream()
        return await self._complete()

    # ---- non-streaming, and structured output ----

    def _run(self, models: list[Model]) -> router.Run:
        return router.Run(models, self.chaos, self.team["id"], self.id, self.fallback_ok)

    async def _call_once(self, models: list[Model], messages: list[dict]) -> tuple[dict, Model]:
        run = self._run(models)

        async def attempt(m, chaos):
            return await router.upstream(m, self.body, messages, False, chaos).complete(settings.request_deadline * 0.6)
        try:
            data = await run.go(attempt)
        finally:
            self.trace["attempts"] += run.attempts
            self.lost_ms = getattr(self, "lost_ms", 0) + run.lost_ms
        self.provider_ms += run.provider_ms
        m = run.winner
        self._account(m, data.get("usage"), messages, data["choices"])
        self._winner(m, run)
        spawn(router.observe(m.name, run.provider_ms, False))
        return data, m

    def _winner(self, m: Model, run: router.Run):
        fell_back = self.trace.get("fallback", False) or run.fell_back
        self.trace.update(provider=m.provider, model=m.name, fallback=fell_back)
        self.headers |= {"x-tomato-provider": m.provider, "x-tomato-model": m.name, "x-tomato-fallback": str(fell_back).lower(),
                         "x-tomato-attempts": str(sum(a["result"] != "skipped" for a in self.trace["attempts"]))}

    def _account(self, m: Model, usage: dict | None, messages, output):
        got = read_usage(usage)
        if got is None:
            got = rough_tokens(messages), rough_tokens(output)
            self.trace["usage_estimated"] = True
        self.tokens[0] += got[0]
        self.tokens[1] += got[1]
        self.cost += m.cost_inr(*got)

    async def _complete(self) -> Response:
        data, m = await self._call_once(self.models, self.messages)
        if self.schema is not None and not data["choices"][0]["message"].get("tool_calls"):
            data = await self._enforce_schema(data, m)
        for i, ch in enumerate(data["choices"]):
            msg = ch.setdefault("message", {})
            msg.pop("reasoning", None)
            msg.pop("reasoning_content", None)
            msg.setdefault("role", "assistant")
            msg.setdefault("content", None)
            ch.setdefault("index", i)
        first = data["choices"][0]
        text = first["message"].get("content")
        guardrails.check_output(text, self.team["blocked_topics"])
        out = {"id": "chatcmpl-" + self.id[3:], "object": "chat.completion", "created": int(time.time()), "model": m.name,
               "choices": data["choices"], "usage": usage_json(*self.tokens)}
        self._after(text, first["message"].get("tool_calls"), first.get("finish_reason"), m)
        await self.finish("ok", 200)
        if self.stream:
            return self._replay(out)
        return Response(orjson.dumps(out), 200, self._cost_headers(), "application/json")

    async def _enforce_schema(self, data: dict, m: Model) -> dict:
        text, problems = guardrails.validate(data["choices"][0]["message"].get("content"), self.schema)
        if problems:
            self.trace["repaired"] = True
            self.headers["x-tomato-schema-repair"] = "1"
            again = [m] + [x for x in self.models if x is not m]
            data, _ = await self._call_once(again, guardrails.repair_messages(self.messages, text, problems))
            text, problems = guardrails.validate(data["choices"][0]["message"].get("content"), self.schema)
            if problems:
                raise ApiError(502, "The model's reply still broke the JSON schema after one repair: " + "; ".join(problems[:3]),
                               "server_error", "schema_validation_failed")
        data["choices"][0]["message"]["content"] = text
        return data

    # ---- streaming ----

    async def _stream(self) -> Response:
        run = self._run(self.models)

        async def attempt(m, chaos):
            """Hold back until real output arrives. After that the client has seen text and we cannot switch models."""
            gen, held = router.upstream(m, self.body, self.messages, True, chaos).stream(settings.first_token_timeout), []
            try:
                async with asyncio.timeout(settings.first_token_timeout):
                    async for c in gen:
                        held.append(c)
                        ch = (c.get("choices") or [{}])[0]
                        d = ch.get("delta") or {}
                        if d.get("content") or d.get("tool_calls") or ch.get("finish_reason"):
                            return gen, held
                raise ProviderError("server", "empty stream from provider")
            except TimeoutError as e:
                await gen.aclose()
                raise ProviderError("timeout", "no first token in time") from e
            except BaseException:
                await gen.aclose()
                raise
        try:
            gen, held = await run.go(attempt)
        finally:
            self.trace["attempts"] += run.attempts
            self.lost_ms = run.lost_ms
        self.provider_ms = run.provider_ms
        self.trace["ttft_ms"] = (time.perf_counter() - self.t0) * 1000
        self._winner(run.winner, run)
        spawn(router.observe(run.winner.name, run.provider_ms, True))
        return StreamingResponse(self._relay(gen, held, run.winner), 200,
                                 {**self.headers, "cache-control": "no-cache", "x-accel-buffering": "no"}, "text/event-stream")

    async def _relay(self, gen, held: list[dict], m: Model):
        base = {"id": "chatcmpl-" + self.id[3:], "object": "chat.completion.chunk", "created": int(time.time()), "model": m.name}
        text, calls, usage, reason = [], {}, None, None
        started = False

        def convert(c: dict) -> bytes | None:
            nonlocal usage, reason, started
            usage = c.get("usage") or (c.get("x_groq") or {}).get("usage") or usage
            choices = []
            for i, ch in enumerate(c.get("choices") or []):
                d = {k: v for k, v in (ch.get("delta") or {}).items() if k in ("role", "content", "tool_calls", "refusal")}
                for j, t in enumerate(d.get("tool_calls") or []):
                    if t.get("index") is None:
                        t["index"] = len(calls) if t.get("id") else max(len(calls) - 1, 0)
                    slot = calls.setdefault(t["index"], {"id": t.get("id"), "type": "function", "function": {"name": "", "arguments": ""}})
                    f = t.get("function") or {}
                    slot["function"]["name"] += f.get("name") or ""
                    slot["function"]["arguments"] += f.get("arguments") or ""
                if d.get("content"):
                    text.append(d["content"])
                if ch.get("finish_reason"):
                    reason = ch["finish_reason"]
                if not started:
                    d, started = {"role": "assistant", **d}, True
                elif d.get("role"):
                    d.pop("role")
                if d or ch.get("finish_reason"):
                    choices.append({"index": ch.get("index", i), "delta": d, "logprobs": ch.get("logprobs"),
                                    "finish_reason": ch.get("finish_reason")})
            return sse({**base, "choices": choices, **({"usage": None} if self.want_usage else {})}) if choices else None

        status, http, err = "ok", 200, None
        try:
            for c in held:
                if out := convert(c):
                    yield out
            async for c in gen:
                if out := convert(c):
                    yield out
            self._account(m, usage, self.messages, "".join(text) or list(calls.values()))
            self._after("".join(text), list(calls.values()), reason, m)
            # Settle before [DONE], so the client's next request already sees this one's cost.
            await self.finish("ok", 200)
            if self.want_usage:
                yield sse({**base, "choices": [], "usage": usage_json(*self.tokens)})
            yield b"data: [DONE]\n\n"
        except ProviderError as e:
            status, http, err = "error", 200, f"stream broke after it started: {e.message}"
            yield sse({"error": {"message": "The provider stopped mid-answer. Please retry.", "type": "server_error",
                                 "param": None, "code": "stream_interrupted"}})
        except (asyncio.CancelledError, GeneratorExit):
            status, http = "cancelled", 499
            raise
        finally:
            if not self.done:       # broken or abandoned stream: bill what was produced
                if not any(self.tokens):
                    self._account(m, usage, self.messages, "".join(text) or list(calls.values()))
                self.trace["output_preview"] = redact("".join(text))[:1000]
                spawn(self.finish(status, http, err))
            spawn(gen.aclose())

    def _replay(self, full: dict) -> StreamingResponse:
        """Send a finished answer (cache hit or validated JSON) as a stream."""
        base = {"id": full["id"], "object": "chat.completion.chunk", "created": full["created"], "model": full["model"]}
        msg, end = full["choices"][0]["message"], full["choices"][0].get("finish_reason") or "stop"
        parts = []
        if msg.get("content"):
            words = re.findall(r"\S+\s*|\s+", msg["content"])
            parts = [{"content": "".join(words[i:i + 4])} for i in range(0, len(words), 4)]
        if msg.get("tool_calls"):
            parts.append({"tool_calls": [{**t, "index": i} for i, t in enumerate(msg["tool_calls"])]})
        parts = parts or [{"content": ""}]
        parts[0] = {"role": "assistant", **parts[0]}

        async def body():
            for d in parts:
                yield sse({**base, "choices": [{"index": 0, "delta": d, "logprobs": None, "finish_reason": None}]})
            yield sse({**base, "choices": [{"index": 0, "delta": {}, "logprobs": None, "finish_reason": end}]})
            if self.want_usage:
                yield sse({**base, "choices": [], "usage": full["usage"]})
            yield b"data: [DONE]\n\n"
        return StreamingResponse(body(), 200, {**self._cost_headers(), "cache-control": "no-cache"}, "text/event-stream")

    async def _from_cache(self, saved: dict, sim: float) -> Response:
        self.trace.update(cache="hit", cache_similarity=sim, provider="cache", model=saved["model"], route="cache",
                          output_preview=redact(saved["content"])[:1000])
        self.headers |= {"x-tomato-cache": "hit", "x-tomato-cache-similarity": f"{sim:.4f}", "x-tomato-provider": "cache",
                         "x-tomato-model": saved["model"], "x-tomato-fallback": "false"}
        guardrails.check_output(saved["content"], self.team["blocked_topics"])   # the policy may be newer than the entry
        out = {"id": "chatcmpl-" + self.id[3:], "object": "chat.completion", "created": int(time.time()), "model": saved["model"],
               "choices": [{"index": 0, "message": {"role": "assistant", "content": saved["content"]}, "logprobs": None,
                            "finish_reason": "stop"}],
               "usage": usage_json(0, 0)}       # no provider tokens were used, so none are reported or billed
        await self.finish("ok", 200)
        return self._replay(out) if self.stream else Response(orjson.dumps(out), 200, self._cost_headers(), "application/json")

    # ---- afterwards ----

    def _cost_headers(self) -> dict:
        return {**self.headers, "x-tomato-cost-inr": f"{self.cost:.6f}"}

    def _after(self, text, tool_calls, reason, m: Model):
        shown = text or (json.dumps([t["function"] for t in tool_calls], ensure_ascii=False) if tool_calls else "")
        self.trace["output_preview"] = redact(shown or "")[:1000]
        if self.lookup and text and not tool_calls and reason == "stop":
            spawn(cache.put(self.lookup, {"content": text, "model": m.name}))
        t = self.team
        if t["shadow_model"] in catalogue() and t["shadow_model"] != m.name and int(self.id[-6:], 16) % 100 < t["shadow_pct"]:
            spawn(self._shadow(catalogue()[t["shadow_model"]], text or shown))

    async def finish(self, status: str, http: int, error: str | None = None):
        """Settle the budget and hand the trace over. Safe to call twice; only the first counts."""
        if self.done:
            return
        self.done = True
        total = (time.perf_counter() - self.t0) * 1000
        t = self.trace
        t.update(status=status, http_status=http, error=redact(error)[:500] if error else None, latency_ms=total,
                 prompt_tokens=self.tokens[0], completion_tokens=self.tokens[1], cost_inr=round(self.cost, 8),
                 overhead_ms=max(0.0, (t.get("ttft_ms") or total) - self.provider_ms - getattr(self, "lost_ms", 0)))
        if self.budget:
            await self.budget.settle(self.cost, sum(self.tokens))
        if self.auth:                   # unauthenticated calls belong to no team, so they are not traced
            tracer.emit(t)

    def _classifier(self, chaos: set[str]):
        async def classify(system: str, user: str) -> str:
            msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
            models, _, _ = await router.candidates("cheapest", self.team, {}, set(), 200, 20)
            run, t0 = router.Run(models, chaos, self.team["id"], self.id + "g"), time.perf_counter()

            async def attempt(m, broken):
                b = {"response_format": {"type": "json_object"}, "temperature": 0, "max_tokens": 60}
                return await router.upstream(m, b, msgs, False, broken).complete(8)
            data = await run.go(attempt)
            p, c = read_usage(data.get("usage")) or (0, 0)
            # Platform overhead: recorded, but not charged to the team's budget.
            tracer.emit({**_child(self.trace), "kind": "guardrail", "route": "topic-classifier", "provider": run.winner.provider,
                         "model": run.winner.name, "prompt_tokens": p, "completion_tokens": c, "attempts": run.attempts,
                         "cost_inr": run.winner.cost_inr(p, c), "latency_ms": (time.perf_counter() - t0) * 1000})
            self.lost_ms = getattr(self, "lost_ms", 0) + (time.perf_counter() - t0) * 1000
            return data["choices"][0]["message"].get("content") or ""
        return classify

    async def _shadow(self, m: Model, primary: str):
        if _shadow_slots.locked():
            return                      # shadow traffic is the first thing to give up under load
        async with _shadow_slots:
            t0, tr = time.perf_counter(), {**_child(self.trace), "kind": "shadow", "shadow_of": self.id, "route": "shadow",
                                           "provider": m.provider, "model": m.name}
            try:
                data = await router.upstream(m, self.body, self.messages, False, False).complete(45)
                msg = data["choices"][0]["message"]
                text = msg.get("content") or json.dumps([t["function"] for t in msg.get("tool_calls") or []], ensure_ascii=False)
                p, c = read_usage(data.get("usage")) or (0, 0)
                tr.update(prompt_tokens=p, completion_tokens=c, cost_inr=m.cost_inr(p, c), output_preview=redact(text)[:1000])
                a, b = await embedder.embed(primary[:2000]), await embedder.embed(text[:2000])
                if a is not None and b is not None:
                    tr["shadow_similarity"] = float(a @ b)
            except ProviderError as e:
                tr.update(status="error", error=e.message[:300])
            tracer.emit({**tr, "latency_ms": (time.perf_counter() - t0) * 1000})


def _child(t: dict) -> dict:
    keep = ("team_id", "key_id", "session_id", "requested_model", "input_preview", "prompt_name", "prompt_version")
    return {"id": "tr_" + uuid.uuid4().hex[:24], "ts": datetime.now(timezone.utc).isoformat(), "status": "ok", "attempts": [],
            **{k: t[k] for k in keep if k in t}}
