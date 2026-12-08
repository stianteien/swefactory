import anyio.from_thread
import asyncio
import logging
import json
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import github, orchestrator, storage, workflow, workspace
from .db import SessionLocal, init_db
from .models import Artifact, Event, Gate, Project, Setting, StageRun, Ticket, TicketMessage, is_paused, now


@asynccontextmanager
async def lifespan(_):
    init_db()
    storage.ensure_ready()
    orchestrator.start()  # also reconciles runs left "running" by a previous API process
    yield


app = FastAPI(title="swefactory", lifespan=lifespan)


def get_db():
    with SessionLocal() as db:
        yield db
        db.commit()


def ser(o, *fields):
    return {f: getattr(o, f) for f in fields}


def latest_artifacts(db: Session, ticket_id: int) -> dict[str, str]:
    out = {}
    for a in db.scalars(select(Artifact).where(Artifact.ticket_id == ticket_id).order_by(Artifact.id)):
        out[a.kind] = a.content
    return out


def project_json(p: Project, ticket_count: int = 0):
    hint = f"…{p.token[-4:]}" if p.token else ""
    return {**ser(p, "id", "name", "repo", "default_branch", "created_at", "workflow"), "token_hint": hint, "tickets": ticket_count}


def ticket_json(t: Ticket):
    return ser(t, "project_id", "id", "title", "description", "stage", "state", "error", "tokens", "active_ms", "created_at",
               "branch", "pr_number", "pr_url", "loops", "implementer", "blocked_by", "rush", "skip_review")


def attach_files(db: Session, t: Ticket, out: dict) -> dict:
    """Workspace listing for workflows whose stages share files."""
    w = workflow.of_ticket(db, t)
    out["workspace"] = w.workspace
    out["files"] = workspace.listing(db, t.id) if w.workspace else []
    return out


def blocker_json(db: Session, t: Ticket):
    b = workflow.open_blocker(db, t)
    return ser(b, "id", "title", "state") if b else None


# ---------- UI-facing ----------
class NewProject(BaseModel):
    name: str = ""
    repo: str = ""  # required when the workflow works on a repository
    token: str = ""
    workflow: str = workflow.DEFAULT


class ProjectUpdate(BaseModel):
    name: str | None = None
    token: str | None = None


@app.get("/projects")
def list_projects(db: Session = Depends(get_db)):
    counts = dict(db.execute(select(Ticket.project_id, func.count()).group_by(Ticket.project_id)).all())
    return [project_json(p, counts.get(p.id, 0)) for p in db.scalars(select(Project).order_by(Project.id))]


@app.post("/projects")
def create_project(body: NewProject, db: Session = Depends(get_db)):
    w = workflow.WORKFLOWS.get(body.workflow)
    if not w:
        raise HTTPException(422, f"Unknown workflow '{body.workflow}'")
    repo, token, info = None, None, None
    if body.repo.strip() or w.uses_repo:
        try:
            repo = github.parse_repo(body.repo)
            info = github.validate(repo, body.token.strip())
        except github.GitHubError as e:
            logging.getLogger("projects").warning("project validation failed for %s: %s", body.repo, e)
            raise HTTPException(400, str(e))
        if db.scalar(select(Project).where(func.lower(Project.repo) == info["full_name"].lower())):
            raise HTTPException(409, f"A project for {info['full_name']} already exists")
        repo, token = info["full_name"], body.token.strip()
    elif not body.name.strip():
        raise HTTPException(422, "A project without a repository needs a name")
    p = Project(name=body.name.strip() or repo.split("/")[1], repo=repo, token=token, workflow=w.name,
                default_branch=info["default_branch"] if info else "main")
    db.add(p)
    db.flush()
    return project_json(p)


@app.patch("/projects/{pid}")
def update_project(pid: int, body: ProjectUpdate, db: Session = Depends(get_db)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404)
    if body.token and body.token.strip():
        if not p.repo:
            raise HTTPException(422, "This project has no repository")
        try:
            info = github.validate(p.repo, body.token.strip())
        except github.GitHubError as e:
            raise HTTPException(400, str(e))
        p.token, p.default_branch = body.token.strip(), info["default_branch"]
    if body.name and body.name.strip():
        p.name = body.name.strip()
    return project_json(p)


