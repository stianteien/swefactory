"""Offline walk through the whole workflow with a fake GitHub. Run: docker run --rm -v $PWD/api/tests:/t -v $PWD/workflow.yaml:/app/workflow.yaml:ro -e DATABASE_URL=sqlite:// swefactory-api python /t/simulate.py"""
import sys

sys.path.insert(0, "/app")
from sqlalchemy import select  # noqa: E402

from app import workflow as wf  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.models import Gate, Project, StageRun, Ticket  # noqa: E402

Base.metadata.create_all(engine)
merged = []
wf.github.open_pr = lambda p, branch, title, body: (7, f"https://github.com/x/y/pull/7")
wf.github.merge = lambda p, n: merged.append(n)

db = SessionLocal()


def runs(t, stage=None, status=None):
    q = select(StageRun).where(StageRun.ticket_id == t.id)
    return [r for r in db.scalars(q) if (not stage or r.stage == stage) and (not status or r.status == status)]


def finish(t, status="done", **kw):
    """Complete the one queued run like the worker would."""
    (run,) = [r for r in runs(t) if r.status == "queued"]
    run.status = "running"
    art = {"scope": "# spec", "plan": "# plan", "test": "# test report", "review": "# review"}.get(run.stage)
    wf.on_result(db, run, {"status": status, "summary": f"{run.stage} {status}", "artifact": kw.pop("artifact", art if run.stage != "implement" else None), "tokens": 5000, **kw})
    db.flush()
    return run


def gate(t, decision, comment=""):
    g = db.scalar(select(Gate).where(Gate.ticket_id == t.id, Gate.status == "pending"))
    wf.decide(db, t, g, decision, comment)
    db.flush()


def expect(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


proj = Project(name="p", repo="x/y", token="tok"); db.add(proj); db.flush()
t = Ticket(project_id=proj.id, title="Planet viewer!", description="d")
db.add(t); db.flush()
wf.start_ticket(db, t); db.flush()
expect(t.branch == "ticket/1-planet-viewer", f"branch slug: {t.branch}")
expect(runs(t, "scope", "queued"), "scope run queued")

finish(t); expect(t.state == "awaiting_gate" and t.stage == "scope", "scope -> approval gate")
gate(t, "rejected", "more detail"); expect(runs(t, "scope", "queued")[0].feedback == "more detail", "reject re-runs scope with comment")
finish(t); gate(t, "approved"); expect(t.stage == "plan" and t.state == "running", "approve scope -> plan")
finish(t, implementer="frontend"); expect(t.state == "awaiting_gate" and t.implementer == "frontend", "plan -> gate, implementer hint stored")
gate(t, "approved")
imp = runs(t, "implement", "queued")[0]
expect("frontend-developer" in imp.role, f"implement role picked by hint: {imp.role}")
finish(t); expect(t.stage == "review", "implement -> review (no gate)")
finish(t, "changes_requested", artifact="BUG: crash on click")
expect(t.stage == "implement" and t.loops == 1 and "BUG: crash on click" in runs(t, "implement", "queued")[0].feedback, "review changes_requested -> implement with findings, loops=1")
finish(t); finish(t); expect(t.stage == "test", "implement -> review -> test")
finish(t, "changes_requested", artifact="blocker")
finish(t); finish(t); finish(t, "changes_requested", artifact="blocker 2")
finish(t); finish(t); finish(t, "changes_requested", artifact="blocker 3")
expect(t.loops == 4 and t.state == "awaiting_gate" and t.stage == "test", "rework limit -> escalation gate on test")
g = db.scalar(select(Gate).where(Gate.status == "pending")); expect("Rework limit" in g.note and "blocker 3" in g.note, "escalation note carries findings")
gate(t, "rejected", "do X"); expect(t.stage == "implement" and t.loops == 0, "reject escalation -> implement, loops reset")
finish(t); finish(t); finish(t)  # implement, review, test
expect(t.stage == "merge" and t.state == "awaiting_gate" and t.pr_number == 7, "test done -> PR opened -> merge gate")
gate(t, "approved"); expect(t.state == "done" and merged == [7], "approve merge -> merged, ticket done")

# token cap + missing project
t2 = Ticket(project_id=proj.id, title="b", description="", tokens=wf.MAX_TOKENS + 1); db.add(t2); db.flush()
wf.start_ticket(db, t2); expect(t2.state == "failed" and "Token cap" in t2.error, "token cap fails ticket")
t3 = Ticket(title="c", description=""); db.add(t3); db.flush(); wf.start_ticket(db, t3)
expect(t3.state == "failed" and "no project" in t3.error, "ticket without project fails with a clear message")

# repo parsing
from app.github import GitHubError, parse_repo  # noqa: E402
expect(parse_repo("https://github.com/Foo/bar.git") == "Foo/bar", "parse https url")
expect(parse_repo("git@github.com:Foo/bar.git") == "Foo/bar", "parse ssh url")
expect(parse_repo("Foo/bar") == "Foo/bar", "parse owner/name")
try:
    parse_repo("nonsense"); expect(False, "bad repo rejected")
except GitHubError:
    expect(True, "bad repo rejected")
print("ALL OK")
