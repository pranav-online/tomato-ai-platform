"use client";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

export type Any = any;
const KEY = "tomato-token";
export const token = {
  get: () => { try { return localStorage.getItem(KEY) || ""; } catch { return ""; } },
  set: (v: string) => { try { v ? localStorage.setItem(KEY, v) : localStorage.removeItem(KEY); } catch {} },
};

export async function api(path: string, method = "GET", body?: unknown, base = "/admin/api"): Promise<Any> {
  const r = await fetch(base + path, {
    method, body: body === undefined ? undefined : JSON.stringify(body),
    headers: { ...(base === "/admin/api" ? { authorization: `Bearer ${token.get()}` } : {}), ...(body === undefined ? {} : { "content-type": "application/json" }) },
  });
  const data = await r.json().catch(() => null);
  if (!r.ok) {
    if (r.status === 401 && base === "/admin/api") window.dispatchEvent(new Event("signed-out"));
    const d = data?.detail;
    throw new Error(Array.isArray(d) ? d.map((x: Any) => `${x.loc?.slice(1).join(".")}: ${x.msg}`).join("; ") : d || `The server answered ${r.status}.`);
  }
  return data;
}

/** Load data, reload on demand, and optionally poll. */
export function useLoad<T = Any>(path: string | null, pollMs = 0) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState("");
  const latest = useRef(path);
  latest.current = path;
  const reload = useCallback(async () => {
    if (!path) return;
    try {
      const d = await api(path);
      if (latest.current === path) { setData(d); setError(""); }
    } catch (e) { if (latest.current === path) setError((e as Error).message); }
  }, [path]);
  useEffect(() => {
    setData(null); reload();
    if (!pollMs) return;
    const t = setInterval(() => { if (!document.hidden) reload(); }, pollMs);
    return () => clearInterval(t);
  }, [reload, pollMs]);
  return { data, error, reload };
}

