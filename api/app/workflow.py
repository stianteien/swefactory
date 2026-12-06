"""Ticket state machine driven by workflow.yaml."""
import json
import os
import re
import secrets

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import github
from .models import Artifact, Gate, Project, StageRun, Ticket, now

with open(os.environ.get("WORKFLOW_FILE", "/app/workflow.yaml")) as f:
    CFG = yaml.safe_load(f)
STAGES = CFG["stages"]
BY_NAME = {s["name"]: s for s in STAGES}
MAX_TOKENS = int(os.environ.get("MAX_TICKET_TOKENS") or CFG.get("max_ticket_tokens", 5000000))
MAX_LOOPS = int(CFG.get("max_loops", 3))
MAX_AUTO_RETRIES = int(CFG.get("max_auto_retries", 2))
IDLE_TIMEOUT = int(CFG.get("idle_timeout_seconds", 300))
AUTO_RETRY = "[auto-retry]"


def idle_timeout(cfg: dict) -> int:
    """Seconds of silence from a worker before it counts as stalled (0 disables)."""
    return int(cfg.get("idle_timeout_seconds", IDLE_TIMEOUT))


def kind_of(name: str) -> str:
    return BY_NAME[name].get("kind", "worker")


def _next(name: str) -> str | None:
    names = [s["name"] for s in STAGES]
    i = names.index(name)
    return names[i + 1] if i + 1 < len(names) else None


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "ticket"


def open_blocker(db: Session, t: Ticket) -> Ticket | None:
    """The ticket this one is waiting on, unless it is already done (merged)."""
    b = db.get(Ticket, t.blocked_by) if t.blocked_by else None
    return b if b and b.state != "done" else None


def start_ticket(db: Session, t: Ticket):
    t.branch = f"ticket/{t.id}-{slugify(t.title)}"
    enter_stage(db, t, STAGES[0]["name"])


def _fail(t: Ticket, msg: str):
    t.state, t.error = "failed", msg


def _role_for(t: Ticket, cfg: dict) -> str:
    return (cfg.get("roles_by_hint") or {}).get(t.implementer, cfg["role"])


def _open_gate(db: Session, t: Ticket, stage: str, note: str = ""):
    db.add(Gate(ticket_id=t.id, stage=stage, note=note))
    t.stage, t.state = stage, "awaiting_gate"


def enter_stage(db: Session, t: Ticket, name: str, feedback: str = ""):
    cfg, kind = BY_NAME[name], kind_of(name)
    t.stage = name
    if kind == "merge":
        _open_gate(db, t, name)
        return
    if kind == "pr":
        _open_pr(db, t)
        return
    if name == "review" and t.skip_review:
        _advance(db, t, name)
        return
    if t.tokens >= MAX_TOKENS:
        _fail(t, f"Token cap {MAX_TOKENS:,} reached")
        return
    if not t.branch:  # tickets created before branches existed
        t.branch = f"ticket/{t.id}-{slugify(t.title)}"
    if not t.project_id:
        _fail(t, "This ticket has no project (repository). Create a project and open tickets in it.")
        return
    attempt = db.scalar(select(func.count()).select_from(StageRun).where(StageRun.ticket_id == t.id, StageRun.stage == name))
    db.add(StageRun(
        ticket_id=t.id, stage=name, role=_role_for(t, cfg), attempt=attempt + 1,
        token=secrets.token_urlsafe(24), feedback=feedback,
    ))
    t.state, t.error = "running", ""


def _open_pr(db: Session, t: Ticket):
    arts = {a.kind: a.content for a in db.scalars(select(Artifact).where(Artifact.ticket_id == t.id).order_by(Artifact.id))}
    body = f"Automated by swefactory for ticket #{t.id}.\n\n## Scope\n{arts.get('spec', '')[:3000]}"
    if arts.get("plan"):
        body += f"\n\n<details><summary>Plan</summary>\n\n{arts['plan'][:3000]}\n\n</details>"
    for kind, title in (("review", "Code review"), ("test", "Test report")):
        if arts.get(kind):
            body += f"\n\n<details><summary>{title}</summary>\n\n{arts[kind][:1500]}\n\n</details>"
    try:
        t.pr_number, t.pr_url = github.open_pr(db.get(Project, t.project_id), t.branch, f"[#{t.id}] {t.title}", body)
    except github.GitHubError as e:
        _fail(t, f"Could not open PR: {e}")
        return
    _advance(db, t, "pr")