@app.delete("/projects/{pid}")
def delete_project(pid: int, db: Session = Depends(get_db)):
    p = db.get(Project, pid)
    if not p:
        raise HTTPException(404)
    if db.scalar(select(func.count()).select_from(Ticket).where(Ticket.project_id == pid)):
        raise HTTPException(409, "This project still has tickets and can't be deleted")
    db.delete(p)
    return {"ok": True}


class NewTicket(BaseModel):
    project_id: int
    title: str
    description: str = ""
    blocked_by: int | None = None


class PauseBody(BaseModel):
    paused: bool


@app.get("/factory")
def get_factory(db: Session = Depends(get_db)):
    return {"paused": is_paused(db)}


@app.post("/factory/pause")
def set_paused(body: PauseBody, db: Session = Depends(get_db)):
    """Paused: no new agent runs are launched; runs already in flight finish."""
    s = db.get(Setting, "paused") or db.merge(Setting(key="paused"))
    s.value = "1" if body.paused else "0"
    return {"paused": body.paused}


@app.get("/workflows")
def get_workflows():
    def label(s):  # fallback: "engineering/engineering-backend-architect.md" -> "Backend Architect"
        if not s.get("role"):
            return s.get("label") or s["name"].title()
        stem = s["role"].split("/")[-1].removesuffix(".md")
        div = s["role"].split("/")[0].split("-")[0]
        return s.get("label") or stem.removeprefix(div + "-").replace("-", " ").title()

    return [
        {"name": w.name, "label": w.label, "uses_repo": w.uses_repo, "workspace": w.workspace,
         "stages": [
             {"name": s["name"], "kind": s.get("kind", "worker"), "role": s.get("role", ""), "label": label(s),
              "gate": bool(s.get("gate")), "artifact": s.get("artifact", "")}
             for s in w.stages
         ]}
        for w in workflow.WORKFLOWS.values()
    ]


@app.post("/tickets")
def create_ticket(body: NewTicket, db: Session = Depends(get_db)):
    if not db.get(Project, body.project_id):
        raise HTTPException(422, "Unknown project")
    if body.blocked_by:
        b = db.get(Ticket, body.blocked_by)
        if not b or b.project_id != body.project_id:
            raise HTTPException(422, "Blocking ticket must exist in the same project")
    t = Ticket(project_id=body.project_id, title=body.title, description=body.description, blocked_by=body.blocked_by)
    t.state = "backlog"
    db.add(t)
    db.flush()
    return ticket_json(t)


@app.post("/tickets/{tid}/start")
def start_ticket(tid: int, db: Session = Depends(get_db)):
    t = db.get(Ticket, tid)
    if not t or t.state != "backlog":
        raise HTTPException(409, "Only backlog tickets can be started")
    if workflow.open_blocker(db, t):
        t.state = "queued"  # the orchestrator starts it once the blocker is merged
    else:
        workflow.start_ticket(db, t)
    return ticket_json(t)


class SkipReview(BaseModel):
    skip: bool


class Rush(BaseModel):
    rush: bool


@app.post("/tickets/{tid}/rush")
def set_rush(tid: int, body: Rush, db: Session = Depends(get_db)):
    """Stages launched from now on are told to finish with as little work (and tokens) as possible.
    A stage already running keeps the prompt it started with."""
    t = db.get(Ticket, tid)
    if not t or t.state in ("done", "cancelled"):
        raise HTTPException(409, "Ticket is already finished")
    t.rush = body.rush
    return ticket_json(t)


@app.post("/tickets/{tid}/skip-review")
def set_skip_review(tid: int, body: SkipReview, db: Session = Depends(get_db)):
    """Skip the code review stage. If the review is in progress it is abandoned and the ticket moves on."""
    t = db.get(Ticket, tid)
    if not t or t.state in ("done", "cancelled", "failed"):
        raise HTTPException(409, "Ticket is not in progress")
    t.skip_review = body.skip
    if body.skip and t.stage == "review" and t.state in ("running", "awaiting_input"):
        for r in db.scalars(select(StageRun).where(StageRun.ticket_id == tid, StageRun.status.in_(["queued", "running", "needs_input"]))):
            if r.container_id:
                orchestrator.make_runner().remove(r.container_id, force=True)
            r.status, r.ended_at = "cancelled", now()
        workflow.enter_stage(db, t, "review")  # skipped -> advances to the next stage
    return ticket_json(t)


