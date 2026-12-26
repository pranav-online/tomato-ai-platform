"""Control plane API. ADMIN_TOKEN can change things; VIEWER_TOKEN can only read."""
import hmac
import re
from datetime import datetime, timezone
from typing import Literal

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..common.config import catalogue, settings
from ..common.stores import add_key, config_changed, db, new_key, rds
from ..gateway import breaker, cache, limits
from . import queries as q

Policy = Literal["cheapest", "fastest", "best"]


def token_ok(request: Request, write: bool) -> bool:
    given = request.headers.get("authorization", "").removeprefix("Bearer ").strip().encode()
    allowed = [settings.admin_token] + ([] if write else [settings.viewer_token])
    return any(t and hmac.compare_digest(given, t.encode()) for t in allowed)


async def guard(request: Request):
    if not settings.admin_token:
        raise HTTPException(503, "Set ADMIN_TOKEN to use the control plane.")
    write = request.method not in ("GET", "HEAD")
    if not token_ok(request, write):
        if write and token_ok(request, False):
            raise HTTPException(403, "This token can view but not change anything.")
        raise HTTPException(401, "Invalid access token.")


router = APIRouter(prefix="/admin/api", dependencies=[Depends(guard)])


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def one(sql, *a, missing="Not found."):
    try:
        r = await (await db()).fetchrow(sql, *a)
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, "That name is already taken.") from None
    except asyncpg.ForeignKeyViolationError:
        raise HTTPException(404, "It refers to something that does not exist.") from None
    if r is None:
        raise HTTPException(404, missing)
    return dict(r)


def check_models(names):
    unknown = [n for n in names if n and n not in catalogue()]
    if unknown:
        raise HTTPException(422, f"Unknown or inactive model: {', '.join(unknown)}")


@router.get("/session")
async def session(request: Request):
    return {"role": "admin" if token_ok(request, True) else "viewer", "eval_hooks": settings.eval_hooks}


# ---- observability ----

@router.get("/overview")
async def overview(hours: float = 24, team_id: int | None = None):
    return await q.overview(q.since(min(max(hours, 0.1), 24 * 90)), datetime.now(timezone.utc), team_id)


@router.get("/traces")
async def traces(team_id: int | None = None, status: str | None = None, session_id: str | None = None, cache: str | None = None,
                 fallback: bool | None = None, kind: str | None = None, before: datetime | None = None, limit: int = 50):
    return await q.rows(
        "SELECT x.id, x.ts, x.kind, t.name AS team, x.route, x.requested_model, x.provider, x.model, x.status, x.http_status, x.stream, "
        "x.prompt_tokens, x.completion_tokens, x.cost_inr::float8, x.latency_ms, x.ttft_ms, x.overhead_ms, x.cache, x.fallback, x.repaired, "
        "x.redactions, x.session_id, x.prompt_name, x.prompt_version, x.input_preview FROM traces x LEFT JOIN teams t ON t.id=x.team_id "
        "WHERE ($1::bigint IS NULL OR team_id=$1) AND ($2::text IS NULL OR status=$2) AND ($3::text IS NULL OR session_id=$3) "
        "AND ($4::text IS NULL OR cache=$4) AND ($5::bool IS NULL OR fallback=$5) AND ($6::text IS NULL OR kind=$6) "
        "AND ($7::timestamptz IS NULL OR ts < $7) ORDER BY ts DESC LIMIT $8",
        team_id, status, session_id, cache, fallback, kind, before, min(max(limit, 1), 200))


@router.get("/traces/{trace_id}")
async def trace(trace_id: str):
    t = await one("SELECT x.*, x.cost_inr::float8 AS cost_inr, t.name AS team FROM traces x LEFT JOIN teams t ON t.id=x.team_id WHERE x.id=$1",
                  trace_id, missing="No such trace. New traces take about a second to appear.")
    t["shadows"] = await q.rows("SELECT id, model, status, latency_ms, cost_inr::float8, shadow_similarity, output_preview FROM traces "
                                "WHERE shadow_of=$1", trace_id)
    return t


@router.get("/models")
async def models():
    states = await breaker.states(list(catalogue()))
    live = await rds().hgetall("route:latency")
    return [{"name": m.name, "provider": m.provider, "in_usd": m.prices()[0], "out_usd": m.prices()[1], "quality": m.quality,
             "latency_ms": float(live[m.name].split("|")[0]) if m.name in live else None, "caps": sorted(m.caps), **states[m.name]}
            for m in catalogue().values()]


@router.get("/shadow")
async def shadow(hours: float = 168):
    return await q.shadow_report(q.since(hours))