def _advance(db: Session, t: Ticket, stage: str):
    nxt = _next(stage)
    if nxt:
        enter_stage(db, t, nxt)
    else:
        t.state = "done"


def infra_failure(db: Session, run: StageRun, msg: str):
    """A run died for infrastructure reasons (stall, crash, timeout, no container).
    Re-queue the same stage up to MAX_AUTO_RETRIES times before failing the ticket."""
    t = db.get(Ticket, run.ticket_id)
    run.status, run.summary, run.ended_at, run.retryable = "failed", msg, now(), True
    chain = 0  # consecutive auto-retried attempts of this stage, this one included
    for r in db.scalars(select(StageRun).where(StageRun.ticket_id == t.id, StageRun.stage == run.stage).order_by(StageRun.id.desc())):
        if r.id > run.id:
            continue
        if not r.retryable:
            break
        chain += 1
        if not r.feedback.startswith(AUTO_RETRY):
            break
    if chain > MAX_AUTO_RETRIES:
        _fail(t, f"{msg}\n\n(gave up after {MAX_AUTO_RETRIES} automatic retries)"[-2000:])
        return
    original = run.feedback.split("\n\n", 1)[1] if run.feedback.startswith(AUTO_RETRY) and "\n\n" in run.feedback else (
        "" if run.feedback.startswith(AUTO_RETRY) else run.feedback)
    note = " ".join(msg.split())[:300]
    enter_stage(db, t, run.stage, feedback=(
        f"{AUTO_RETRY} Attempt {chain} was interrupted ({note}). Unpushed work from it is lost; "
        f"check the repository state first, then carry on.\n\n{original}").rstrip())


def on_result(db: Session, run: StageRun, res: dict):
    t = db.get(Ticket, run.ticket_id)
    cfg = BY_NAME[run.stage]
    tokens = int(res.get("tokens") or 0)
    active_ms = int(res.get("active_ms") or 0)
    run.tokens, run.summary, run.ended_at = tokens, res.get("summary", ""), now()
    t.tokens += tokens
    run.active_ms = active_ms
    t.active_ms += active_ms
    if res.get("artifact"):
        db.add(Artifact(ticket_id=t.id, run_id=run.id, kind=cfg["artifact"], content=res["artifact"]))
    if res.get("implementer"):
        t.implementer = str(res["implementer"]).lower()
    status = res.get("status", "done")
    if status == "needs_input":
        run.status, run.questions = "needs_input", json.dumps(res.get("questions") or [])
        t.state = "awaiting_input"
    elif status == "failed" and res.get("retryable"):
        infra_failure(db, run, run.summary)
    elif status == "failed":
        run.status = "failed"
        _fail(t, run.summary)
    elif status == "changes_requested" and cfg.get("loop_to"):
        run.status = "succeeded"
        t.loops += 1
        findings = res.get("artifact") or run.summary
        if t.loops > MAX_LOOPS:
            _open_gate(db, t, run.stage, note=(
                f"Rework limit reached ({MAX_LOOPS} rounds). The {cfg['label']} still requests changes:\n\n{findings}"))
        else:
            enter_stage(db, t, cfg["loop_to"], feedback=f"Feedback from {cfg['label']} (rework round {t.loops}):\n\n{findings}")
    else:
        run.status = "succeeded"
        if cfg.get("gate"):
            _open_gate(db, t, run.stage)
        else:
            _advance(db, t, run.stage)


def answer(db: Session, run: StageRun, text: str):
    t = db.get(Ticket, run.ticket_id)
    qs = "\n".join(f"- {q}" for q in json.loads(run.questions))
    enter_stage(db, t, run.stage, feedback=f"Questions you asked:\n{qs}\n\nHuman's answers:\n{text}")


def decide(db: Session, t: Ticket, gate: Gate, decision: str, comment: str):
    """Raises github.GitHubError (before changing anything) if a merge fails."""
    cfg = BY_NAME[gate.stage]
    if decision == "approved" and kind_of(gate.stage) == "merge":
        github.merge(db.get(Project, t.project_id), t.pr_number)
    gate.status, gate.comment, gate.decided_at = decision, comment, now()
    if decision == "approved":
        _advance(db, t, gate.stage)
    else:
        target = cfg.get("reject_to") or gate.stage
        if target != gate.stage:
            t.loops = 0
        enter_stage(db, t, target, feedback=comment or "Rejected without comment; revise and try again.")


def retry(db: Session, t: Ticket):
    enter_stage(db, t, t.stage)