@app.delete("/tickets/{tid}")
def delete_backlog_ticket(tid: int, db: Session = Depends(get_db)):
    t = db.get(Ticket, tid)
    if not t or t.state != "backlog":
        raise HTTPException(409, "Only backlog tickets can be deleted")
    for d in db.scalars(select(Ticket).where(Ticket.blocked_by == tid)):
        d.blocked_by = None
    workspace.purge(db, tid)
    db.flush()
    db.delete(t)
    return {"ok": True}


def last_activity(db: Session, tid: int) -> str:
    """Most recent human-readable thing the agent did (assistant text or tool call)."""
    events = list(db.scalars(select(Event).where(Event.ticket_id == tid).order_by(Event.id.desc()).limit(60)))
    for e in events:
        try:
            ev = json.loads(e.data)
        except json.JSONDecodeError:
            continue
        if ev.get("type") != "assistant":
            continue
        for c in reversed(ev["message"]["content"]):
            if c.get("type") == "tool_use":
                return f"{c['name']} {json.dumps(c.get('input', {}))[:80]}"
            if c.get("type") == "text" and c["text"].strip():
                return c["text"].strip().replace("\n", " ")[:120]
    # Events are flowing but none is readable yet (tool results, system events): still working.
    return "working…" if events else ""


def live_tokens(db: Session, run_id: int) -> int:
    """Tokens used so far by a running stage, summed from per-message usage in the event stream."""
    seen: dict[str, int] = {}
    for data in db.scalars(select(Event.data).where(Event.run_id == run_id)):
        try:
            ev = json.loads(data)
        except json.JSONDecodeError:
            continue
        if ev.get("type") != "assistant":
            continue
        msg = ev.get("message") or {}
        u = msg.get("usage") or {}
        # one API message is streamed as several events with the same id and usage
        seen[msg.get("id") or str(len(seen))] = sum(int(u.get(k) or 0) for k in (
            "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return sum(seen.values())


def attention_for(t: Ticket, db: Session) -> str:
    if t.state == "awaiting_gate":
        cfg = workflow.of_ticket(db, t).by_name[t.stage]
        if cfg.get("kind") == "merge":
            return "Review the PR, then merge or send back"
        if cfg.get("kind") == "deliver":
            return "Review the deliverables, then accept or send back"
        if not cfg.get("gate"):
            return f"Rework limit hit at {t.stage}: decide how to proceed"
        return f"Approve or reject the {t.stage}"
    if t.state == "awaiting_input":
        return "Agent has questions for you"
    if t.state == "failed":
        return t.error.strip().splitlines()[0][:120] if t.error.strip() else "Run failed"
    return ""


@app.get("/tickets")
def list_tickets(db: Session = Depends(get_db)):
    out = []
    deliverables = workspace.deliverable_counts(db)
    for t in db.scalars(select(Ticket).order_by(Ticket.id.desc())):
        run = db.scalar(select(StageRun).where(StageRun.ticket_id == t.id).order_by(StageRun.id.desc()))
        out.append({
            **ticket_json(t),
            "workflow": workflow.of_ticket(db, t).name,
            "deliverables": deliverables.get(t.id, 0),
            "blocker": blocker_json(db, t) if t.state in ("backlog", "queued") else None,
            "attention": attention_for(t, db),
            "activity": last_activity(db, t.id) if t.state == "running" else "",
            "live_tokens": t.tokens + live_tokens(db, run.id) if t.state == "running" and run else t.tokens,
            "run_started_at": run.started_at if run else None,
            "queued": bool(run and run.status == "queued"),
            "attempt": run.attempt if run else 0,
        })
    return out


@app.get("/tickets/{tid}")
def get_ticket(tid: int, db: Session = Depends(get_db)):
    t = db.get(Ticket, tid)
    if not t:
        raise HTTPException(404)
    runs = db.scalars(select(StageRun).where(StageRun.ticket_id == tid).order_by(StageRun.id)).all()
    gate = db.scalar(select(Gate).where(Gate.ticket_id == tid, Gate.status == "pending"))
    return attach_files(db, t, {
        **ticket_json(t),
        "workflow": workflow.of_ticket(db, t).name,
        "blocker": blocker_json(db, t) if t.state in ("backlog", "queued") else None,
        "runs": [
            {**ser(r, "id", "stage", "role", "attempt", "status", "summary", "tokens", "active_ms", "started_at", "ended_at"),
             "questions": json.loads(r.questions)}
            for r in runs
        ],
        "artifacts": latest_artifacts(db, tid),
        "messages": [ser(m, "id", "text", "created_at") for m in
                     db.scalars(select(TicketMessage).where(TicketMessage.ticket_id == tid).order_by(TicketMessage.id))],
        "gate": ser(gate, "id", "stage", "note") if gate else None,
    })


def _file_or_404(db: Session, tid: int, path: str):
    try:
        f = workspace.read(db, tid, workspace.clean_path(path))
    except workspace.WorkspaceError as e:
        raise HTTPException(422, str(e))
    if not f:
        raise HTTPException(404, "No such file")
    return f


def _file_response(f, path: str, inline: bool):
    """Agent-produced files are never served as HTML: text previews are text/plain, everything else a download."""
    headers = {"X-Content-Type-Options": "nosniff", "Content-Length": str(f.size)}
    if inline:
        return StreamingResponse(workspace.stream(f), media_type="text/plain; charset=utf-8", headers=headers)
    headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(path.rsplit('/', 1)[-1])}"
    return StreamingResponse(workspace.stream(f), media_type="application/octet-stream", headers=headers)


@app.get("/tickets/{tid}/files/download")
def download_file(tid: int, path: str, inline: bool = False, db: Session = Depends(get_db)):
    return _file_response(_file_or_404(db, tid, path), path, inline)


@app.get("/tickets/{tid}/bundle")
def download_bundle(tid: int, scope: str = "all", db: Session = Depends(get_db)):
    """scope=deliverables: just the final results (without the folder prefix); scope=all: the whole workspace."""
    if not db.get(Ticket, tid):
        raise HTTPException(404)
    only = scope == "deliverables"
    tmp, size = workspace.bundle(db, tid, workspace.DELIVERABLES if only else "")

    def chunks():
        with tmp:
            while chunk := tmp.read(1 << 20):
                yield chunk
    return StreamingResponse(chunks(), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="ticket-{tid}{"-deliverables" if only else ""}.zip"',
                                      "Content-Length": str(size)})