# ---- teams, keys, routes ----

class TeamIn(In):
    name: str = Field(min_length=1, max_length=80)
    policy: Policy = "cheapest"
    budget_inr: float | None = Field(None, ge=0)
    budget_tokens: int | None = Field(None, ge=0)
    budget_period: Literal["daily", "monthly", "total"] = "monthly"
    blocked_topics: list[str] = []
    cache_enabled: bool = True
    cache_threshold: float = Field(0.88, ge=0, le=1)
    cache_ttl_s: int = Field(3600, ge=1, le=30 * 86400)
    shadow_model: str | None = None
    shadow_pct: int = Field(0, ge=0, le=100)


TEAM_COLS = list(TeamIn.model_fields)
_CAST = {"budget_inr": "::float8::numeric"}


def _team_values(t: TeamIn):
    check_models([t.shadow_model])
    t.blocked_topics = [x.strip() for x in t.blocked_topics if x.strip()]
    return [getattr(t, c) for c in TEAM_COLS]


@router.get("/teams")
async def teams(include_eval: bool = False):
    ts = await q.rows("SELECT t.*, t.budget_inr::float8 AS budget_inr, (SELECT count(*) FROM api_keys k WHERE k.team_id=t.id AND revoked_at IS NULL)"
                      "::int AS active_keys FROM teams t WHERE ($1 OR NOT is_eval) ORDER BY t.name LIMIT 500", include_eval)
    for t in ts:
        t["used"] = await limits.usage(t)
    return ts


@router.post("/teams", status_code=201)
async def create_team(t: TeamIn):
    cols = ",".join(TEAM_COLS)
    vals = ",".join(f"${i+1}{_CAST.get(c, '')}" for i, c in enumerate(TEAM_COLS))
    return await one(f"INSERT INTO teams ({cols}) VALUES ({vals}) RETURNING id", *_team_values(t))


@router.get("/teams/{team_id}")
async def team(team_id: int):
    t = await one("SELECT *, budget_inr::float8 AS budget_inr FROM teams WHERE id=$1", team_id)
    t["used"] = await limits.usage(t)
    t["keys"] = await q.rows("SELECT id, label, prefix, rpm, created_at, revoked_at FROM api_keys WHERE team_id=$1 ORDER BY id", team_id)
    t["routes"] = await q.rows("SELECT id, name, policy, models FROM routes WHERE team_id=$1 ORDER BY name", team_id)
    return t


@router.put("/teams/{team_id}")
async def update_team(team_id: int, t: TeamIn):
    sets = ",".join(f"{c}=${i+2}{_CAST.get(c, '')}" for i, c in enumerate(TEAM_COLS))
    r = await one(f"UPDATE teams SET {sets} WHERE id=$1 RETURNING id", team_id, *_team_values(t))
    await config_changed()
    return r


class KeyIn(In):
    label: str = Field("default", max_length=60)
    rpm: int = Field(60, ge=0, le=100_000)


@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(team_id: int, k: KeyIn):
    await one("SELECT id FROM teams WHERE id=$1", team_id)
    key = new_key()
    return {"id": await add_key(await db(), team_id, key, k.rpm, k.label), "api_key": key}


@router.put("/keys/{key_id}")
async def update_key(key_id: int, k: KeyIn):
    r = await one("UPDATE api_keys SET label=$2, rpm=$3 WHERE id=$1 RETURNING id", key_id, k.label, k.rpm)
    await config_changed()
    return r


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: int):
    r = await one("UPDATE api_keys SET revoked_at=now() WHERE id=$1 AND revoked_at IS NULL RETURNING id", key_id)
    await config_changed()
    return r


@router.delete("/teams/{team_id}/cache")
async def purge_cache(team_id: int):
    return {"purged": await cache.purge(team_id)}


class RouteIn(In):
    name: str = Field(pattern=r"^[\w.\-]{1,60}$")
    policy: Policy
    models: list[str] = []


@router.post("/teams/{team_id}/routes", status_code=201)
async def create_route(team_id: int, r: RouteIn):
    check_models(r.models)
    if r.name in catalogue() or r.name in ("auto", "cheapest", "fastest", "best"):
        raise HTTPException(422, "That name already means a model or a policy.")
    out = await one("INSERT INTO routes (team_id,name,policy,models) VALUES ($1,$2,$3,$4) RETURNING id", team_id, r.name, r.policy, r.models)
    await config_changed()
    return out


@router.delete("/routes/{route_id}")
async def delete_route(route_id: int):
    r = await one("DELETE FROM routes WHERE id=$1 RETURNING id", route_id)
    await config_changed()
    return r


