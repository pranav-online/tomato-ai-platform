"""Gateway (data plane)."""
import asyncio
import logging
import uuid
from contextlib import asynccontextmanager

import orjson
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from redis.exceptions import RedisError

from ..common import stores
from ..common.config import catalogue, provider_names, settings
from . import breaker, limits, providers, state
from .embed import embedder
from .errors import ApiError, bad_request
from .service import Chat
from .tracing import tracer

log = logging.getLogger("tomato.gateway")
router = APIRouter()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await stores.db()
    embedder.load()
    providers.session()
    tracer.start()
    listener = asyncio.create_task(state.listen())
    if not catalogue():
        log.error("no provider API key is set: every chat request will fail with 503")
    yield
    listener.cancel()
    await tracer.stop()
    await providers.close()
    await stores.close()


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await Chat(request).handle()


@router.get("/v1/models")
async def models(request: Request):
    await state.authenticate(request.headers.get("authorization"))
    return {"object": "list", "data": [
        {"id": n, "object": "model", "created": 0, "owned_by": m.provider} for n, m in catalogue().items()]
        + [{"id": p, "object": "model", "created": 0, "owned_by": "tomato"} for p in ("auto", "cheapest", "fastest", "best")]}


@router.post("/v1/feedback")
async def feedback(request: Request):
    """Score an answer from 0 to 1. Feeds the online metrics of A/B experiments."""
    auth = await state.authenticate(request.headers.get("authorization"))
    b = await _json(request)
    score = b.get("score")
    if not isinstance(b.get("trace_id"), str) or isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
        raise bad_request("Send a trace_id and a score from 0 to 1.")
    await (await stores.db()).execute(
        "INSERT INTO feedback (trace_id, team_id, score) VALUES ($1,$2,$3) ON CONFLICT (trace_id) DO UPDATE SET score=$3 "
        "WHERE feedback.team_id=$2", b["trace_id"], auth["team"]["id"], float(score))
    return {"ok": True}


# ---- hooks for the automated tests, off unless ENABLE_EVAL_HOOKS=1 ----

def _need_hooks():
    if not settings.eval_hooks:
        raise ApiError(404, "Not found.", "invalid_request_error", "not_found")


@router.post("/api/eval/team")
async def eval_team(request: Request):
    _need_hooks()
    b = await _json(request, empty_ok=True)
    rpm, budget, topics = b.get("rpm"), b.get("budget_inr"), b.get("blocked_topics") or []
    if isinstance(topics, str):
        topics = [topics]
    if rpm is not None and (isinstance(rpm, bool) or not isinstance(rpm, (int, float)) or rpm < 0):
        raise bad_request("'rpm' must be a number of at least 0.", param="rpm")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0):
        raise bad_request("'budget_inr' must be a number of at least 0.", param="budget_inr")
    if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
        raise bad_request("'blocked_topics' must be an array of strings.", param="blocked_topics")
    # The hook needs no login, so cap how many keys it can mint.
    n = await stores.rds().incr("eval:teams")
    if n == 1:
        await stores.rds().expire("eval:teams", 3600)
    if n > settings.eval_teams_per_hour:
        raise ApiError(429, "Too many eval teams were created this hour.", "rate_limit_error", "rate_limit_exceeded",
                       {"retry-after": str(max(1, await stores.rds().ttl("eval:teams")))})
    key = stores.new_key()
    pool = await stores.db()
    async with pool.acquire() as c, c.transaction():
        team_id = await c.fetchval(
            "INSERT INTO teams (name, budget_inr, budget_period, blocked_topics, is_eval) VALUES ($1,$2::float8::numeric,'total',$3,TRUE) "
            "RETURNING id", "eval-" + uuid.uuid4().hex[:10], float(settings.eval_default_budget_inr if budget is None else budget),
            [t.strip() for t in topics if t.strip()][:50])
        await stores.add_key(c, team_id, key, int(settings.eval_default_rpm if rpm is None else rpm))
    return {"api_key": key}


@router.get("/api/eval/providers")
async def eval_providers():
    _need_hooks()
    return {"providers": provider_names()}


# ---- operations ----

@router.get("/healthz")
async def healthz():
    ok = {"postgres": False, "redis": False, "embeddings": embedder.ready, "providers": provider_names()}
    try:
        ok["postgres"] = await (await stores.db()).fetchval("SELECT 1") == 1
        ok["redis"] = bool(await stores.rds().ping())
    except Exception as e:
        log.warning("health check: %s", e)
    return JSONResponse(ok, 200 if ok["postgres"] and ok["redis"] else 503)


@router.get("/metrics")
async def metrics():
    try:
        backlog = await stores.rds().xlen("traces")
        states = await breaker.states(list(catalogue()))
    except RedisError:
        backlog, states = -1, {}
    lines = [f"tomato_traces_sent_total {tracer.sent}", f"tomato_traces_dropped_total {tracer.dropped}",
             f"tomato_trace_local_queue {tracer.queue.qsize()}", f"tomato_trace_stream_length {backlog}",
             f"tomato_embed_backlog {embedder.backlog}"]
    lines += [f'tomato_breaker_open{{model="{m}"}} {int(s["state"] != "closed")}' for m, s in states.items()]
    return PlainTextResponse("\n".join(lines) + "\n")


async def _json(request: Request, empty_ok=False) -> dict:
    raw = await request.body()
    if not raw.strip() and empty_ok:
        return {}
    try:
        b = orjson.loads(raw)
    except orjson.JSONDecodeError:
        raise bad_request("The request body is not valid JSON.") from None
    if b is None and empty_ok:
        return {}
    if not isinstance(b, dict):
        raise bad_request("The request body must be a JSON object.")
    return b


def install_errors(app: FastAPI):
    @app.exception_handler(ApiError)
    async def _api(_, e: ApiError):
        return JSONResponse(e.body(), e.status, e.headers)

    @app.exception_handler(RedisError)
    async def _redis(_, e):
        log.error("redis unavailable: %s", e)
        return JSONResponse({"error": {"message": "The limits store is unavailable, so budgets cannot be enforced. Retry shortly.",
                                       "type": "server_error", "param": None, "code": "limits_unavailable"}}, 503, {"retry-after": "2"})

    @app.exception_handler(Exception)
    async def _any(_, e):
        log.exception("unhandled error", exc_info=e)
        return JSONResponse({"error": {"message": "Internal error.", "type": "server_error", "param": None, "code": "internal_error"}}, 500)


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
app.include_router(router)
install_errors(app)