def read_body(request: Request, limit: int) -> bytes:
    """Raw request body (the file itself, no multipart), refused early when it is over `limit`."""
    n = request.headers.get("content-length", "")
    if n.isdigit() and int(n) > limit:
        raise HTTPException(413, f"Over {limit // 2**20} MB")
    data = anyio.from_thread.run(request.body)
    if len(data) > limit:
        raise HTTPException(413, f"Over {limit // 2**20} MB")
    return data


def _owner_workspace(db: Session, tid: int) -> Ticket:
    t = db.get(Ticket, tid)
    if not t:
        raise HTTPException(404)
    if not workflow.of_ticket(db, t).workspace:
        raise HTTPException(409, "This project type has no file workspace")
    if t.state in ("done", "cancelled"):
        raise HTTPException(409, "Ticket is already finished")
    return t


@app.put("/tickets/{tid}/files/upload")
def upload_file(tid: int, path: str, request: Request, db: Session = Depends(get_db)):
    """The ticket owner adds (or replaces) an input file; the next stage that starts will see it."""
    _owner_workspace(db, tid)
    data = read_body(request, workspace.MAX_FILE)
    try:
        workspace.put(db, tid, None, path, data)
    except workspace.WorkspaceError as e:
        raise HTTPException(422, str(e))
    return {"ok": True}


@app.delete("/tickets/{tid}/files")
def remove_file(tid: int, path: str, db: Session = Depends(get_db)):
    _owner_workspace(db, tid)
    try:
        workspace.delete(db, tid, None, path)
    except workspace.WorkspaceError as e:
        raise HTTPException(422, str(e))
    return {"ok": True}


class Decision(BaseModel):
    decision: str  # approved | rejected
    comment: str = ""


@app.post("/tickets/{tid}/gates/{gid}")
def decide_gate(tid: int, gid: int, body: Decision, db: Session = Depends(get_db)):
    t, g = db.get(Ticket, tid), db.get(Gate, gid)
    if not t or not g or g.ticket_id != tid or g.status != "pending":
        raise HTTPException(409, "No such pending gate")
    if body.decision not in ("approved", "rejected"):
        raise HTTPException(422, "decision must be approved|rejected")
    try:
        workflow.decide(db, t, g, body.decision, body.comment)
    except github.GitHubError as e:
        raise HTTPException(409, str(e))
    return ticket_json(t)


