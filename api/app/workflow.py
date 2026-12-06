"""Ticket state machine driven by the workflow files in workflows/ (one per project type)."""
import glob
import json
import os
import re
import secrets

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import github
from .models import Artifact, Gate, Project, StageRun, Ticket, now

AUTO_RETRY = "[auto-retry]"
DEFAULT = "software"
PACKAGE_MANAGERS = ("pip", "npm")
REPO_KINDS = ("pr", "merge")  # built-in steps that only make sense with a repository


class Workflow:
    def __init__(self, name: str, cfg: dict):
        self.name, self.cfg = name, cfg
        self.label = cfg.get("label") or name.title()
        self.stages = cfg["stages"]
        self.by_name = {s["name"]: s for s in self.stages}
        self.max_tokens = int(os.environ.get("MAX_TICKET_TOKENS") or cfg.get("max_ticket_tokens", 5000000))
        self.max_loops = int(cfg.get("max_loops", 3))
        self.max_auto_retries = int(cfg.get("max_auto_retries", 2))
        self.default_idle_timeout = int(cfg.get("idle_timeout_seconds", 300))
        self.workspace = bool(cfg.get("workspace"))  # stages share files through .factory/out/
        self.system_prompt = (cfg.get("system_prompt") or "").strip()
        for src in [cfg, *self.stages]:  # fail at startup on a bad packages: block, not mid-run
            for mgr, specs in (src.get("packages") or {}).items():
                if mgr not in PACKAGE_MANAGERS or not all(isinstance(x, str) and x and not x.startswith("-") for x in specs):
                    raise ValueError(f"{name}.yaml: invalid packages entry {mgr}: {specs}")
        self.uses_repo = any(s.get("branch") or s.get("needs_repo") or s.get("kind") in REPO_KINDS for s in self.stages)

    def idle_timeout(self, cfg: dict) -> int:
        """Seconds of silence from a worker before it counts as stalled (0 disables)."""
        return int(cfg.get("idle_timeout_seconds", self.default_idle_timeout))

    def packages(self, cfg: dict) -> dict[str, list[str]]:
        """What the worker installs before the stage starts: the workflow's list plus the stage's own."""
        out: dict[str, list[str]] = {}
        for src in (self.cfg, cfg):
            for mgr, specs in (src.get("packages") or {}).items():
                out.setdefault(mgr, []).extend(x for x in specs if x not in out.get(mgr, []))
        return out

    def kind_of(self, name: str) -> str:
        return self.by_name[name].get("kind", "worker")

    def next(self, name: str) -> str | None:
        names = [s["name"] for s in self.stages]
        i = names.index(name)
        return names[i + 1] if i + 1 < len(names) else None


def _load() -> dict[str, Workflow]:
    d = os.environ.get("WORKFLOWS_DIR", "/app/workflows")
    out = {}
    for path in sorted(glob.glob(os.path.join(d, "*.yaml"))):
        name = os.path.basename(path).removesuffix(".yaml")
        with open(path) as f:
            out[name] = Workflow(name, yaml.safe_load(f))
    if DEFAULT not in out:
        raise RuntimeError(f"No {DEFAULT}.yaml workflow in {d}")
    return out


WORKFLOWS = _load()


def of_project(p: Project | None) -> Workflow:
    return WORKFLOWS[p.workflow if p else DEFAULT]


def of_ticket(db: Session, t: Ticket) -> Workflow:
    return of_project(db.get(Project, t.project_id) if t.project_id else None)


def stage_cfg(db: Session, run: StageRun) -> dict:
    return of_ticket(db, db.get(Ticket, run.ticket_id)).by_name[run.stage]


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "ticket"


def open_blocker(db: Session, t: Ticket) -> Ticket | None:
    """The ticket this one is waiting on, unless it is already done (merged)."""
    b = db.get(Ticket, t.blocked_by) if t.blocked_by else None
    return b if b and b.state != "done" else None


def start_ticket(db: Session, t: Ticket):
    w = of_ticket(db, t)
    if w.uses_repo:
        t.branch = f"ticket/{t.id}-{slugify(t.title)}"
    enter_stage(db, t, w.stages[0]["name"])


def _fail(t: Ticket, msg: str):
    t.state, t.error = "failed", msg


def _role_for(t: Ticket, cfg: dict) -> str:
    return (cfg.get("roles_by_hint") or {}).get(t.implementer, cfg["role"])


def _open_gate(db: Session, t: Ticket, stage: str, note: str = ""):
    db.add(Gate(ticket_id=t.id, stage=stage, note=note))
    t.stage, t.state = stage, "awaiting_gate"


def enter_stage(db: Session, t: Ticket, name: str, feedback: str = ""):
    w = of_ticket(db, t)
    cfg, kind = w.by_name[name], w.kind_of(name)
    t.stage = name
    if kind in ("merge", "deliver"):
        _open_gate(db, t, name)
        return
    if kind == "pr":
        _open_pr(db, t)
        return
    if name == "review" and t.skip_review:
        _advance(db, t, name)
        return
    if t.tokens >= w.max_tokens:
        _fail(t, f"Token cap {w.max_tokens:,} reached")
        return
    if w.uses_repo and not t.branch:  # tickets created before branches existed
        t.branch = f"ticket/{t.id}-{slugify(t.title)}"
    p = db.get(Project, t.project_id) if t.project_id else None
    if not p:
        _fail(t, "This ticket has no project. Create a project and open tickets in it.")
        return
    if w.uses_repo and not (p.repo and p.token):
        _fail(t, f"Project '{p.name}' has no repository or token, which the {w.label} workflow needs.")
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
    nxt = of_ticket(db, t).next(stage)
    if nxt:
        enter_stage(db, t, nxt)
    else:
        t.state = "done"


def infra_failure(db: Session, run: StageRun, msg: str):
    """A run died for infrastructure reasons (stall, crash, timeout, no container).
    Re-queue the same stage up to MAX_AUTO_RETRIES times before failing the ticket."""
    t = db.get(Ticket, run.ticket_id)
    max_retries = of_ticket(db, t).max_auto_retries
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
    if chain > max_retries:
        _fail(t, f"{msg}\n\n(gave up after {max_retries} automatic retries)"[-2000:])
        return
    original = run.feedback.split("\n\n", 1)[1] if run.feedback.startswith(AUTO_RETRY) and "\n\n" in run.feedback else (
        "" if run.feedback.startswith(AUTO_RETRY) else run.feedback)
    note = " ".join(msg.split())[:300]
    enter_stage(db, t, run.stage, feedback=(
        f"{AUTO_RETRY} Attempt {chain} was interrupted ({note}). Work it had not saved or pushed is lost; "
        f"check what exists first, then carry on.\n\n{original}").rstrip())


def on_result(db: Session, run: StageRun, res: dict):
    t = db.get(Ticket, run.ticket_id)
    w = of_ticket(db, t)
    cfg = w.by_name[run.stage]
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
        if t.loops > w.max_loops:
            _open_gate(db, t, run.stage, note=(
                f"Rework limit reached ({w.max_loops} rounds). The {cfg['label']} still requests changes:\n\n{findings}"))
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
    w = of_ticket(db, t)
    cfg = w.by_name[gate.stage]
    if decision == "approved" and w.kind_of(gate.stage) == "merge":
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
