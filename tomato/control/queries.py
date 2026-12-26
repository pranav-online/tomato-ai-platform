"""Read queries shared by the admin API and the MCP server."""
from datetime import datetime, timedelta, timezone

from ..common.stores import db

# "error" means we failed the caller. Limits, blocks and bad input are reported separately.
_AGG = """count(*)::int AS requests,
 count(*) FILTER (WHERE status='error')::int AS errors,
 count(*) FILTER (WHERE status IN ('rate_limited','over_budget','blocked','invalid'))::int AS refused,
 count(*) FILTER (WHERE fallback)::int AS fallbacks,
 count(*) FILTER (WHERE cache='hit')::int AS cache_hits,
 count(*) FILTER (WHERE cache IN ('hit','miss'))::int AS cache_lookups,
 COALESCE(sum(cost_inr),0)::float8 AS cost_inr,
 COALESCE(sum(prompt_tokens+completion_tokens),0)::bigint AS tokens,
 percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status='ok') AS p50_ms,
 percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status='ok') AS p95_ms,
 percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms) FILTER (WHERE status='ok') AS overhead_p95_ms"""


async def rows(sql, *a):
    return [dict(r) for r in await (await db()).fetch(sql, *a)]


def since(hours: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


async def overview(start: datetime, end: datetime, team_id: int | None = None) -> dict:
    w = "kind='chat' AND ts >= $1 AND ts < $2 AND ($3::bigint IS NULL OR team_id=$3)"
    secs = max((end - start).total_seconds() / 48, 60)
    step = next((s for s in (60, 300, 900, 1800, 3600, 10800, 21600, 86400) if s >= secs), 86400)
    total = (await rows(f"SELECT {_AGG} FROM traces WHERE {w}", start, end, team_id))[0]
    return {
        "total": total, "bucket_s": step, "start": start, "end": end,
        "series": await rows(f"SELECT date_bin(make_interval(secs => $4), ts, 'epoch') AS t, {_AGG} FROM traces WHERE {w} GROUP BY 1 ORDER BY 1",
                             start, end, team_id, float(step)),
        "teams": await rows(f"SELECT t.id, t.name, x.* FROM (SELECT team_id, {_AGG} FROM traces WHERE {w} GROUP BY team_id) x "
                            "JOIN teams t ON t.id=x.team_id ORDER BY x.cost_inr DESC, x.requests DESC", start, end, team_id),
        "models": await rows(f"SELECT provider, model, {_AGG} FROM traces WHERE {w} AND provider IS NOT NULL AND provider<>'cache' "
                             "GROUP BY 1,2 ORDER BY requests DESC", start, end, team_id),
        "overhead_calls": await rows("SELECT kind, count(*)::int AS requests, COALESCE(sum(cost_inr),0)::float8 AS cost_inr FROM traces "
                                     "WHERE kind<>'chat' AND ts >= $1 AND ts < $2 AND ($3::bigint IS NULL OR team_id=$3) GROUP BY kind",
                                     start, end, team_id)}


async def eval_summary(run_id: int) -> list[dict]:
    return await rows(
        "SELECT version, model, count(*)::int AS items, count(*) FILTER (WHERE correct)::int AS correct, "
        "count(*) FILTER (WHERE error IS NOT NULL)::int AS errors, "
        "(count(*) FILTER (WHERE correct))::float8 / count(*) AS accuracy, "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms, percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms, "
        "COALESCE(sum(cost_inr),0)::float8 AS cost_inr, COALESCE(avg(tokens),0)::float8 AS avg_tokens "
        "FROM eval_results WHERE run_id=$1 GROUP BY 1,2 ORDER BY 1,2", run_id)


async def experiment_metrics(exp_id: int) -> list[dict]:
    return await rows(
        f"SELECT variant, avg(f.score)::float8 AS feedback_avg, count(f.score)::int AS feedback_count, {_AGG} "
        "FROM traces LEFT JOIN feedback f ON f.trace_id=traces.id WHERE experiment_id=$1 AND kind='chat' GROUP BY variant ORDER BY variant", exp_id)


async def shadow_report(start: datetime) -> list[dict]:
    return await rows(
        "SELECT t.name AS team, p.model AS primary_model, s.model AS shadow_model, count(*)::int AS pairs, "
        "count(*) FILTER (WHERE s.status='error')::int AS shadow_errors, avg(s.shadow_similarity)::float8 AS avg_similarity, "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY p.latency_ms - COALESCE(p.overhead_ms,0)) AS primary_p50_ms, "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY s.latency_ms) FILTER (WHERE s.status='ok') AS shadow_p50_ms, "
        "avg(p.cost_inr)::float8 AS primary_cost_inr, avg(s.cost_inr) FILTER (WHERE s.status='ok')::float8 AS shadow_cost_inr "
        "FROM traces s JOIN traces p ON p.id=s.shadow_of JOIN teams t ON t.id=s.team_id WHERE s.kind='shadow' AND s.ts >= $1 "
        "GROUP BY 1,2,3 ORDER BY pairs DESC", start)