@app.get("/tickets/{tid}/pr")
def pr_status(tid: int, db: Session = Depends(get_db)):
    t = db.get(Ticket, tid)
    if not t or not t.pr_number:
        raise HTTPException(404, "No PR yet")
    try:
        return github.pr_status(db.get(Project, t.project_id), t.pr_number)
    except github.GitHubError as e:
        raise HTTPException(502, str(e))


class Answer(BaseModel):
    answer: str


@app.post("/runs/{rid}/answer")
def answer_run(rid: int, body: Answer, db: Session = Depends(get_db)):
    run = db.get(StageRun, rid)
    if not run or run.status != "needs_input":
        raise HTTPException(409, "Run is not waiting for input")
    workflow.answer(db, run, body.answer)
    return {"ok": True}


class Message(BaseModel):
    text: str = ""


@app.post("/tickets/{tid}/retry")
def retry_ticket(tid: int, body: Message | None = None, db: Session = Depends(get_db)):
    t = db.get(Ticket, tid)
    if not t or t.state not in ("failed", "cancelled"):
        raise HTTPException(409, "Only failed/cancelled tickets can be retried")
    if body and body.text.strip():
        db.add(TicketMessage(ticket_id=tid, text=body.text.strip()))  # the retried run sees it as a human decision
    workflow.retry(db, t)
    return ticket_json(t)


@app.post("/tickets/{tid}/messages")
def send_message(tid: int, body: Message, db: Session = Depends(get_db)):
    t = db.get(Ticket, tid)
    if not t:
        raise HTTPException(404)
    if t.state == "done":
        raise HTTPException(409, "The ticket is done")
    if not body.text.strip():
        raise HTTPException(422, "Message is empty")
    m = TicketMessage(ticket_id=tid, text=body.text.strip())
    db.add(m)
    db.flush()
    return ser(m, "id", "text", "created_at")


@app.post("/tickets/{tid}/cancel")
def cancel_ticket(tid: int, db: Session = Depends(get_db)):
    t = db.get(Ticket, tid)
    if not t:
        raise HTTPException(404)
    for r in db.scalars(select(StageRun).where(StageRun.ticket_id == tid, StageRun.status.in_(["queued", "running"]))):
        if r.container_id:
            orchestrator.make_runner().remove(r.container_id, force=True)
        r.status, r.ended_at = "cancelled", now()
    t.state = "cancelled"
    return ticket_json(t)


@app.get("/tickets/{tid}/events")
async def stream_events(tid: int, after: int = 0, last_event_id: str = Header("")):
    # A fresh connection replays the ticket's full history (all stage runs); EventSource resends the last id it saw on reconnect, so resume from there.
    resume = int(last_event_id) if last_event_id.isdigit() else after

    def fetch(last: int):
        with SessionLocal() as db:
            rows = db.scalars(
                select(Event).where(Event.ticket_id == tid, Event.id > last).order_by(Event.id).limit(200)
            ).all()
            runs = {r.id: (r.stage, r.attempt) for r in db.scalars(select(StageRun).where(StageRun.id.in_({e.run_id for e in rows})))}
        return last, rows, runs

    async def gen():
        last = resume
        while True:
            # blocking DB work must not run on the event loop, or every stream stalls together
            last, rows, runs = await asyncio.to_thread(fetch, last)
            for e in rows:
                last = e.id
                stage, attempt = runs.get(e.run_id, ("", 1))
                yield f"id: {e.id}\ndata: {json.dumps({'run_id': e.run_id, 'stage': stage, 'attempt': attempt, 'line': e.data})}\n\n"
            if not rows:
                yield ": keepalive\n\n"
            await asyncio.sleep(1 if not rows else 0.2)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


# ---------- worker-facing (bearer = per-run token) ----------
def worker_run(rid: int, authorization: str = Header(""), db: Session = Depends(get_db)) -> StageRun:
    run = db.get(StageRun, rid)
    if not run or authorization != f"Bearer {run.token}":
        raise HTTPException(401)
    return run


def human_decisions(db: Session, ticket_id: int) -> str:
    """Everything a human told the pipeline (reject comments, answers to questions), oldest first.
    Binding on every later stage: it overrides the spec/plan where they conflict."""
    items = [(g.decided_at, f"Rejected the {g.stage} stage: {g.comment.strip()}")
             for g in db.scalars(select(Gate).where(Gate.ticket_id == ticket_id, Gate.status == "rejected"))
             if g.comment.strip()]
    items += [(r.created_at, r.feedback.strip())
              for r in db.scalars(select(StageRun).where(StageRun.ticket_id == ticket_id))
              if r.feedback.startswith("Questions you asked:")]
    items += [(m.created_at, f"Message from the owner: {m.text}")
              for m in db.scalars(select(TicketMessage).where(TicketMessage.ticket_id == ticket_id))]
    return "\n\n".join(text for _, text in sorted(items, key=lambda i: i[0]))


