"""Offline walk through the whole workflow with a fake GitHub. Run: docker run --rm -v $PWD/api/tests:/t -v $PWD/workflows:/app/workflows:ro -e DATABASE_URL=sqlite:// swefactory-api python /t/simulate.py"""
import os
import sys

sys.path.insert(0, os.environ.get("APP_DIR", "/app"))
from sqlalchemy import select  # noqa: E402

from app import workflow as wf  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app import storage, workspace as ws  # noqa: E402
storage.set_store(storage.MemoryStore())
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
t2 = Ticket(project_id=proj.id, title="b", description="", tokens=wf.WORKFLOWS['software'].max_tokens + 1); db.add(t2); db.flush()
wf.start_ticket(db, t2); expect(t2.state == "failed" and "Token cap" in t2.error, "token cap fails ticket")
t3 = Ticket(title="c", description=""); db.add(t3); db.flush(); wf.start_ticket(db, t3)
expect(t3.state == "failed" and "no project" in t3.error, "ticket without project fails with a clear message")

# general workflow: no repo, files travel through the workspace, human accepts deliverables
gp = Project(name="g", workflow="general"); db.add(gp); db.flush()
g1 = Ticket(project_id=gp.id, title="Market note", description="d"); db.add(g1); db.flush()
wf.start_ticket(db, g1); db.flush()
expect(g1.branch == "" and runs(g1, "brief", "queued"), "general ticket starts without a branch")
finish(g1, implementer="analysis"); gate(g1, "approved")
expect(g1.stage == "research" and g1.state == "running", "brief approved -> research")


def write(t, stage_run, files, deleted=()):
    for p, data in files.items():
        ws.put(db, t.id, stage_run, p, data)
    for p in deleted:
        ws.delete(db, t.id, stage_run, p)
    db.flush()


r = finish(g1)  # research ends (workspace pushed below, as the worker would before reporting)
write(g1, r, {"research.md": b"# findings", "data/raw.csv": b"a,b\n1,2\n"})
expect(g1.stage == "produce" and "analytics-reporter" in runs(g1, "produce", "queued")[0].role, "hint 'analysis' picks the analyst role")
expect([f["path"] for f in ws.listing(db, g1.id)] == ["data/raw.csv", "research.md"], "workspace lists pushed files")
r = finish(g1)  # produce
write(g1, r, {"deliverables/report.md": b"v1", "research.md": b"# findings"}, deleted=["data/raw.csv"])
expect([f["path"] for f in ws.listing(db, g1.id)] == ["deliverables/report.md", "research.md"], "deleted file leaves the workspace, unchanged file isn't re-versioned")
expect(ws.read(db, g1.id, "research.md").run_id != r.id, "unchanged file keeps its original version")
finish(g1, "changes_requested", artifact="Blocker: deliverables/report.md - add sources")
expect(g1.stage == "produce" and g1.loops == 1, "review changes_requested -> produce")
r = finish(g1); write(g1, r, {"deliverables/report.md": b"v2"})
expect(b"".join(ws.stream(ws.read(db, g1.id, "deliverables/report.md"))) == b"v2", "rework writes a new version of the file")
finish(g1)
expect(g1.stage == "summary" and g1.state == "running", "review done -> summary")
finish(g1, artifact="## Result\n- report.md")
expect(g1.stage == "deliver" and g1.state == "awaiting_gate", "summary done -> deliver gate")
import zipfile  # noqa: E402
tmp, _ = ws.bundle(db, g1.id)
expect(sorted(zipfile.ZipFile(tmp).namelist()) == ["deliverables/report.md", "research.md"], "full bundle holds every current file")
tmp, _ = ws.bundle(db, g1.id, ws.DELIVERABLES)
expect(zipfile.ZipFile(tmp).namelist() == ["report.md"], "deliverables bundle holds only the final files, without the folder prefix")
expect(ws.deliverable_counts(db).get(g1.id) == 1 and [f["deliverable"] for f in ws.listing(db, g1.id)] == [True, False], "deliverables are flagged and counted")
ws.put(db, g1.id, None, "brief-input.pdf", b"%PDF owner upload"); db.flush()
expect([f["stage"] for f in ws.listing(db, g1.id) if f["path"] == "brief-input.pdf"] == ["upload"], "owner upload is listed with source 'upload'")
expect(not [f for f in ws.listing(db, g1.id) if f["path"] == "brief-input.pdf" and f["deliverable"]], "an upload is not a deliverable")
ws.delete(db, g1.id, None, "brief-input.pdf"); db.flush()
expect("brief-input.pdf" not in [f["path"] for f in ws.listing(db, g1.id)], "owner can remove an uploaded file")
gate(g1, "rejected", "tighten it"); expect(g1.stage == "produce" and runs(g1, "produce", "queued")[0].feedback == "tighten it", "reject deliver -> produce with comment")
r = finish(g1); finish(g1); finish(g1); gate(g1, "approved")
expect(g1.state == "done", "accept deliverables -> done")
for bad in ("../x", "/etc/passwd", "", "a/../../b"):
    try:
        ws.clean_path(bad); expect(False, f"path {bad!r} rejected")
    except ws.WorkspaceError:
        expect(True, f"path {bad!r} rejected")
try:
    ws.put(db, g1.id, r, "big", b"x" * (ws.MAX_FILE + 1)); expect(False, "oversized file rejected")
except ws.WorkspaceError:
    expect(True, "oversized file rejected")
gp2 = Project(name="g2", workflow="software"); db.add(gp2); db.flush()
g2 = Ticket(project_id=gp2.id, title="x", description=""); db.add(g2); db.flush(); wf.start_ticket(db, g2)
expect(g2.state == "failed" and "needs" in g2.error, "repo workflow on a project without repo fails clearly")

g3 = Ticket(project_id=gp.id, title="to delete", description="", state="backlog"); db.add(g3); db.flush()
ws.put(db, g3.id, None, "a.txt", b"x"); db.flush(); n = len(storage.store().objects)
ws.purge(db, g3.id); db.flush()
expect(not ws.listing(db, g3.id) and len(storage.store().objects) == n - 1, "purge removes a ticket's files and objects")

# packages: workflow-level + stage-level merge, bad entries rejected
gw = wf.WORKFLOWS["general"]
merged = wf.Workflow("t", {"stages": [{"name": "a"}], "packages": {"pip": ["pandas"]}}).packages({"packages": {"pip": ["pandas", "numpy"], "npm": ["docx"]}})
expect(merged == {"pip": ["pandas", "numpy"], "npm": ["docx"]}, f"packages merge without duplicates: {merged}")
for bad in ({"pip": ["--index-url=http://evil"]}, {"apt": ["x"]}):
    try:
        wf.Workflow("t", {"stages": [{"name": "a", "packages": bad}]}); expect(False, f"bad packages {bad} rejected")
    except ValueError:
        expect(True, f"bad packages {bad} rejected")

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
