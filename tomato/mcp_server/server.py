"""MCP server: ask the platform questions in plain language ("which team spent the most yesterday?").

Read-only. Over HTTP it is served at /mcp on the control plane and needs the admin or viewer token.
Run it over stdio with: python -m tomato.mcp_server.server
"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from ..control import queries as q
from ..gateway import limits

IST = ZoneInfo("Asia/Kolkata")
mcp = MCPServer("tomato-ai-platform", instructions=(
    "Usage, spend, reliability and prompt data for Tomato's AI platform. Money is in Indian rupees. Days are calendar days in India. "
    "period is one of: today, yesterday, last_7_days, last_30_days, this_month, or a date like 2026-12-25."))


def span(period: str) -> tuple[datetime, datetime]:
    now = datetime.now(IST)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    named = {"today": (day, now), "yesterday": (day - timedelta(days=1), day), "last_7_days": (now - timedelta(days=7), now),
             "last_30_days": (now - timedelta(days=30), now), "this_month": (day.replace(day=1), now)}
    if period in named:
        return named[period]
    try:
        d = date.fromisoformat(period)
    except ValueError:
        raise ValueError("period must be today, yesterday, last_7_days, last_30_days, this_month or YYYY-MM-DD") from None
    start = datetime(d.year, d.month, d.day, tzinfo=IST)
    return start, start + timedelta(days=1)


def _brief(r: dict) -> dict:
    n = r["requests"]
    return {"requests": n, "spend_inr": round(r["cost_inr"], 4), "tokens": r["tokens"], "error_rate": round(r["errors"] / n, 4) if n else 0,
            "fallbacks": r["fallbacks"], "cache_hit_rate": round(r["cache_hits"] / r["cache_lookups"], 4) if r["cache_lookups"] else None,
            "p50_ms": r["p50_ms"] and round(r["p50_ms"]), "p95_ms": r["p95_ms"] and round(r["p95_ms"])}


@mcp.tool()
async def spend_by_team(period: str = "yesterday") -> dict:
    """Spend, requests, tokens, errors and latency for each team, highest spend first."""
    a, b = span(period)
    o = await q.overview(a, b)
    return {"from": a.isoformat(), "to": b.isoformat(), "teams": [{"team": t["name"], **_brief(t)} for t in o["teams"]], "total": _brief(o["total"])}


@mcp.tool()
async def model_health(period: str = "today") -> dict:
    """Requests, error rate, latency and spend for each provider and model."""
    a, b = span(period)
    return {"models": [{"provider": m["provider"], "model": m["model"], **_brief(m)} for m in (await q.overview(a, b))["models"]]}


@mcp.tool()
async def budget_status() -> dict:
    """How much of its budget each team has used in the current period."""
    out = []
    for t in await q.rows("SELECT * FROM teams WHERE NOT is_eval ORDER BY name"):
        u = await limits.usage(t)
        lim = float(t["budget_inr"]) if t["budget_inr"] is not None else None
        out.append({"team": t["name"], "period": t["budget_period"], "used_inr": round(u["inr"], 4), "budget_inr": lim,
                    "used_percent": round(100 * u["inr"] / lim, 1) if lim else None, "used_tokens": u["tokens"], "budget_tokens": t["budget_tokens"]})
    return {"teams": out}


@mcp.tool()
async def recent_failures(limit: int = 20) -> dict:
    """The latest requests that failed or needed a fallback, with every provider attempt."""
    return {"requests": await q.rows(
        "SELECT x.id, x.ts::text, t.name AS team, x.status, x.error, x.provider, x.model, x.fallback, x.attempts FROM traces x "
        "LEFT JOIN teams t ON t.id=x.team_id WHERE x.kind='chat' AND (x.status='error' OR x.fallback) ORDER BY x.ts DESC LIMIT $1", min(max(limit, 1), 100))}


@mcp.tool()
async def live_prompts() -> dict:
    """Which version of every prompt is live, and when it was promoted."""
    return {"prompts": await q.rows(
        "SELECT p.name, p.live_version, (SELECT max(at)::text FROM prompt_promotions x WHERE x.prompt_id=p.id) AS promoted_at, "
        "(SELECT max(version) FROM prompt_versions v WHERE v.prompt_id=p.id) AS newest_version FROM prompts p ORDER BY name")}


@mcp.tool()
async def eval_results(limit: int = 5) -> dict:
    """Accuracy, latency and cost of each prompt version and model in the latest eval runs."""
    runs = await q.rows("SELECT r.id, p.name AS prompt, d.name AS dataset, r.status FROM eval_runs r JOIN prompts p ON p.id=r.prompt_id "
                        "JOIN datasets d ON d.id=r.dataset_id ORDER BY r.id DESC LIMIT $1", min(max(limit, 1), 20))
    for r in runs:
        r["arms"] = await q.eval_summary(r["id"])
    return {"runs": runs}


def http_app():
    # The bearer token protects this endpoint, so the localhost-only Host check would just break deployments.
    return mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                   transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


if __name__ == "__main__":
    mcp.run("stdio")