# ---- prompt registry ----

class PromptIn(In):
    name: str = Field(pattern=r"^[\w.\-]{1,80}$")
    template: str = Field(min_length=1, max_length=50_000)
    note: str = Field("", max_length=300)


class VersionIn(In):
    template: str = Field(min_length=1, max_length=50_000)
    note: str = Field("", max_length=300)


def variables_in(t: str) -> list[str]:
    return sorted(set(re.findall(r"\{\{\s*(\w+)\s*\}\}", t)))


@router.get("/prompts")
async def prompts():
    return await q.rows("SELECT p.*, (SELECT count(*) FROM prompt_versions v WHERE v.prompt_id=p.id)::int AS versions FROM prompts p ORDER BY name")


@router.get("/prompts/{prompt_id}")
async def prompt(prompt_id: int):
    p = await one("SELECT * FROM prompts WHERE id=$1", prompt_id)
    p["versions"] = await q.rows("SELECT version, template, variables, note, created_at FROM prompt_versions WHERE prompt_id=$1 ORDER BY version DESC", prompt_id)
    p["promotions"] = await q.rows("SELECT from_version, to_version, at FROM prompt_promotions WHERE prompt_id=$1 ORDER BY id DESC LIMIT 20", prompt_id)
    return p


@router.post("/prompts", status_code=201)
async def create_prompt(p: PromptIn):
    r = await one("WITH n AS (INSERT INTO prompts (name) VALUES ($1) RETURNING id) INSERT INTO prompt_versions (prompt_id,version,template,variables,note) "
                  "SELECT id,1,$2,$3,$4 FROM n RETURNING prompt_id AS id, version", p.name, p.template, variables_in(p.template), p.note)
    return r


@router.post("/prompts/{prompt_id}/versions", status_code=201)
async def add_version(prompt_id: int, v: VersionIn):
    pool = await db()
    async with pool.acquire() as c, c.transaction():
        if not await c.fetchval("SELECT 1 FROM prompts WHERE id=$1 FOR UPDATE", prompt_id):
            raise HTTPException(404, "Not found.")
        n = await c.fetchval("INSERT INTO prompt_versions (prompt_id,version,template,variables,note) SELECT $1, max(version)+1, $2,$3,$4 "
                             "FROM prompt_versions WHERE prompt_id=$1 RETURNING version", prompt_id, v.template, variables_in(v.template), v.note)
    await config_changed()
    return {"version": n}


class PromoteIn(In):
    version: int


@router.post("/prompts/{prompt_id}/promote")
async def promote(prompt_id: int, p: PromoteIn):
    """Make a version live. Gateways pick it up at once; rolling back is promoting the old version."""
    pool = await db()
    async with pool.acquire() as c, c.transaction():
        row = await c.fetchrow("SELECT live_version FROM prompts WHERE id=$1 FOR UPDATE", prompt_id)
        if not row or not await c.fetchval("SELECT 1 FROM prompt_versions WHERE prompt_id=$1 AND version=$2", prompt_id, p.version):
            raise HTTPException(404, "No such prompt version.")
        await c.execute("UPDATE prompts SET live_version=$2 WHERE id=$1", prompt_id, p.version)
        await c.execute("INSERT INTO prompt_promotions (prompt_id,from_version,to_version) VALUES ($1,$2,$3)", prompt_id, row["live_version"], p.version)
    await config_changed()
    return {"live_version": p.version, "previous": row["live_version"]}


# ---- datasets and eval runs ----

class Item(In):
    input: str = Field(max_length=20_000)
    expected: str = Field(max_length=20_000)
    variables: dict = {}


class DatasetIn(In):
    name: str = Field(min_length=1, max_length=80)
    scorer: Literal["exact", "contains", "json", "judge"] = "exact"
    items: list[Item] = Field(min_length=1, max_length=1000)


@router.get("/datasets")
async def datasets():
    return await q.rows("SELECT d.*, (SELECT count(*) FROM dataset_items i WHERE i.dataset_id=d.id)::int AS items FROM datasets d ORDER BY name")


@router.get("/datasets/{dataset_id}")
async def dataset(dataset_id: int):
    d = await one("SELECT * FROM datasets WHERE id=$1", dataset_id)
    d["items"] = await q.rows("SELECT id, input, variables, expected FROM dataset_items WHERE dataset_id=$1 ORDER BY id", dataset_id)
    return d


