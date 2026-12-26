"use client";
import { useEffect, useState } from "react";
import { Any, Drawer, Field, Problem, Status, api, inr, int, ms, pct, useAction, useLoad, when } from "./lib";

const POLICY: Record<string, string> = { cheapest: "Cheapest", fastest: "Fastest", best: "Best quality" };
const EMPTY = { name: "", policy: "cheapest", budget_inr: null, budget_tokens: null, budget_period: "monthly", blocked_topics: [], cache_enabled: true, cache_threshold: 0.88, cache_ttl_s: 3600, shadow_model: null, shadow_pct: 0 };
const numOrNull = (v: string) => v === "" ? null : +v;

export function Teams({ admin }: { admin: boolean }) {
  const { data, error, reload } = useLoad("/teams");
  const [open, setOpen] = useState<number | "new" | null>(null);
  return <><div className="head"><h1>Teams</h1>{admin && <button className="btn main" onClick={() => setOpen("new")}>Add team</button>}</div><Problem text={error} />
    <div className="scroll"><table><thead><tr><th>Team</th><th>Routing</th><th>Budget used</th><th>Blocked topics</th><th>Cache</th><th className="num">Active keys</th></tr></thead><tbody>
      {(data ?? []).map((t: Any) => { const p = t.budget_inr ? 100 * t.used.inr / t.budget_inr : 0; return <tr key={t.id}><td><button className="link" onClick={() => setOpen(t.id)}>{t.name}</button></td><td>{POLICY[t.policy]}</td>
        <td>{inr(t.used.inr)}{t.budget_inr != null ? ` of ${inr(t.budget_inr)} ${t.budget_period}` : ", no limit"}{t.budget_inr != null && <div className="meter"><i className={p >= 80 ? "hot" : ""} style={{ width: `${Math.min(100, p)}%` }} /></div>}</td>
        <td>{t.blocked_topics.join(", ") || "None"}</td><td>{t.cache_enabled ? `On, ${Math.round(100 * t.cache_threshold)}% match` : "Off"}</td><td className="num">{t.active_keys}</td></tr>; })}</tbody></table></div>
    {open && <TeamDrawer id={open} admin={admin} onClose={() => { setOpen(null); reload(); }} onCreated={setOpen} />}</>;
}

