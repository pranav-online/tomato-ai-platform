"""Picks models by policy and walks through them until one answers."""
import asyncio
import random
import time

from ..common.config import Model, catalogue, settings
from ..common.stores import rds
from . import breaker
from .errors import ApiError, ProviderError, bad_request
from .providers import Upstream, build_payload

POLICIES = {"cheapest", "fastest", "best"}
ATTEMPTS_PER_MODEL = 2


def needs(body: dict, messages: list[dict]) -> set[str]:
    n = set()
    if body.get("tools"):
        n.add("tools")
    if any(isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"] if isinstance(p, dict))
           for m in messages):
        n.add("vision")
    return n


def _stats(stream: bool) -> str:
    return "route:ttft" if stream else "route:latency"


async def _latency(models: list[Model], stream: bool) -> dict[str, float]:
    """Live average (time to first token for streams, full time otherwise), fading back to the configured
    guess when there is no recent traffic."""
    raw = await rds().hmget(_stats(stream), [m.name for m in models])
    out, now = {}, time.time()
    for m, v in zip(models, raw):
        out[m.name] = m.latency_ms
        if v:
            ms, at = map(float, v.split("|"))
            fresh = max(0.0, 1 - (now - at) / 600)
            out[m.name] = ms * fresh + m.latency_ms * (1 - fresh)
    return out


async def observe(model: str, ms: float, stream: bool):
    old = await rds().hget(_stats(stream), model)
    if old:
        ms = 0.8 * float(old.split("|")[0]) + 0.2 * ms
    await rds().hset(_stats(stream), model, f"{ms:.1f}|{time.time():.0f}")


async def candidates(requested: str, team: dict, routes: dict, need: set[str], est_in: int, est_out: int,
                     pin: str | None = None, stream: bool = False) -> tuple[list[Model], str, str]:
    """Returns (models in the order to try, route label, policy)."""
    cat = catalogue()
    usable = [m for m in cat.values() if need <= m.caps]
    if not usable:
        raise ApiError(503, "No active model supports this request. Set at least one provider API key." if not cat
                       else f"No active model supports: {', '.join(sorted(need))}.", "server_error", "no_model_available")
    policy, label, first = team["policy"], f"team:{team['policy']}", None
    name = pin or requested
    if name in cat:
        if cat[name] not in usable:
            raise bad_request(f"Model '{name}' does not support: {', '.join(sorted(need))}.", "unsupported_feature", "model")
        first, label = cat[name], f"model:{name}"
    elif name in POLICIES:
        policy, label = name, f"policy:{name}"
    elif name in routes:
        r = routes[name]
        policy, label = r["policy"], f"route:{name}"
        allowed = [m for m in usable if m.name in r["models"]] if r["models"] else usable
        usable = allowed or usable
    if policy == "cheapest":
        usable.sort(key=lambda m: (m.cost_inr(est_in, est_out), -m.quality))
    elif policy == "best":
        usable.sort(key=lambda m: (-m.quality, m.cost_inr(est_in, est_out)))
    else:
        lat = await _latency(usable, stream)
        usable.sort(key=lambda m: lat[m.name])
    if first:
        # Even a named model falls back: the caller asked for an answer first and a model second.
        usable = [first] + [m for m in usable if m is not first]
    cold = await breaker.cooling([m.name for m in usable])
    usable.sort(key=lambda m: m.name in cold)      # stable: rate-limited models go last
    return usable, label, policy


