import React, { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { api } from "./api.js";

const STATE_LABEL = {
  backlog: "Backlog",
  queued: "Queued",
  running: "Agent working",
  awaiting_gate: "Awaiting your approval",
  awaiting_input: "Needs your input",
  done: "Merged",
  failed: "Failed",
  cancelled: "Cancelled",
};

function usePoll(fn, deps, ms = 3000) {
  const [data, setData] = useState(null);
  useEffect(() => {
    let live = true;
    const run = () => fn().then((d) => live && setData(d)).catch(() => {});
    run();
    const t = setInterval(run, ms);
    return () => { live = false; clearInterval(t); };
  }, deps);
  return [data, () => fn().then(setData)];
}

// Condense a raw Claude Code stream-json line into something readable
const fmtTokens = (n) => (n || 0).toLocaleString();
const fmtDur = (ms) => {
  const s = Math.round((ms || 0) / 1000);
  return s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.floor(s / 60) % 60}m` : s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
};
const tokensOf = (u = {}) =>
  (u.input_tokens || 0) + (u.output_tokens || 0) + (u.cache_creation_input_tokens || 0) + (u.cache_read_input_tokens || 0);

function summarize(line) {
  try {
    const ev = JSON.parse(line);
    if (ev.type === "assistant") {
      return ev.message.content.map((c) =>
        c.type === "text" ? c.text : c.type === "tool_use" ? `${c.name} ${JSON.stringify(c.input).slice(0, 120)}` : ""
      ).filter(Boolean).join("\n");
    }
    if (ev.type === "result") return `finished (${fmtTokens(tokensOf(ev.usage))} tokens, ${fmtDur(ev.duration_ms)})`;
  } catch { return line.slice(0, 200); }
  return "";
}

function LiveLog({ id }) {
  const [lines, setLines] = useState([]);
  useEffect(() => {
    setLines([]);
    let seen = 0;
    let run = null;
    const es = new EventSource(`/api/tickets/${id}/events`);
    es.onmessage = (m) => {
      const eid = Number(m.lastEventId);
      if (eid && eid <= seen) return; // replay after a reconnect
      seen = eid || seen;
      const d = JSON.parse(m.data);
      const s = summarize(d.line);
      if (!s) return;
      // newest first, so a run's header goes below its lines (above the previous run's)
      const header = d.run_id !== run ? [`──── ${d.stage || "run"} · attempt ${d.attempt} ────`] : [];
      run = d.run_id;
      setLines((l) => [s, ...header, ...l].slice(0, 5000));
    };
    return () => es.close();
  }, [id]);
  return <pre className="log">{lines.join("\n\n") || "No agent output yet."}</pre>;
}

const ART_TITLE = { spec: "Scope / spec", plan: "Implementation plan", test: "Test report", review: "Code review", qa: "QA verdict" };

function MarkdownDoc({ title, text, open: openInit = true }) {
  const [open, setOpen] = useState(openInit);
  const [raw, setRaw] = useState(false);
  return (
    <div className="panel">
      <div className="doc-head">
        <h3 className="clickable" onClick={() => setOpen(!open)}>{open ? "▾" : "▸"} {title}</h3>
        {open && (
          <div className="seg">
            <button className={!raw ? "active" : ""} onClick={() => setRaw(false)}>Preview</button>
            <button className={raw ? "active" : ""} onClick={() => setRaw(true)}>Markdown</button>
          </div>
        )}
      </div>
      {open && (raw ? <pre className="doc">{text}</pre> : <div className="md"><ReactMarkdown remarkPlugins={[remarkGfm]}>{text}</ReactMarkdown></div>)}
    </div>
  );
}

function PrPanel({ id }) {
  const [pr] = usePoll(() => api.pr(id), [id], 10000);
  if (!pr) return <p className="muted">Loading PR status…</p>;
  const failing = pr.checks.filter((c) => c.conclusion && !["success", "neutral", "skipped"].includes(c.conclusion));
  const pending = pr.checks.filter((c) => c.status !== "completed");
  return (
    <div className="pr">
      <a href={pr.url} target="_blank" rel="noreferrer">PR #{pr.number} on GitHub ↗</a>
      <span className="muted"> · +{pr.additions} −{pr.deletions} in {pr.changed_files} files · {pr.mergeable_state}</span>
      <div>
        {pr.checks.length === 0 && <span className="muted">No CI checks reported.</span>}
        {pr.checks.map((c) => (
          <span key={c.name} className={`chip2 ${c.conclusion || c.status}`}>{c.name}: {c.conclusion || c.status}</span>
        ))}
      </div>
      {failing.length > 0 && <div className="attention failed">CI is failing — merge is risky.</div>}
      {pending.length > 0 && <div className="muted">CI still running…</div>}
    </div>
  );
}

function Gate({ t, stages, refresh }) {
  const [comment, setComment] = useState("");
  const [err, setErr] = useState("");
  const cfg = stages.find((s) => s.name === t.gate.stage) || {};
  const merge = cfg.kind === "merge";
  const escalation = !merge && !cfg.gate;
  const decide = (d) =>
    api.decide(t.id, t.gate.id, d, comment).then(() => { setComment(""); setErr(""); refresh(); }).catch((e) => setErr(e.message));
  const title = merge ? "Review the pull request and merge" : escalation ? "Rework limit reached — your call" : `Review the ${t.gate.stage} and decide`;
  const approve = merge ? "Merge PR (squash)" : escalation ? "Accept as is & continue" : "Approve";
  const reject = merge || escalation ? "Send back to developer" : `Reject & redo ${t.gate.stage}`;
  return (
    <div className="panel gate">
      <h3>{title}</h3>
      {merge && <PrPanel id={t.id} />}
      {t.gate.note && <div className="md"><ReactMarkdown remarkPlugins={[remarkGfm]}>{t.gate.note}</ReactMarkdown></div>}
      <textarea placeholder="Comment (required when sending back)" value={comment} onChange={(e) => setComment(e.target.value)} />
      {err && <pre className="error">{err}</pre>}
      <div className="row">
        <button className="ok" onClick={() => decide("approved")}>{approve}</button>
        <button className="no" disabled={!comment.trim()} onClick={() => decide("rejected")}>{reject}</button>
      </div>
    </div>
  );
}

function Input({ run, stages, refresh }) {
  const [text, setText] = useState("");
  const s = stages.find((x) => x.name === run.stage);
  return (
    <div className="panel gate">
      <h3>{s?.label || run.stage} needs answers</h3>
      <ul>{run.questions.map((q, i) => <li key={i}>{q}</li>)}</ul>
      <textarea value={text} onChange={(e) => setText(e.target.value)} placeholder="Your answers" />
      <button className="ok" disabled={!text.trim()} onClick={() => api.answer(run.id, text).then(refresh)}>Send answers</button>
    </div>
  );
}

function Detail({ id, stages }) {
  const [t, refresh] = usePoll(() => api.ticket(id), [id], 2000);
  if (!t) return <p>Loading…</p>;
  const waiting = t.runs.find((r) => r.status === "needs_input");
  const steps = stepsOf(stages);
  const roleOf = (r) => (stages.find((s) => s.name === r.stage) || {}).label || r.stage;
  const gateStage = t.state === "awaiting_gate" && t.gate ? t.gate.stage : null;
  return (
    <div>
      <h2>#{t.id} {t.title} <span className={`badge ${t.state}`}>{STATE_LABEL[t.state]}</span></h2>
      {!["backlog", "queued"].includes(t.state) && <Stepper t={t} steps={steps} />}
      <Holder t={t} stages={stages} />
      <p className="muted">
        {fmtTokens(t.tokens)} tokens · {fmtDur(t.active_ms)} active{t.loops > 0 && ` · rework round ${t.loops}`}{t.implementer && ` · implementer: ${t.implementer}`}
        {t.branch && <> · branch <code>{t.branch}</code></>}
        {t.pr_url && <> · <a href={t.pr_url} target="_blank" rel="noreferrer">PR #{t.pr_number} ↗</a></>}
      </p>
      <p>{t.description}</p>
      {t.error && <pre className="error">{t.error}</pre>}
      <div className="row">
        {t.state === "backlog" && <button className="ok" onClick={() => api.start(t.id).then(refresh)}>{t.blocker ? "▶ Start when merged" : "▶ Start"}</button>}
        {t.state === "queued" && <span className="muted">Starts automatically once #{t.blocker?.id} {t.blocker?.title} is merged</span>}
        {t.state === "backlog" && <button onClick={() => window.confirm("Delete this backlog ticket?") && api.remove(t.id).then(() => window.location.reload())}>Delete</button>}
        {!["done", "failed", "cancelled"].includes(t.state) && (
          <button className={t.rush ? "ok" : ""} onClick={() => api.setRush(t.id, !t.rush).then(refresh)}
            title="Stages that start from now on are told to finish with minimal work and tokens (a stage already running isn't affected)">
            {t.rush ? "⚡ Just finish: on" : "⚡ Just finish"}
          </button>
        )}
        {stages.some((s) => s.name === "review") && !["done", "failed", "cancelled"].includes(t.state) && (
          <button className={t.skip_review ? "ok" : ""} onClick={() => api.skipReview(t.id, !t.skip_review).then(refresh)}
            title="Pass over the code review stage (abandons it if it is running)">
            {t.skip_review ? "Code review: skipped" : "Skip code review"}
          </button>
        )}
        {t.state === "failed" && <button onClick={() => api.retry(t.id).then(refresh)}>Retry</button>}
        {["queued", "running", "awaiting_gate", "awaiting_input"].includes(t.state) && <button onClick={() => api.cancel(t.id).then(refresh)}>Cancel</button>}
      </div>
      {t.state === "awaiting_gate" && t.gate && <Gate t={t} stages={stages} refresh={refresh} />}
      {t.state === "awaiting_input" && waiting && <Input run={waiting} stages={stages} refresh={refresh} />}
      {Object.keys(ART_TITLE).filter((k) => t.artifacts[k]).map((k) => (
        <MarkdownDoc key={k} title={ART_TITLE[k]} text={t.artifacts[k]}
          open={k === Object.keys(ART_TITLE).filter((x) => t.artifacts[x]).pop() || (gateStage && ART_TITLE[k] && stages.find((s) => s.name === gateStage)?.artifact === k)} />
      ))}
      <div className="panel"><h3>Runs</h3>
        <table><tbody>{t.runs.map((r) => (
          <tr key={r.id}><td>{roleOf(r)} #{r.attempt}</td><td>{r.status}</td><td>{fmtTokens(r.tokens)} · {fmtDur(r.active_ms)}</td><td className="muted">{r.summary.slice(0, 140)}</td></tr>
        ))}</tbody></table>
      </div>
      <div className="panel"><h3>Live agent log</h3><LiveLog id={t.id} /></div>
    </div>
  );
}

function elapsed(since) {
  if (!since) return "";
  const s = Math.max(0, Math.floor((Date.now() - new Date(since.endsWith("Z") || since.includes("+") ? since : since + "Z")) / 1000));
  return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m` : `${Math.floor(s / 3600)}h`;
}