/** Run an action, showing its failure next to the button that caused it. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true); setError("");
    try { await fn(); return true; } catch (e) { setError((e as Error).message); return false; } finally { setBusy(false); }
  };
  return { busy, error, run };
}

export const Problem = ({ text }: { text?: string }) => text ? <p className="note bad" role="alert">{text}</p> : null;
export const inr = (v: number | null | undefined) => v == null ? "–" : "₹" + (v === 0 ? "0" : v < 0.01 ? v.toFixed(5) : v < 1 ? v.toFixed(3) : v.toLocaleString("en-IN", { maximumFractionDigits: 2 }));
export const ms = (v: number | null | undefined) => v == null ? "–" : v >= 10000 ? (v / 1000).toFixed(1) + " s" : v >= 1000 ? (v / 1000).toFixed(2) + " s" : Math.round(v) + " ms";
export const pct = (a: number, b: number) => b ? (100 * a / b).toFixed(a && 100 * a / b < 10 ? 1 : 0) + "%" : "–";
export const int = (v: number | null | undefined) => v == null ? "–" : v.toLocaleString("en-IN");
export const when = (t: string) => new Date(t).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

const STATUS: Record<string, [string, string]> = {
  ok: ["good", "OK"], error: ["bad", "Failed"], rate_limited: ["warn", "Rate limited"], over_budget: ["warn", "Over budget"],
  blocked: ["warn", "Blocked topic"], invalid: ["", "Bad request"], cancelled: ["", "Cancelled"],
  closed: ["good", "Healthy"], open: ["bad", "Circuit open"], "half-open": ["warn", "Testing"], queued: ["", "Queued"], running: ["warn", "Running"], done: ["good", "Done"], failed: ["bad", "Failed"],
};
export const Status = ({ s }: { s: string }) => <span className={`tag ${STATUS[s]?.[0] ?? ""}`}>{STATUS[s]?.[1] ?? s}</span>;

export function Drawer({ onClose, title, children }: { onClose: () => void; title: string; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => { ref.current?.showModal(); }, []);
  return <dialog ref={ref} onClose={onClose} onClick={e => { if (e.target === ref.current) ref.current?.close(); }} aria-label={title}>
    <div className="head"><h1>{title}</h1><button className="btn" onClick={() => ref.current?.close()}>Close</button></div>{children}</dialog>;
}

export const Field = ({ label, hint, wide, children }: { label: string; hint?: string; wide?: boolean; children: ReactNode }) =>
  <label className={`field ${wide ? "wide" : ""}`}>{label}{children}{hint && <span>{hint}</span>}</label>;

type Series = { name: string; color: string; pick: (r: Any) => number | null };
export function LineChart({ title, rows, series, fmt, start, end }: { title: string; rows: Any[]; series: Series[]; fmt: (n: number) => string; start: string; end: string }) {
  const [at, setAt] = useState<number | null>(null);
  const W = 560, H = 190, L = 58, R = 10, T = 10, B = 24;
  const t0 = +new Date(start), t1 = +new Date(end);
  const x = (t: string) => L + (W - L - R) * Math.min(1, Math.max(0, (+new Date(t) - t0) / (t1 - t0)));
  const top = Math.max(...rows.flatMap(r => series.map(s => s.pick(r) ?? 0)), 0);
  const mag = 10 ** Math.floor(Math.log10(top || 1));
  const max = top ? ([1, 2, 2.5, 5, 10].find(k => k * mag >= top) ?? 10) * mag : 1;
  const y = (v: number) => T + (H - T - B) * (1 - v / max);
  const label = (t: number) => new Date(t).toLocaleString("en-IN", t1 - t0 > 2 * 864e5 ? { day: "numeric", month: "short" } : { hour: "2-digit", minute: "2-digit", hour12: false });
  const move = (e: React.PointerEvent<SVGSVGElement>) => {
    const b = e.currentTarget.getBoundingClientRect(), px = (e.clientX - b.left) / b.width * W;
    if (rows.length) setAt(rows.reduce((best, r, i) => Math.abs(x(r.t) - px) < Math.abs(x(rows[best].t) - px) ? i : best, 0));
  };
  const hot = at != null ? rows[at] : null;
  return <figure className="chart" style={{ margin: 0 }}>
    <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}><h2>{title}</h2>
      {series.length > 1 && <div className="legend">{series.map(s => <span key={s.name}><i style={{ background: s.color }} />{s.name}</span>)}</div>}</div>
    <svg viewBox={`0 0 ${W} ${H}`} onPointerMove={move} onPointerLeave={() => setAt(null)} role="img" aria-label={title}>
      {[0, .5, 1].map(f => <g key={f}><line x1={L} x2={W - R} y1={y(max * f)} y2={y(max * f)} stroke="var(--grid)" /><text x={L - 8} y={y(max * f) + 4} textAnchor="end">{fmt(max * f)}</text></g>)}
      {[0, .5, 1].map(f => <text key={f} x={L + (W - L - R) * f} y={H - 4} textAnchor={f === 0 ? "start" : f === 1 ? "end" : "middle"}>{label(t0 + (t1 - t0) * f)}</text>)}
      {series.map(s => {
        const pts = rows.filter(r => s.pick(r) != null).map(r => [x(r.t), y(s.pick(r)!)]);
        return <g key={s.name}><polyline fill="none" stroke={s.color} strokeWidth="2" strokeLinejoin="round" points={pts.map(p => p.join()).join(" ")} />
          {pts.length < 3 && pts.map((p, i) => <circle key={i} cx={p[0]} cy={p[1]} r="4" fill={s.color} />)}</g>;
      })}
      {hot && <g><line x1={x(hot.t)} x2={x(hot.t)} y1={T} y2={H - B} stroke="var(--muted)" />
        {series.map(s => s.pick(hot) != null && <circle key={s.name} cx={x(hot.t)} cy={y(s.pick(hot)!)} r="4.5" fill={s.color} stroke="var(--surface)" strokeWidth="2" />)}</g>}
    </svg>
    {!rows.length && <p className="muted small">No requests in this period.</p>}
    {hot && <div className="tip" style={{ left: `clamp(80px, ${x(hot.t) / W * 100}%, calc(100% - 80px))` }}>{when(hot.t).slice(0, -3)}{series.map(s => <div key={s.name}>{s.name}: {s.pick(hot) == null ? "–" : fmt(s.pick(hot)!)}</div>)}</div>}
  </figure>;
}
