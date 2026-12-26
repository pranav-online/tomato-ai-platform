"use client";
import { useEffect, useState } from "react";
import { Any, Field, Problem, api, token, useAction } from "@/components/lib";
import { Overview, Traces } from "@/components/observe";
import { Evals, Experiments, Prompts, Teams } from "@/components/manage";
import { Agent } from "@/components/agent";

const PAGES = ["Overview", "Traces", "Teams", "Prompts", "Evals", "Experiments", "Refund agent"];
const slug = (p: string) => p.toLowerCase().replace(" ", "-");
const Mark = () => <svg width="24" height="24" viewBox="0 0 24 24" aria-hidden><ellipse cx="12" cy="14" rx="9.5" ry="8.5" fill="var(--fruit)" /><path d="M12 8c-1.6-2-4-2.500-6-1.800 1.500 1.500 3.300 2.200 6 1.800Zm0 0c1.600-2 4-2.500 6-1.800-1.500 1.500-3.300 2.200-6 1.800Zm0 0c-.6-2 0-4 1.300-5.500" fill="var(--leaf)" stroke="var(--leaf)" strokeWidth="1.400" strokeLinejoin="round" /></svg>;

export default function Home() {
  const [role, setRole] = useState<string | null>(null);
  const [ready, setReady] = useState(false);
  const [page, setPage] = useState("overview");
  const [filter, setFilter] = useState<Any>({ kind: "chat" });
  const [entry, setEntry] = useState("");
  const act = useAction();
  const check = async () => setRole((await api("/session")).role);
  useEffect(() => {
    const go = () => setPage(PAGES.map(slug).find(p => p === location.hash.slice(1)) ?? "overview");
    const out = () => setRole(null);
    go(); addEventListener("hashchange", go); addEventListener("signed-out", out);
    (token.get() ? check().catch(() => {}) : Promise.resolve()).finally(() => setReady(true));
    return () => { removeEventListener("hashchange", go); removeEventListener("signed-out", out); };
  }, []);
  if (!ready) return null;
  if (!role) return <div className="login"><form onSubmit={e => { e.preventDefault(); token.set(entry.trim()); act.run(check); }}><div className="brand" style={{ padding: 0 }}><Mark />Tomato AI console</div>
    <Field label="Access token" hint="The admin token can change things. The viewer token can only look."><input type="password" autoFocus required value={entry} onChange={e => setEntry(e.target.value)} /></Field><Problem text={act.error} /><button className="btn main" disabled={act.busy}>Sign in</button></form></div>;
  const admin = role === "admin";
  const openTraces = (f: Any) => { setFilter({ kind: "chat", ...f }); location.hash = "traces"; };
  return <div className="shell"><nav className="side" aria-label="Main"><div className="brand"><Mark />Tomato</div>
    {PAGES.map(p => <button key={p} aria-current={page === slug(p) ? "page" : undefined} onClick={() => { location.hash = slug(p); }}>{p}</button>)}
    <button className="foot" onClick={() => { token.set(""); setRole(null); }}>Sign out</button></nav>
    <main>{page === "overview" && <Overview openTraces={openTraces} />}{page === "traces" && <Traces filter={filter} setFilter={setFilter} />}{page === "teams" && <Teams admin={admin} />}{page === "prompts" && <Prompts admin={admin} />}
      {page === "evals" && <Evals admin={admin} />}{page === "experiments" && <Experiments admin={admin} />}{page === "refund-agent" && <Agent openTraces={openTraces} />}</main></div>;
}