// Workflow steps for the stepper: each agent stage, its human approval (if gated), the merge gate, then Done
function stepsOf(stages) {
  const steps = [];
  stages.forEach((s) => {
    if (s.kind === "merge") steps.push({ key: `${s.name}:gate`, kind: "gate", label: s.label, stage: s });
    else if (s.kind === "worker") {
      steps.push({ key: s.name, kind: "agent", label: s.name === "qa" ? "QA" : s.name[0].toUpperCase() + s.name.slice(1), stage: s });
      if (s.gate) steps.push({ key: `${s.name}:gate`, kind: "gate", label: "Approve", stage: s });
    }
  });
  steps.push({ key: "__done", kind: "done", label: "Done" });
  return steps;
}

// Which step a ticket is on (gates not defined as a step, e.g. rework escalation, stay on the agent step)
function locate(t, steps) {
  if (t.state === "backlog" || t.state === "queued") return "__backlog";
  if (t.state === "done") return "__done";
  const gate = `${t.stage}:gate`;
  if (t.state === "awaiting_gate" && steps.some((s) => s.key === gate)) return gate;
  if (steps.some((s) => s.key === t.stage)) return t.stage;
  return gate; // e.g. merge
}

function Stepper({ t, steps }) {
  const cur = steps.findIndex((s) => s.key === locate(t, steps));
  const bad = t.state === "failed" || t.state === "cancelled";
  return (
    <div className="stepper">
      {steps.map((s, i) => {
        const st = t.state === "done" || i < cur ? "complete" : i === cur ? (bad ? "bad" : "current") : "todo";
        return <span key={s.key} className={`step ${st} ${s.kind}`} title={`${s.label}${s.kind === "gate" ? " (you)" : ""}`} />;
      })}
    </div>
  );
}