function TeamDrawer({ id, admin, onClose, onCreated }: { id: number | "new"; admin: boolean; onClose: () => void; onCreated: (id: number) => void }) {
  const { data, reload } = useLoad(id === "new" ? null : `/teams/${id}`);
  const models: Any[] = useLoad("/models").data ?? [];
  const [f, setF] = useState<Any>(id === "new" ? EMPTY : null);
  const [topics, setTopics] = useState("");
  const [saved, setSaved] = useState(false);
  const [key, setKey] = useState({ label: "", rpm: 60 });
  const [fresh, setFresh] = useState("");
  const [route, setRoute] = useState<Any>({ name: "", policy: "cheapest", models: [] });
  const save = useAction(), keys = useAction(), routes = useAction(), purge = useAction();
  useEffect(() => { if (data) { setF(Object.fromEntries(Object.keys(EMPTY).map(k => [k, data[k]]))); setTopics(data.blocked_topics.join(", ")); } }, [data]);
  const set = (k: string, v: unknown) => { setF({ ...f, [k]: v }); setSaved(false); };
  const submit = () => save.run(async () => {
    const body = { ...f, blocked_topics: topics.split(",").map((s: string) => s.trim()).filter(Boolean) };
    if (id === "new") onCreated((await api("/teams", "POST", body)).id); else { await api(`/teams/${id}`, "PUT", body); setSaved(true); reload(); }
  });
  return <Drawer onClose={onClose} title={id === "new" ? "Add team" : data?.name ?? "Team"}>{f && <div className="stack">
    <fieldset disabled={!admin} style={{ border: 0, padding: 0, margin: 0 }}><form onSubmit={e => { e.preventDefault(); submit(); }}><div className="form">
      <Field label="Name"><input required value={f.name} onChange={e => set("name", e.target.value)} /></Field>
      <Field label="Routing" hint="Used when a request names no known model"><select value={f.policy} onChange={e => set("policy", e.target.value)}>{Object.entries(POLICY).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></Field>
      <Field label="Budget in ₹" hint="Leave empty for no limit"><input type="number" min="0" step="any" value={f.budget_inr ?? ""} onChange={e => set("budget_inr", numOrNull(e.target.value))} /></Field>
      <Field label="Budget in tokens" hint="Leave empty for no limit"><input type="number" min="0" value={f.budget_tokens ?? ""} onChange={e => set("budget_tokens", numOrNull(e.target.value))} /></Field>
      <Field label="Budget resets"><select value={f.budget_period} onChange={e => set("budget_period", e.target.value)}><option value="daily">Every day</option><option value="monthly">Every month</option><option value="total">Never</option></select></Field>
      <Field label="Blocked topics" hint="Separate with commas"><input value={topics} onChange={e => { setTopics(e.target.value); setSaved(false); }} placeholder="politics, medical advice" /></Field>
      <Field label="Shadow model" hint="Gets a copy of some requests; callers never see its answers"><select value={f.shadow_model ?? ""} onChange={e => set("shadow_model", e.target.value || null)}><option value="">None</option>{models.map(m => <option key={m.name}>{m.name}</option>)}</select></Field>
      <Field label="Shadow share, %"><input type="number" min="0" max="100" value={f.shadow_pct} onChange={e => set("shadow_pct", +e.target.value)} /></Field>
      <Field label="Cache similarity" hint="Between 0 and 1. Higher is stricter"><input type="number" min="0" max="1" step="0.01" value={f.cache_threshold} onChange={e => set("cache_threshold", +e.target.value)} /></Field>
      <Field label="Cache lifetime, seconds"><input type="number" min="1" value={f.cache_ttl_s} onChange={e => set("cache_ttl_s", +e.target.value)} /></Field>
      <label className="check wide"><input type="checkbox" checked={f.cache_enabled} onChange={e => set("cache_enabled", e.target.checked)} />Use the semantic cache</label>
    </div>{admin && <div className="row" style={{ marginTop: 16 }}><button className="btn main" disabled={save.busy}>{id === "new" ? "Add team" : "Save changes"}</button>{saved && <span className="tag good">Saved, live now</span>}
      {id !== "new" && <button type="button" className="btn" disabled={purge.busy} onClick={() => purge.run(() => api(`/teams/${id}/cache`, "DELETE"))}>Clear cache</button>}</div>}</form></fieldset>
    <Problem text={save.error || purge.error} />
    {data && <><div className="section"><h2>API keys</h2>{fresh && <div className="note good" style={{ marginBottom: 12 }}><p>Copy this key now. It is not shown again.</p><code style={{ overflowWrap: "anywhere" }}>{fresh}</code></div>}
      <table><thead><tr><th>Label</th><th>Key</th><th className="num">Requests per minute</th><th></th></tr></thead><tbody>{data.keys.map((k: Any) => <tr key={k.id}><td>{k.label}</td><td><code>{k.prefix}…</code></td><td className="num">{k.rpm}</td>
        <td className="num">{k.revoked_at ? <span className="muted">Revoked</span> : admin && <button className="btn danger" onClick={() => confirm(`Revoke "${k.label}"? Apps using it stop working at once.`) && keys.run(async () => { await api(`/keys/${k.id}`, "DELETE"); reload(); })}>Revoke</button>}</td></tr>)}</tbody></table>
      {admin && <form className="row" style={{ marginTop: 12 }} onSubmit={e => { e.preventDefault(); keys.run(async () => { setFresh((await api(`/teams/${id}/keys`, "POST", { label: key.label || "default", rpm: key.rpm })).api_key); reload(); }); }}>
        <input aria-label="Key label" placeholder="Label" value={key.label} onChange={e => setKey({ ...key, label: e.target.value })} /><input aria-label="Requests per minute" type="number" min="0" style={{ width: 90 }} value={key.rpm} onChange={e => setKey({ ...key, rpm: +e.target.value })} /><span className="muted small">per minute</span><button className="btn" disabled={keys.busy}>Create key</button></form>}<Problem text={keys.error} /></div>
      <div className="section"><h2>Named routes</h2><p className="muted small" style={{ marginBottom: 8 }}>Send a route name as the model, and it uses that route's policy.</p>
        {data.routes.length > 0 && <table><tbody>{data.routes.map((r: Any) => <tr key={r.id}><td><code>{r.name}</code></td><td>{POLICY[r.policy]}</td><td>{r.models.join(", ") || "Any model"}</td><td className="num">{admin && <button className="btn danger" onClick={() => routes.run(async () => { await api(`/routes/${r.id}`, "DELETE"); reload(); })}>Delete</button>}</td></tr>)}</tbody></table>}
        {admin && <form className="row" style={{ marginTop: 12 }} onSubmit={e => { e.preventDefault(); routes.run(async () => { await api(`/teams/${id}/routes`, "POST", route); setRoute({ ...route, name: "" }); reload(); }); }}>
          <input required aria-label="Route name" placeholder="support-chat" value={route.name} onChange={e => setRoute({ ...route, name: e.target.value })} /><select aria-label="Policy" value={route.policy} onChange={e => setRoute({ ...route, policy: e.target.value })}>{Object.entries(POLICY).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
          <select aria-label="Models" value={route.models[0] ?? ""} onChange={e => setRoute({ ...route, models: e.target.value ? [e.target.value] : [] })}><option value="">Any model</option>{models.map(m => <option key={m.name}>{m.name}</option>)}</select><button className="btn" disabled={routes.busy}>Add route</button></form>}<Problem text={routes.error} /></div></>}
  </div>}</Drawer>;
}

export function Prompts({ admin }: { admin: boolean }) {
  const list = useLoad("/prompts");
  const [id, setId] = useState<number | null>(null);
  const current = id ?? list.data?.[0]?.id ?? null;
  const p = useLoad(current ? `/prompts/${current}` : null);
  const [draft, setDraft] = useState<{ template: string; note: string } | null>(null);
  const [fresh, setFresh] = useState<{ name: string; template: string } | null>(null);
  const act = useAction();
  const done = async () => { await Promise.all([p.reload(), list.reload()]); };
  return <><div className="head"><h1>Prompts</h1>{admin && <button className="btn main" onClick={() => setFresh({ name: "", template: "" })}>Add prompt</button>}</div><Problem text={list.error || act.error} />
    <div className="row" style={{ marginBottom: 20 }}><select aria-label="Prompt" value={current ?? ""} onChange={e => { setId(+e.target.value); setDraft(null); }}>{(list.data ?? []).map((x: Any) => <option key={x.id} value={x.id}>{x.name}</option>)}</select>
      {p.data && <span>{p.data.live_version ? <>Version {p.data.live_version} is live</> : "No version is live yet"}</span>}</div>
    {p.data && <div className="stack">{admin && !draft && <div><button className="btn" onClick={() => setDraft({ template: p.data.versions[0].template, note: "" })}>Write version {p.data.versions[0].version + 1}</button></div>}
      {draft && <form className="stack" onSubmit={e => { e.preventDefault(); act.run(async () => { await api(`/prompts/${current}/versions`, "POST", draft); setDraft(null); await done(); }); }}>
        <Field label="Template" hint="Put variables in double braces, like {{customer_name}}"><textarea rows={14} value={draft.template} onChange={e => setDraft({ ...draft, template: e.target.value })} /></Field><Field label="What changed"><input value={draft.note} onChange={e => setDraft({ ...draft, note: e.target.value })} /></Field>
        <div className="row"><button className="btn main" disabled={act.busy}>Save version</button><button type="button" className="btn" onClick={() => setDraft(null)}>Discard</button><span className="muted small">Saving does not make it live.</span></div></form>}
      {p.data.versions.map((v: Any) => { const live = v.version === p.data.live_version; return <div key={v.version} className="stack" style={{ gap: 8, marginTop: 10 }}><div className="row"><h2>Version {v.version}</h2>{live && <span className="tag good">Live</span>}<span className="muted small">{v.note} {when(v.created_at)}</span>
        {admin && !live && <button className="btn" disabled={act.busy} onClick={() => act.run(async () => { await api(`/prompts/${current}/promote`, "POST", { version: v.version }); await done(); })}>{p.data.live_version && v.version < p.data.live_version ? "Roll back to this" : "Make live"}</button>}</div><pre>{v.template}</pre></div>; })}
      {p.data.promotions.length > 0 && <div className="section"><h2>Release history</h2><table><tbody>{p.data.promotions.map((x: Any, i: number) => <tr key={i}><td style={{ width: 200 }}>{when(x.at)}</td><td>{x.from_version ? `Version ${x.from_version} replaced by version ${x.to_version}` : `Version ${x.to_version} went live`}</td></tr>)}</tbody></table></div>}</div>}
    {fresh && <Drawer title="Add prompt" onClose={() => setFresh(null)}><form className="stack" onSubmit={e => { e.preventDefault(); act.run(async () => { const r = await api("/prompts", "POST", fresh); setFresh(null); await list.reload(); setId(r.id); }); }}>
      <Field label="Name" hint="Letters, numbers, dots and dashes"><input required pattern="[\w.\-]+" value={fresh.name} onChange={e => setFresh({ ...fresh, name: e.target.value })} /></Field><Field label="Template"><textarea required rows={12} value={fresh.template} onChange={e => setFresh({ ...fresh, template: e.target.value })} /></Field><Problem text={act.error} /><div><button className="btn main" disabled={act.busy}>Add prompt</button></div></form></Drawer>}</>;
}

const toggle = (xs: Any[], x: Any) => xs.includes(x) ? xs.filter(y => y !== x) : [...xs, x];

export function Evals({ admin }: { admin: boolean }) {
  const runs = useLoad("/evals", 3000), prompts: Any[] = useLoad("/prompts").data ?? [], sets = useLoad("/datasets"), models: Any[] = useLoad("/models").data ?? [];
  const [sel, setSel] = useState<number | null>(null);
  const [form, setForm] = useState<Any>({ prompt_id: null, dataset_id: null, versions: [], models: [] });
  const [data, setData] = useState<{ name: string; scorer: string; lines: string } | null>(null);
  const act = useAction();
  const pid = form.prompt_id ?? prompts.find(p => p.versions > 1)?.id ?? prompts[0]?.id, did = form.dataset_id ?? sets.data?.[0]?.id;
  const versions = Array.from({ length: prompts.find(p => p.id === pid)?.versions ?? 0 }, (_, i) => i + 1);
  const run = sel ?? runs.data?.[0]?.id ?? null;
  return <><div className="head"><h1>Evals</h1>{admin && <button className="btn" onClick={() => setData({ name: "", scorer: "exact", lines: "" })}>Add dataset</button>}</div><Problem text={act.error || runs.error} />
    {admin && <form className="note stack" onSubmit={e => { e.preventDefault(); act.run(async () => { const r = await api("/evals", "POST", { ...form, prompt_id: pid, dataset_id: did }); setSel(r.id); await runs.reload(); }); }}><div className="form">
      <Field label="Prompt"><select value={pid ?? ""} onChange={e => setForm({ ...form, prompt_id: +e.target.value, versions: [] })}>{prompts.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}</select></Field>
      <Field label="Dataset"><select value={did ?? ""} onChange={e => setForm({ ...form, dataset_id: +e.target.value })}>{(sets.data ?? []).map((d: Any) => <option key={d.id} value={d.id}>{d.name}, {d.items} items</option>)}</select></Field></div>
      <div className="row"><b>Versions</b>{versions.map(v => <label className="check" key={v}><input type="checkbox" checked={form.versions.includes(v)} onChange={() => setForm({ ...form, versions: toggle(form.versions, v) })} />{v}</label>)}</div>
      <div className="row"><b>Models</b>{models.map(m => <label className="check" key={m.name}><input type="checkbox" checked={form.models.includes(m.name)} onChange={() => setForm({ ...form, models: toggle(form.models, m.name) })} />{m.name}</label>)}</div>
      <div><button className="btn main" disabled={act.busy || !form.versions.length || !form.models.length}>Run comparison</button></div></form>}
    {run && <EvalRun key={run} id={run} admin={admin} />}
    <div className="section"><h2>All runs</h2><div className="scroll"><table><tbody>{(runs.data ?? []).map((r: Any) => <tr key={r.id}><td><button className="link" onClick={() => setSel(r.id)}>Run {r.id}</button></td><td>{r.prompt} on {r.dataset}</td><td>Versions {r.versions.join(", ")}</td><td>{r.models.join(", ")}</td><td><Status s={r.status} /> {r.status === "running" && `${r.finished} of ${r.total}`}</td><td className="num">{when(r.created_at)}</td></tr>)}</tbody></table></div>{runs.data && !runs.data.length && <p className="muted">No runs yet. Pick two versions and two models above.</p>}</div>
    {data && <Drawer title="Add dataset" onClose={() => setData(null)}><form className="stack" onSubmit={e => { e.preventDefault(); act.run(async () => {
      const items = data.lines.split("\n").filter(l => l.trim()).map((l, i) => { try { return JSON.parse(l); } catch { throw new Error(`Line ${i + 1} is not valid JSON.`); } });
      await api("/datasets", "POST", { name: data.name, scorer: data.scorer, items }); setData(null); await sets.reload(); }); }}><Field label="Name"><input required value={data.name} onChange={e => setData({ ...data, name: e.target.value })} /></Field>
      <Field label="An answer is correct when"><select value={data.scorer} onChange={e => setData({ ...data, scorer: e.target.value })}><option value="exact">It equals the expected text</option><option value="contains">It contains the expected text</option><option value="json">Its JSON fields match</option><option value="judge">An LLM judge agrees with the reference</option></select></Field>
      <Field label="Items, one JSON object per line" hint={'{"input": "My food was late", "expected": "late_delivery", "variables": {"company": "Tomato"}}'}><textarea required rows={12} value={data.lines} onChange={e => setData({ ...data, lines: e.target.value })} /></Field><Problem text={act.error} /><div><button className="btn main">Add dataset</button></div></form></Drawer>}</>;
}

function EvalRun({ id, admin }: { id: number; admin: boolean }) {
  const { data: r, reload } = useLoad(`/evals/${id}`, 2500);
  const act = useAction();
  if (!r) return null;
  const best = Math.max(...r.summary.map((s: Any) => s.accuracy)), wrong = r.results.filter((x: Any) => !x.correct);
  return <div className="section"><div className="row" style={{ marginBottom: 10 }}><h2>Run {r.id}: {r.prompt} on {r.dataset}</h2><Status s={r.status} /></div><Problem text={r.error || act.error} />
    <div className="scroll"><table><thead><tr><th>Version</th><th>Model</th><th className="num">Accuracy</th><th className="num">Correct</th><th className="num">p50</th><th className="num">p95</th><th className="num">Cost of run</th><th className="num">Tokens each</th><th></th></tr></thead><tbody>
      {r.summary.map((s: Any) => <tr key={`${s.version}${s.model}`}><td>Version {s.version}{s.version === r.live_version && " (live)"}</td><td>{s.model}</td><td className="num"><b>{pct(s.correct, s.items)}</b> {s.accuracy === best && best > 0 && <span className="tag good">Best</span>}</td><td className="num">{s.correct} of {s.items}{s.errors > 0 && `, ${s.errors} failed`}</td><td className="num">{ms(s.p50_ms)}</td><td className="num">{ms(s.p95_ms)}</td><td className="num">{inr(s.cost_inr)}</td><td className="num">{Math.round(s.avg_tokens)}</td>
        <td className="num">{admin && r.status === "done" && s.version !== r.live_version && s.accuracy === best && <button className="btn" onClick={() => act.run(async () => { await api(`/prompts/${r.prompt_id}/promote`, "POST", { version: s.version }); await reload(); })}>Make version {s.version} live</button>}</td></tr>)}</tbody></table></div>
    {wrong.length > 0 && <details style={{ marginTop: 14 }}><summary style={{ cursor: "pointer", fontWeight: 550 }}>{wrong.length} wrong answers</summary><div className="scroll"><table><thead><tr><th>Input</th><th>Expected</th><th>Version</th><th>Model</th><th>Got</th></tr></thead><tbody>{wrong.slice(0, 60).map((x: Any, i: number) => <tr key={i}><td>{x.input}</td><td>{x.expected}</td><td>{x.version}</td><td>{x.model}</td><td>{x.error || x.output}</td></tr>)}</tbody></table></div></details>}</div>;
}

export function Experiments({ admin }: { admin: boolean }) {
  const exps = useLoad("/experiments", 5000), shadow = useLoad("/shadow", 10000), teams: Any[] = useLoad("/teams").data ?? [], prompts: Any[] = useLoad("/prompts").data ?? [], models: Any[] = useLoad("/models").data ?? [];
  const blank = { name: "", team_id: null, prompt_name: null, a_model: null, a_version: null, b_model: null, b_version: null, split_b: 50 };
  const [f, setF] = useState<Any>(null);
  const act = useAction();
  const versions = Array.from({ length: prompts.find(p => p.name === f?.prompt_name)?.versions ?? 0 }, (_, i) => i + 1);
  const Arm = (k: "a" | "b") => <><Field label={`Model in ${k.toUpperCase()}`}><select value={f[k + "_model"] ?? ""} onChange={e => setF({ ...f, [k + "_model"]: e.target.value || null })}><option value="">Routed as usual</option>{models.map(m => <option key={m.name}>{m.name}</option>)}</select></Field>
    <Field label={`Prompt version in ${k.toUpperCase()}`}><select disabled={!f.prompt_name} value={f[k + "_version"] ?? ""} onChange={e => setF({ ...f, [k + "_version"]: numOrNull(e.target.value) })}><option value="">Live version</option>{versions.map(v => <option key={v}>{v}</option>)}</select></Field></>;
  return <><div className="head"><h1>Experiments</h1>{admin && <button className="btn main" onClick={() => setF(blank)}>Start A/B test</button>}</div><Problem text={exps.error} />
    {(exps.data ?? []).map((e: Any) => <div className="section" key={e.id} style={{ marginTop: 20 }}><div className="row" style={{ marginBottom: 8 }}><h2>{e.name}</h2><span className={`tag ${e.active ? "good" : ""}`}>{e.active ? "Running" : "Stopped"}</span><span className="muted small">{[e.team, e.prompt_name].filter(Boolean).join(", ")}, {e.split_b}% to B</span>{admin && e.active && <button className="btn" onClick={() => act.run(async () => { await api(`/experiments/${e.id}`, "DELETE"); await exps.reload(); })}>Stop</button>}</div>
      <div className="scroll"><table><thead><tr><th>Arm</th><th className="num">Requests</th><th className="num">Average score</th><th className="num">Error rate</th><th className="num">p50</th><th className="num">p95</th><th className="num">Cost per request</th></tr></thead><tbody>{["a", "b"].map(k => { const m = e.metrics.find((x: Any) => x.variant === k); return <tr key={k}><td>{k.toUpperCase()}: {[e[k + "_model"], e[k + "_version"] && `version ${e[k + "_version"]}`].filter(Boolean).join(", ") || "as usual"}</td><td className="num">{int(m?.requests ?? 0)}</td><td className="num">{m?.feedback_count ? `${m.feedback_avg.toFixed(2)} from ${m.feedback_count}` : "–"}</td><td className="num">{m ? pct(m.errors, m.requests) : "–"}</td><td className="num">{ms(m?.p50_ms)}</td><td className="num">{ms(m?.p95_ms)}</td><td className="num">{m ? inr(m.cost_inr / m.requests) : "–"}</td></tr>; })}</tbody></table></div></div>)}
    {exps.data && !exps.data.length && <p className="note">No A/B tests yet. One splits live traffic between two models or prompt versions and compares them.</p>}
    <div className="section"><h2>Shadow traffic, last 7 days</h2><div className="scroll"><table><thead><tr><th>Team</th><th>Live model</th><th>Shadow model</th><th className="num">Pairs</th><th className="num">Answers alike</th><th className="num">Live p50</th><th className="num">Shadow p50</th><th className="num">Live cost</th><th className="num">Shadow cost</th><th className="num">Shadow failures</th></tr></thead><tbody>{(shadow.data ?? []).map((s: Any, i: number) => <tr key={i}><td>{s.team}</td><td>{s.primary_model}</td><td>{s.shadow_model}</td><td className="num">{s.pairs}</td><td className="num">{s.avg_similarity == null ? "–" : pct(s.avg_similarity, 1)}</td><td className="num">{ms(s.primary_p50_ms)}</td><td className="num">{ms(s.shadow_p50_ms)}</td><td className="num">{inr(s.primary_cost_inr)}</td><td className="num">{inr(s.shadow_cost_inr)}</td><td className="num">{pct(s.shadow_errors, s.pairs)}</td></tr>)}</tbody></table></div>
      {shadow.data && !shadow.data.length && <p className="note" style={{ marginTop: 10 }}>Nothing yet. Open a team and choose a shadow model.</p>}</div>
    {f && <Drawer title="Start A/B test" onClose={() => setF(null)}><form className="stack" onSubmit={e => { e.preventDefault(); act.run(async () => { await api("/experiments", "POST", f); setF(null); await exps.reload(); }); }}><div className="form">
      <Field label="Name" wide><input required value={f.name} onChange={e => setF({ ...f, name: e.target.value })} /></Field>
      <Field label="Team"><select value={f.team_id ?? ""} onChange={e => setF({ ...f, team_id: numOrNull(e.target.value) })}><option value="">Any team</option>{teams.map(t => <option key={t.id} value={t.id}>{t.name}</option>)}</select></Field>
      <Field label="Prompt"><select value={f.prompt_name ?? ""} onChange={e => setF({ ...f, prompt_name: e.target.value || null, a_version: null, b_version: null })}><option value="">Any prompt</option>{prompts.map(p => <option key={p.id}>{p.name}</option>)}</select></Field>{Arm("a")}{Arm("b")}
      <Field label="Share sent to B, %" hint="A user or conversation always stays in one arm"><input type="number" min="0" max="100" value={f.split_b} onChange={e => setF({ ...f, split_b: +e.target.value })} /></Field></div><Problem text={act.error} /><div><button className="btn main" disabled={act.busy}>Start test</button></div></form></Drawer>}</>;
}
