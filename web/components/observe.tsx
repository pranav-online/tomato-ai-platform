"use client";
import { useState } from "react";
import { Any, Drawer, LineChart, Problem, Status, inr, int, ms, pct, useLoad, when } from "./lib";

export function Overview({ openTraces }: { openTraces: (f: Any) => void }) {
  const [hours, setHours] = useState(6);
  const { data: o, error } = useLoad(`/overview?hours=${hours}`, 5000);
  const models = useLoad("/models", 5000).data ?? [];
  const t = o?.total, top = Math.max(...(o?.teams ?? []).map((x: Any) => x.cost_inr), 0);
  const shown = (o?.teams ?? []).slice(0, 8);
  const rest = (o?.teams ?? []).slice(8).reduce((s: number, x: Any) => s + x.cost_inr, 0);
  return <>
    <div className="head"><h1>Overview</h1>
      <select aria-label="Period" value={hours} onChange={e => setHours(+e.target.value)} style={{ width: "auto" }}>
        <option value={1}>Last hour</option><option value={6}>Last 6 hours</option><option value={24}>Last 24 hours</option><option value={168}>Last 7 days</option><option value={720}>Last 30 days</option></select></div>
    <Problem text={error} />
    {o && <>
      <div className="stats">
        {[["Requests", int(t.requests)], ["Spend", inr(t.cost_inr)], ["Error rate", pct(t.errors, t.requests)], ["Median latency", ms(t.p50_ms)], ["p95 latency", ms(t.p95_ms)],
          ["Cache hit rate", pct(t.cache_hits, t.cache_lookups)], ["Saved by fallback", int(t.fallbacks)], ["Gateway overhead, p95", ms(t.overhead_p95_ms)]].map(([k, v]) =>
          <div className="stat" key={k}><b>{v}</b><span>{k}</span></div>)}
      </div>
      <div className="charts">
        <LineChart title="Latency" rows={o.series} fmt={ms} start={o.start} end={o.end} series={[{ name: "p95", color: "var(--s2)", pick: r => r.p95_ms }, { name: "p50", color: "var(--s1)", pick: r => r.p50_ms }]} />
        <LineChart title="Error rate" rows={o.series} fmt={n => n.toFixed(n < 10 && n % 1 ? 1 : 0) + "%"} start={o.start} end={o.end} series={[{ name: "Error rate", color: "var(--s1)", pick: r => r.requests ? 100 * r.errors / r.requests : null }]} />
        <div><h2>Spend by team</h2><div className="bars">
          {shown.map((x: Any) => <div className="bar" key={x.id} title={`${x.name}: ${inr(x.cost_inr)} over ${int(x.requests)} requests`}>
            <button className="link clip" onClick={() => openTraces({ team_id: x.id })}>{x.name}</button>
            <div className="track"><div className="fill" style={{ width: `${top ? 100 * x.cost_inr / top : 0}%` }} /></div><span className="num">{inr(x.cost_inr)}</span></div>)}
          {rest > 0 && <div className="bar"><span className="muted">Everyone else</span><div className="track"><div className="fill" style={{ width: `${100 * Math.min(1, rest / top)}%` }} /></div><span className="num">{inr(rest)}</span></div>}
          {!shown.length && <p className="muted">No spend yet. Send a request with a team key and it appears here within seconds.</p>}</div></div>
        <LineChart title="Requests" rows={o.series} fmt={n => int(Math.round(n * 10) / 10)} start={o.start} end={o.end} series={[{ name: "Requests", color: "var(--s1)", pick: r => r.requests }]} />
      </div>
      <div className="section"><h2>Teams</h2><div className="scroll"><table><thead><tr><th>Team</th>{["Requests", "Spend", "Tokens", "Error rate", "Refused", "p50", "p95", "Cache hits"].map(h => <th key={h} className="num">{h}</th>)}</tr></thead>
        <tbody>{o.teams.slice(0, 30).map((x: Any) => <tr key={x.id}><td>{x.name}</td><td className="num">{int(x.requests)}</td><td className="num">{inr(x.cost_inr)}</td><td className="num">{int(x.tokens)}</td>
          <td className="num">{pct(x.errors, x.requests)}</td><td className="num">{int(x.refused)}</td><td className="num">{ms(x.p50_ms)}</td><td className="num">{ms(x.p95_ms)}</td><td className="num">{pct(x.cache_hits, x.cache_lookups)}</td></tr>)}</tbody></table></div>
        <p className="muted small" style={{ marginTop: 8 }}>Refused counts requests stopped by a limit, a blocked topic or bad input. They are not errors.</p></div>
    </>}
    <div className="section"><h2>Models</h2><div className="scroll"><table><thead><tr><th>Model</th><th>Provider</th><th>Circuit</th><th className="num">Measured latency</th><th className="num">Input, $ per 1M</th><th className="num">Output, $ per 1M</th><th className="num">Quality</th></tr></thead>
      <tbody>{models.map((m: Any) => <tr key={m.name}><td>{m.name}</td><td>{m.provider}</td><td><Status s={m.state} />{m.retry_in_s > 0 && <span className="muted small"> retry in {m.retry_in_s}s</span>}</td>
        <td className="num">{ms(m.latency_ms)}</td><td className="num">{m.in_usd}</td><td className="num">{m.out_usd}</td><td className="num">{m.quality}</td></tr>)}</tbody></table></div>
      {!models.length && <p className="note">No provider is active. Set at least two provider API keys and restart the gateway.</p>}</div>
  </>;
}