@router.post("/datasets", status_code=201)
async def create_dataset(d: DatasetIn):
    pool = await db()
    async with pool.acquire() as c:
        try:
            async with c.transaction():
                i = await c.fetchval("INSERT INTO datasets (name,scorer) VALUES ($1,$2) RETURNING id", d.name, d.scorer)
                await c.executemany("INSERT INTO dataset_items (dataset_id,input,expected,variables) VALUES ($1,$2,$3,$4)",
                                    [(i, x.input, x.expected, x.variables) for x in d.items])
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, "That name is already taken.") from None
    return {"id": i}


class RunIn(In):
    prompt_id: int
    dataset_id: int
    versions: list[int] = Field(min_length=1, max_length=5)
    models: list[str] = Field(min_length=1, max_length=5)


@router.get("/evals")
async def evals():
    return await q.rows("SELECT r.*, p.name AS prompt, d.name AS dataset, (SELECT count(*) FROM eval_results e WHERE e.run_id=r.id)::int AS finished, "
                        "(cardinality(versions)*cardinality(models)*(SELECT count(*) FROM dataset_items i WHERE i.dataset_id=r.dataset_id))::int AS total "
                        "FROM eval_runs r JOIN prompts p ON p.id=r.prompt_id JOIN datasets d ON d.id=r.dataset_id ORDER BY r.id DESC LIMIT 50")


@router.post("/evals", status_code=201)
async def start_eval(r: RunIn):
    check_models(r.models)
    versions = sorted(set(r.versions))
    have = {x["version"] for x in await q.rows("SELECT version FROM prompt_versions WHERE prompt_id=$1", r.prompt_id)}
    if not set(versions) <= have:
        raise HTTPException(422, f"This prompt has no version {min(set(versions) - have)}.")
    return await one("INSERT INTO eval_runs (prompt_id,dataset_id,versions,models) VALUES ($1,$2,$3,$4) RETURNING id",
                     r.prompt_id, r.dataset_id, versions, list(dict.fromkeys(r.models)))


@router.get("/evals/{run_id}")
async def eval_run(run_id: int):
    r = await one("SELECT r.*, p.name AS prompt, p.live_version, d.name AS dataset, d.scorer FROM eval_runs r JOIN prompts p ON p.id=r.prompt_id "
                  "JOIN datasets d ON d.id=r.dataset_id WHERE r.id=$1", run_id)
    r["summary"] = await q.eval_summary(run_id)
    r["results"] = await q.rows("SELECT e.item_id, i.input, i.expected, e.version, e.model, e.output, e.correct, e.latency_ms, e.trace_id, e.error "
                                "FROM eval_results e JOIN dataset_items i ON i.id=e.item_id WHERE run_id=$1 ORDER BY 1,4,5", run_id)
    return r


# ---- A/B experiments ----

class ExperimentIn(In):
    name: str = Field(min_length=1, max_length=80)
    team_id: int | None = None
    prompt_name: str | None = None
    a_model: str | None = None
    a_version: int | None = None
    b_model: str | None = None
    b_version: int | None = None
    split_b: int = Field(50, ge=0, le=100)


@router.get("/experiments")
async def list_experiments():
    out = await q.rows("SELECT e.*, t.name AS team FROM experiments e LEFT JOIN teams t ON t.id=e.team_id ORDER BY e.id DESC")
    for e in out:
        e["metrics"] = await q.experiment_metrics(e["id"])
    return out


@router.post("/experiments", status_code=201)
async def create_experiment(e: ExperimentIn):
    check_models([e.a_model, e.b_model])
    if not (e.team_id or e.prompt_name):
        raise HTTPException(422, "Choose a team, a prompt, or both.")
    if (e.a_model, e.a_version) == (e.b_model, e.b_version):
        raise HTTPException(422, "Both arms are the same.")
    if (e.a_version or e.b_version) and not e.prompt_name:
        raise HTTPException(422, "Prompt versions need a prompt.")
    if e.prompt_name:
        have = {x["version"] for x in await q.rows("SELECT version FROM prompt_versions v JOIN prompts p ON p.id=v.prompt_id WHERE p.name=$1", e.prompt_name)}
        if not {v for v in (e.a_version, e.b_version) if v} <= have or not have:
            raise HTTPException(422, "No such prompt version.")
    cols = list(ExperimentIn.model_fields)
    r = await one(f"INSERT INTO experiments ({','.join(cols)}) VALUES ({','.join(f'${i+1}' for i in range(len(cols)))}) RETURNING id",
                  *[getattr(e, c) for c in cols])
    await config_changed()
    return r


@router.delete("/experiments/{exp_id}")
async def stop_experiment(exp_id: int):
    r = await one("UPDATE experiments SET active=FALSE WHERE id=$1 RETURNING id", exp_id)
    await config_changed()
    return r