class Run:
    """Carries out one logical LLM call with retries and fallback, recording every attempt."""

    def __init__(self, models: list[Model], chaos: set[str], team_id: int, request_id: str, fallback: bool = True):
        self.models = models if fallback else models[:1]
        self.chaos, self.id = chaos, request_id
        # One breaker per simulated outage: "alpha is down" must not teach later requests that beta is down.
        self.scope = f"chaos:{team_id}:{'+'.join(sorted(chaos))}:" if chaos else ""
        self.attempts: list[dict] = []
        self.winner: Model | None = None
        self.provider_ms = 0.0          # time spent inside the winning provider call
        self.lost_ms = 0.0              # time spent on failed attempts and backoff
        self.deadline = time.perf_counter() + settings.request_deadline

    def _order(self, tried: set[str], bad: set[str]):
        """Next untried model, preferring providers that have not failed during this request."""
        left = [m for m in self.models if m.name not in tried]
        return min(left, key=lambda m: m.provider in bad, default=None)

    async def go(self, call):
        """`call(upstream, model)` performs the attempt and returns its result or raises ProviderError."""
        errors: list[ProviderError] = []
        called: set[str] = set()
        # Second pass: before giving up, try the models we skipped because their breaker was open.
        # An open breaker is a guess about health, and a wrong guess must not cost the caller an answer.
        for forced in (False, True):
            tried, bad = set(called), set()
            while m := self._order(tried, bad):
                tried.add(m.name)
                state, ok = await breaker.allow(m.name, self.scope)
                if not ok and not forced:
                    self.attempts.append({"provider": m.provider, "model": m.name, "result": "skipped", "breaker": state})
                    continue
                called.add(m.name)
                for n in range(ATTEMPTS_PER_MODEL):
                    if time.perf_counter() > self.deadline:
                        raise self._fail(errors)
                    t0 = time.perf_counter()
                    try:
                        result = await call(m, m.provider.lower() in self.chaos)
                    except ProviderError as e:
                        ms = (time.perf_counter() - t0) * 1000
                        self.lost_ms += ms
                        errors.append(e)
                        self.attempts.append({"provider": m.provider, "model": m.name, "result": e.kind, "status": e.status,
                                              "error": e.message[:200], "ms": round(ms, 1), "breaker": state})
                        now_state = state
                        if e.counts_for_breaker:
                            now_state = await breaker.record(m.name, False, f"{self.id}:{len(self.attempts)}", self.scope)
                            bad.add(m.provider)
                        elif e.kind == "rate_limit":
                            await breaker.cool_down(m.name, e.retry_after or 5)
                        if n + 1 == ATTEMPTS_PER_MODEL or not e.retry_same or now_state == "open":
                            break
                        pause = random.uniform(0.05, 0.15) * 2 ** n       # jittered exponential backoff
                        self.lost_ms += pause * 1000
                        self.attempts[-1]["pause_ms"] = round(pause * 1000, 1)
                        await asyncio.sleep(pause)
                    else:
                        self.provider_ms = (time.perf_counter() - t0) * 1000
                        self.winner = m
                        await breaker.record(m.name, True, f"{self.id}:{len(self.attempts)}", self.scope)
                        self.attempts.append({"provider": m.provider, "model": m.name, "result": "ok",
                                              "ms": round(self.provider_ms, 1), "breaker": state})
                        return result
        raise self._fail(errors)

    def _fail(self, errors: list[ProviderError]) -> ApiError:
        if errors and all(e.kind == "bad_request" for e in errors):
            return bad_request(f"The provider rejected this request: {errors[0].message}", "provider_rejected")
        if errors and all(e.kind == "rate_limit" for e in errors):
            wait = max(1, int(min((e.retry_after or 5 for e in errors))))
            return ApiError(429, "Every provider is rate limiting us right now.", "rate_limit_error", "providers_rate_limited",
                            {"retry-after": str(wait)})
        if errors and all(e.kind == "timeout" for e in errors):
            return ApiError(504, "Every provider timed out.", "server_error", "providers_timeout")
        return ApiError(502, "Every provider failed for this request.", "server_error", "providers_unavailable")

    @property
    def fell_back(self) -> bool:
        return bool(self.winner) and self.winner.name != self.models[0].name


def upstream(m: Model, body: dict, messages: list[dict], stream: bool, chaos: bool) -> Upstream:
    return Upstream(m, build_payload(m, body, messages, stream), chaos)