const RESULT: Record<string, string> = { ok: "answered", server: "failed", timeout: "timed out", connect: "could not connect", rate_limit: "rate limited", auth: "refused our key", bad_request: "rejected the request", skipped: "skipped, circuit open" };

function Journey({ t }: { t: Any }) {
  const total = Math.max(t.latency_ms, 1), own = Math.max(0, t.overhead_ms ?? 0);
  let at = own;
  const legs = (t.attempts as Any[]).map(a => {
    const start = at, dur = a.ms ?? 0;
    at += dur + (a.pause_ms ?? 0);
    return { ...a, start, dur };
  });
  // A stream keeps running after its first token, which is where the attempt timer stops.
  const last = legs.at(-1);
  if (t.stream && last?.result === "ok") last.dur = Math.max(last.dur, total - last.start);
  const span = Math.max(total, at);
  return <div className="journey">
    <div className="leg"><span>Gateway work</span><div className="lane"><div className="run own" style={{ left: 0, width: `${100 * own / span}%` }} /></div><span className="num">{ms(own)}</span></div>
    {legs.map((l, i) => <div className="leg" key={i}><span>{l.model}</span><div className="lane">{l.result !== "skipped" && <div className={`run ${l.result === "ok" ? "" : "bad"}`} style={{ left: `${100 * l.start / span}%`, width: `${Math.min(100 - 100 * l.start / span, 100 * l.dur / span)}%` }} />}</div>
      <span className="num">{l.result === "skipped" ? "0 ms" : ms(l.dur)}</span><small>{l.provider} {RESULT[l.result] ?? l.result}{l.error ? `: ${l.error}` : ""}</small></div>)}
    {t.cache === "hit" && <p className="note good">Answered from the semantic cache at {(100 * t.cache_similarity).toFixed(1)}% similarity. No provider was called.</p>}
  </div>;
}

export function TraceDrawer({ id, onClose }: { id: string; onClose: () => void }) {
  const { data: t, error } = useLoad(`/traces/${id}`);
  return <Drawer onClose={onClose} title="Request trace"><Problem text={error} />{t && <div className="stack">
    <div className="row"><Status s={t.status} />{t.fallback && <span className="tag warn">Fell back</span>}{t.repaired && <span className="tag warn">JSON repaired</span>}{t.stream && <span className="tag">Streamed</span>}<code>{t.id}</code></div>
    {t.error && <p className="note bad">{t.error}</p>}
    <Journey t={t} />
    <div className="stats">{[["Total", ms(t.latency_ms)], ["First token", ms(t.ttft_ms)], ["Tokens in", int(t.prompt_tokens)], ["Tokens out", int(t.completion_tokens)], ["Cost", inr(t.cost_inr)]].map(([k, v]) => <div className="stat" key={k}><b>{v}</b><span>{k}</span></div>)}</div>
    <table><tbody>{([["Time", when(t.ts)], ["Team", t.team], ["Asked for", t.requested_model], ["Route", t.route], ["Answered by", t.model && `${t.model} (${t.provider})`], ["Cache", t.cache],
      ["Prompt", t.prompt_name && `${t.prompt_name}, version ${t.prompt_version}`], ["Experiment arm", t.variant?.toUpperCase()], ["Conversation", t.session_id],
      ["Redacted", Object.entries(t.redactions).map(([k, n]) => `${n} ${k.toLowerCase()}`).join(", ")]] as [string, string][]).filter(([, v]) => v).map(([k, v]) => <tr key={k}><td className="muted" style={{ width: 140 }}>{k}</td><td>{v}</td></tr>)}</tbody></table>
    {t.input_preview && <><h3>Last user message, redacted</h3><pre>{t.input_preview}</pre></>}
    {t.output_preview && <><h3>Answer, redacted</h3><pre>{t.output_preview}</pre></>}
    {t.shadows.map((s: Any) => <div key={s.id} className="stack"><h3>Shadow answer from {s.model}</h3><p className="muted small">{ms(s.latency_ms)}, {inr(s.cost_inr)}{s.shadow_similarity != null && `, ${(100 * s.shadow_similarity).toFixed(0)}% similar`}</p><pre>{s.output_preview || "Failed"}</pre></div>)}
  </div>}</Drawer>;
}