@app.get("/runs/{rid}/context")
def run_context(run: StageRun = Depends(worker_run), db: Session = Depends(get_db)):
    t = db.get(Ticket, run.ticket_id)
    w = workflow.of_ticket(db, t)
    cfg = w.by_name[run.stage]
    return {
        "ticket": ser(t, "id", "title", "description"),
        "stage": {**cfg, "role": run.role or cfg.get("role", ""), "idle_timeout_seconds": w.idle_timeout(cfg)},
        "workspace": w.workspace,
        "packages": w.packages(cfg),
        "system_prompt": w.system_prompt,
        "hints": next((list(x["roles_by_hint"]) for x in w.stages if x.get("roles_by_hint")), []),
        "branch": t.branch,
        "loops": t.loops,
        "rush": t.rush,
        "artifacts": latest_artifacts(db, t.id),
        "feedback": run.feedback,
        "decisions": human_decisions(db, t.id),
        "last_message_id": db.scalar(select(func.max(TicketMessage.id)).where(TicketMessage.ticket_id == t.id)) or 0,
    }


@app.get("/runs/{rid}/messages")
def run_messages(after: int = 0, run: StageRun = Depends(worker_run), db: Session = Depends(get_db)):
    """Owner messages sent while the run is working (the worker polls this)."""
    return [ser(m, "id", "text") for m in db.scalars(
        select(TicketMessage).where(TicketMessage.ticket_id == run.ticket_id, TicketMessage.id > after).order_by(TicketMessage.id))]


@app.get("/runs/{rid}/workspace")
def run_workspace(run: StageRun = Depends(worker_run), db: Session = Depends(get_db)):
    return [{k: f[k] for k in ("path", "size", "sha256")} for f in workspace.listing(db, run.ticket_id)]


@app.get("/runs/{rid}/workspace/file")
def run_workspace_file(path: str, run: StageRun = Depends(worker_run), db: Session = Depends(get_db)):
    f = _file_or_404(db, run.ticket_id, path)
    return StreamingResponse(workspace.stream(f), media_type="application/octet-stream", headers={"Content-Length": str(f.size)})


@app.put("/runs/{rid}/workspace/file")
def put_workspace_file(path: str, request: Request, run: StageRun = Depends(worker_run), db: Session = Depends(get_db)):
    if run.status != "running":
        raise HTTPException(409, f"Run is {run.status}")
    data = read_body(request, workspace.MAX_FILE)
    try:
        workspace.put(db, run.ticket_id, run, path, data)
    except workspace.WorkspaceError as e:
        raise HTTPException(413, str(e))
    return {"ok": True}


@app.delete("/runs/{rid}/workspace/file")
def delete_workspace_file(path: str, run: StageRun = Depends(worker_run), db: Session = Depends(get_db)):
    if run.status != "running":
        raise HTTPException(409, f"Run is {run.status}")
    try:
        workspace.delete(db, run.ticket_id, run, path)
    except workspace.WorkspaceError as e:
        raise HTTPException(422, str(e))
    return {"ok": True}


class EventBatch(BaseModel):
    lines: list[str]


@app.post("/runs/{rid}/events")
def run_events(body: EventBatch, run: StageRun = Depends(worker_run), db: Session = Depends(get_db)):
    db.add_all(Event(ticket_id=run.ticket_id, run_id=run.id, data=ln) for ln in body.lines)
    return {"ok": True}


class Result(BaseModel):
    status: str
    summary: str = ""
    questions: list[str] = []
    artifact: str | None = None
    tokens: int = 0
    active_ms: int = 0
    session_id: str | None = None
    implementer: str | None = None
    retryable: bool = False


@app.post("/runs/{rid}/result")
def run_result(body: Result, run: StageRun = Depends(worker_run), db: Session = Depends(get_db)):
    if run.status != "running":
        raise HTTPException(409, f"Run is {run.status}")
    workflow.on_result(db, run, body.model_dump())
    return {"ok": True}


@app.get("/health")
def health():
    return {"ok": True}