// Who holds the ticket right now: an agent role, or the human
function Holder({ t, stages }) {
  const s = stages.find((x) => x.name === t.stage);
  if (t.state === "awaiting_gate" && s) {
    const what = s.kind === "merge" ? "review the PR and merge" : s.gate ? `approve the ${t.stage}` : `rework limit hit at ${t.stage}`;
    return <div className="holder you">Waiting for <b>you</b> · {what}</div>;
  }
  if (t.state === "awaiting_input") return <div className="holder you">Waiting for <b>you</b> · {s?.label || "agent"} has questions</div>;
  if (t.state === "running" && t.queued && s) return <div className="holder"><b>{s.label}</b> is queued · waiting to start (agents paused or no free slot)</div>;
  if (t.state === "running" && s) return <div className="holder"><b>{s.label}</b> is working · {elapsed(t.run_started_at)}{t.attempt > 1 && <span className="muted"> · attempt {t.attempt}</span>}</div>;
  if (t.state === "failed" && s) return <div className="holder bad">{s.label} run failed</div>;
  return null;
}

function Card({ t, steps, stages, onOpen, onChanged, project }) {
  const needs = t.state === "awaiting_gate" || t.state === "awaiting_input";
  const cur = steps.find((s) => s.key === locate(t, steps));
  if (t.state === "backlog" || t.state === "queued") {
    return (
      <div className="card backlog" onClick={() => onOpen(t.id)}>
        <div className="card-title"><b>#{t.id}</b> {t.title}</div>
        {project && <div className="proj-chip">{project}</div>}
        {t.description && <div className="muted">{t.description.slice(0, 120)}</div>}
        {t.blocker && <div className="muted">{t.state === "queued" ? "Queued: starts" : "Starts"} after #{t.blocker.id} is merged</div>}
        {t.state === "backlog" && <div className="row"><button className="ok" onClick={(e) => { e.stopPropagation(); api.start(t.id).then(onChanged); }}>{t.blocker ? "▶ Start when merged" : "▶ Start"}</button></div>}
      </div>
    );
  }
  return (
    <div className={`card ${needs ? "needs" : ""} ${t.state}`} onClick={() => onOpen(t.id)}>
      <div className="card-title"><b>#{t.id}</b> {t.title}{t.rush && <span title="Just finish mode"> ⚡</span>}</div>
      {project && <div className="proj-chip">{project}</div>}
      <Stepper t={t} steps={steps} />
      <div className="step-label muted">
        Step {Math.max(1, steps.indexOf(cur) + 1)}/{steps.length}: {cur?.kind === "gate" ? (cur.stage.kind === "merge" ? cur.label : `Approve ${t.stage}`) : cur?.label}
        {t.loops > 0 && <span className="rework"> · ↻ rework {t.loops}</span>}
      </div>
      <Holder t={t} stages={stages} />
      {t.state === "running" && <div className="status"><span className="spinner" /> {t.activity || "starting…"}{t.live_tokens > 0 && <span className="muted"> · {fmtTokens(t.live_tokens)} tokens</span>}</div>}
      {t.attention && t.state === "failed" && <div className="attention failed">{t.attention}</div>}
      {t.state === "done" && <div className="status ok-text">Merged{t.pr_url && <> · <a href={t.pr_url} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()}>PR #{t.pr_number}</a></>}</div>}
      <div className="card-foot muted">{fmtTokens(t.tokens)} tokens · {fmtDur(t.active_ms)}</div>
    </div>
  );
}

function Board({ tickets, stages, onOpen, onChanged, projectName }) {
  const steps = stepsOf(stages);
  const cols = [
    { key: "__backlog", title: "Backlog", hint: "press Start to begin", lane: "backlog" },
    ...steps.filter((s) => s.kind !== "done").map((s) => ({
      key: s.key,
      title: s.kind === "gate" ? (s.stage.kind === "merge" ? "Merge" : `Approve ${s.stage.name}`) : s.label,
      hint: s.kind === "gate" ? "your decision" : s.stage.label,
      lane: s.kind,
    })),
    { key: "__done", title: "Done", hint: "merged", lane: "done" },
    { key: "__failed", title: "Failed / cancelled", hint: "needs a retry", lane: "failed" },
  ];
  const colOf = (t) => (t.state === "failed" || t.state === "cancelled" ? "__failed" : locate(t, steps));
  const needsYou = tickets.filter((t) => t.state === "awaiting_gate" || t.state === "awaiting_input");
  const running = tickets.filter((t) => t.state === "running").length;
  return (
    <>
      <div className={`banner ${needsYou.length ? "hot" : ""}`}>
        {needsYou.length ? (
          <>
            <b>{needsYou.length} need{needsYou.length === 1 ? "s" : ""} your attention:</b>
            {needsYou.map((t) => <button key={t.id} className="chip" onClick={() => onOpen(t.id)}>#{t.id} {t.title} — {t.attention}</button>)}
          </>
        ) : (
          <span>Nothing needs you right now. {running} running.</span>
        )}
      </div>
      <div className="board">
        {cols.map((c) => {
          const items = tickets.filter((t) => colOf(t) === c.key).sort((a, b) => b.id - a.id);
          return (
            <section key={c.key} className={`col ${c.lane}`}>
              <header><span>{c.title}</span><span className="count">{items.length}</span></header>
              <div className="muted col-hint">{c.hint}</div>
              {items.map((t) => <Card key={t.id} t={t} steps={steps} stages={stages} onOpen={onOpen} onChanged={onChanged} project={projectName(t)} />)}
            </section>
          );
        })}
      </div>
    </>
  );
}

function ProjectForm({ onDone }) {
  const [repo, setRepo] = useState("");
  const [token, setToken] = useState("");
  const [name, setName] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = (e) => {
    e.preventDefault();
    setBusy(true); setErr("");
    api.createProject(name, repo, token)
      .then((p) => onDone(p))
      .catch((e) => setErr(e.message.replace(/^\{"detail":"(.*)"\}$/, "$1")))
      .finally(() => setBusy(false));
  };
  return (
    <form onSubmit={submit}>
      <label>GitHub repository</label>
      <input autoFocus placeholder="owner/name or https://github.com/owner/name" value={repo} onChange={(e) => setRepo(e.target.value)} required />
      <label>Personal access token (PAT)</label>
      <input type="password" autoComplete="off" placeholder="github_pat_…" value={token} onChange={(e) => setToken(e.target.value)} required />
      <p className="muted small">
        Use a <a href="https://github.com/settings/personal-access-tokens/new" target="_blank" rel="noreferrer">fine-grained token</a> limited to
        this one repository with <b>Contents</b> and <b>Pull requests</b> set to read &amp; write. It is checked against GitHub now and stored on the server; it is never shown again.
      </p>
      <label>Display name <span className="muted">(optional)</span></label>
      <input placeholder="defaults to the repo name" value={name} onChange={(e) => setName(e.target.value)} />
      {err && <pre className="error">{err}</pre>}
      <div className="row"><button className="ok" disabled={busy}>{busy ? "Checking with GitHub…" : "Add project"}</button></div>
    </form>
  );
}

function ProjectRow({ p, refresh }) {
  const [token, setToken] = useState("");
  const [edit, setEdit] = useState(false);
  const [err, setErr] = useState("");
  const fail = (e) => setErr(e.message.replace(/^\{"detail":"(.*)"\}$/, "$1"));
  return (
    <div className="proj-row">
      <div className="row between">
        <div><b>{p.name}</b> <span className="muted">· {p.repo} · token {p.token_hint} · {p.tickets} ticket{p.tickets === 1 ? "" : "s"}</span></div>
        <div className="row">
          <button onClick={() => setEdit(!edit)}>Replace token</button>
          <button className="no" disabled={p.tickets > 0} title={p.tickets ? "Has tickets" : ""}
            onClick={() => window.confirm(`Delete project ${p.name}?`) && api.deleteProject(p.id).then(refresh).catch(fail)}>Delete</button>
        </div>
      </div>
      {edit && (
        <div className="row">
          <input type="password" placeholder="new github_pat_…" value={token} onChange={(e) => setToken(e.target.value)} />
          <button className="ok" disabled={!token.trim()} onClick={() => api.updateProject(p.id, { token }).then(() => { setToken(""); setEdit(false); setErr(""); refresh(); }).catch(fail)}>Save</button>
        </div>
      )}
      {err && <pre className="error">{err}</pre>}
    </div>
  );
}

function ProjectsModal({ projects, refresh, onClose, onCreated }) {
  return (
    <div className="overlay center" onClick={onClose}>
      <div className="modal wide" onClick={(e) => e.stopPropagation()}>
        <div className="row between"><h2>Projects</h2><button onClick={onClose}>Close</button></div>
        {projects.length > 0 && <div className="proj-list">{projects.map((p) => <ProjectRow key={p.id} p={p} refresh={refresh} />)}</div>}
        <h3>{projects.length ? "Add another project" : "Add your first project"}</h3>
        <ProjectForm onDone={(p) => { refresh(); onCreated(p); }} />
      </div>
    </div>
  );
}

export default function App() {
  const [tickets, refresh] = usePoll(api.tickets, [], 2000);
  const [projects, refreshProjects] = usePoll(api.projects, [], 10000);
  const [stages] = usePoll(api.workflow, [], 60000);
  const [factory, refreshFactory] = usePoll(api.factory, [], 3000);
  const paused = !!factory?.paused;
  const togglePause = () => api.setPaused(!paused).then(refreshFactory);
  const [sel, setSel] = useState(null);
  const [adding, setAdding] = useState(false);
  const [managing, setManaging] = useState(false);
  const [filter, setFilter] = useState(() => localStorage.getItem("project") || "all");
  const [pid, setPid] = useState("");
  const [title, setTitle] = useState("");
  const [desc, setDesc] = useState("");
  const [blockedBy, setBlockedBy] = useState("");
  const [err, setErr] = useState("");
  const projs = projects || [];
  const pickFilter = (v) => { setFilter(v); localStorage.setItem("project", v); };
  const visible = (tickets || []).filter((t) => filter === "all" || String(t.project_id) === filter);
  const nameOf = (id) => projs.find((p) => p.id === id)?.name;
  const openNew = () => { if (!projs.length) return setManaging(true); setPid(filter !== "all" ? filter : String(projs[0].id)); setAdding(true); };
  const submit = (e) => {
    e.preventDefault();
    api.create(Number(pid), title, desc, blockedBy ? Number(blockedBy) : null)
      .then(() => { setTitle(""); setDesc(""); setBlockedBy(""); setErr(""); setAdding(false); refresh(); })
      .catch((e) => setErr(e.message));
  };
  const projectName = (t) => (filter === "all" && projs.length > 1 ? nameOf(t.project_id) || "no project" : "");
  return (
    <div className="app">
      <div className="topbar">
        <h1>SWE Factory</h1>
        <div className="row">
          <select value={filter} onChange={(e) => pickFilter(e.target.value)}>
            <option value="all">All projects</option>
            {projs.map((p) => <option key={p.id} value={String(p.id)}>{p.name} ({p.repo})</option>)}
          </select>
          <button className={paused ? "ok" : ""} onClick={togglePause} title="Paused: no new agent runs start; running ones finish">
            {paused ? "Resume agents" : "Pause agents"}
          </button>
          <button onClick={() => setManaging(true)}>Projects</button>
          <button className="ok" onClick={openNew}>+ Add to backlog</button>
        </div>
      </div>
      {paused && <div className="holder">Agents are paused — no new stages will start. Running stages will finish.</div>}
      {projects && !projs.length ? (
        <div className="empty">
          <h2>Connect a GitHub project to get started</h2>
          <p className="muted">Each project is a repository plus a token. Tickets you create run through scope → plan → implement → test → review → QA, then open a PR.</p>
          <button className="ok" onClick={() => setManaging(true)}>Add project</button>
        </div>
      ) : (
        <Board tickets={visible} stages={stages || []} onOpen={setSel} onChanged={refresh} projectName={projectName} />
      )}
      {managing && (
        <ProjectsModal projects={projs} refresh={refreshProjects} onClose={() => setManaging(false)}
          onCreated={(p) => { pickFilter(String(p.id)); setManaging(false); }} />
      )}
      {adding && (
        <div className="overlay center" onClick={() => setAdding(false)}>
          <form className="modal" onClick={(e) => e.stopPropagation()} onSubmit={submit}>
            <h2>Add to backlog</h2>
            <label>Project</label>
            <select value={pid} onChange={(e) => { setPid(e.target.value); setBlockedBy(""); }}>
              {projs.map((p) => <option key={p.id} value={p.id}>{p.name} ({p.repo})</option>)}
            </select>
            <label>Start after <span className="muted">(optional)</span></label>
            <select value={blockedBy} onChange={(e) => setBlockedBy(e.target.value)}>
              <option value="">No dependency</option>
              {(tickets || []).filter((x) => String(x.project_id) === String(pid) && !["done", "cancelled"].includes(x.state))
                .map((x) => <option key={x.id} value={x.id}>#{x.id} {x.title}</option>)}
            </select>
            <label>Title</label>
            <input autoFocus placeholder="Title" value={title} onChange={(e) => setTitle(e.target.value)} required />
            <label>Description</label>
            <textarea placeholder="Describe the request…" value={desc} onChange={(e) => setDesc(e.target.value)} rows={7} />
            {err && <pre className="error">{err}</pre>}
            <div className="row"><button className="ok">Add</button><button type="button" onClick={() => setAdding(false)}>Cancel</button></div>
          </form>
        </div>
      )}
      {sel && (
        <div className="overlay" onClick={() => setSel(null)}>
          <div className="drawer" onClick={(e) => e.stopPropagation()}>
            <button className="close" onClick={() => setSel(null)}>Close</button>
            <Detail id={sel} key={sel} stages={stages || []} />
          </div>
        </div>
      )}
    </div>
  );
}