export function Traces({ filter, setFilter }: { filter: Any; setFilter: (f: Any) => void }) {
  const [open, setOpen] = useState<string | null>(null);
  const teams = useLoad("/teams?include_eval=true").data ?? [];
  const qs = new URLSearchParams(Object.entries(filter).filter(([, v]) => v !== "" && v != null) as [string, string][]);
  const { data, error } = useLoad(`/traces?limit=100&${qs}`, 4000);
  const set = (k: string, v: string) => setFilter({ ...filter, [k]: v });
  const Pick = ({ k, all, opts }: { k: string; all: string; opts: [string, string][] }) => <select aria-label={all} value={filter[k] ?? ""} onChange={e => set(k, e.target.value)}><option value="">{all}</option>{opts.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select>;
  return <><div className="head"><h1>Traces</h1><div className="row">
    {Pick({ k: "team_id", all: "All teams", opts: teams.map((t: Any) => [String(t.id), t.name]) })}
    {Pick({ k: "status", all: "Any result", opts: [["ok", "OK"], ["error", "Failed"], ["rate_limited", "Rate limited"], ["over_budget", "Over budget"], ["blocked", "Blocked topic"], ["invalid", "Bad request"]] })}
    {Pick({ k: "fallback", all: "Fallback or not", opts: [["true", "Fell back"], ["false", "First choice"]] })}
    {Pick({ k: "cache", all: "Any cache result", opts: [["hit", "Cache hit"], ["miss", "Cache miss"], ["bypass", "Not cacheable"]] })}
    {Pick({ k: "kind", all: "All kinds", opts: [["chat", "Requests"], ["shadow", "Shadow"], ["guardrail", "Guardrail checks"]] })}
  </div></div>
    {filter.session_id && <p className="note" style={{ marginBottom: 14 }}>Showing one conversation. <button className="link" onClick={() => set("session_id", "")}>Show all</button></p>}
    <Problem text={error} />
    <div className="scroll"><table><thead><tr><th>Time</th><th>Team</th><th>Message</th><th>Answered by</th><th>Result</th><th className="num">Tokens</th><th className="num">Cost</th><th className="num">Latency</th></tr></thead><tbody>
      {(data ?? []).map((t: Any) => <tr key={t.id} className="pick" onClick={() => setOpen(t.id)}><td style={{ whiteSpace: "nowrap" }}><button className="link" onClick={e => { e.stopPropagation(); setOpen(t.id); }}>{when(t.ts)}</button></td><td>{t.team}</td><td><div className="clip">{t.input_preview}</div></td>
        <td>{t.cache === "hit" ? "Cache" : t.model ?? "–"}</td><td><Status s={t.status} /> {t.fallback && <span className="tag warn">Fell back</span>} {t.kind !== "chat" && <span className="tag">{t.kind}</span>}</td>
        <td className="num">{int(t.prompt_tokens + t.completion_tokens)}</td><td className="num">{inr(t.cost_inr)}</td><td className="num">{ms(t.latency_ms)}</td></tr>)}</tbody></table></div>
    {data && !data.length && <p className="note" style={{ marginTop: 14 }}>No traces match. Clear a filter, or send a request.</p>}
    {open && <TraceDrawer id={open} onClose={() => setOpen(null)} />}</>;
}
