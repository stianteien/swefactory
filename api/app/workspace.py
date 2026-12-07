"""Shared per-ticket file workspace: how stages of a repo-less workflow hand work to each other, and where the
ticket owner's uploads go. File bytes live in object storage; this module keeps the versions in Postgres."""
import hashlib
import posixpath
import tempfile
import uuid
import zipfile

from sqlalchemy import delete as sql_delete, func, select
from sqlalchemy.orm import Session

from . import storage
from .models import StageRun, WorkspaceFile

DELIVERABLES = "deliverables/"  # the final results; everything else in the workspace is working material
MAX_FILE = 50 * 1024 * 1024  # bytes per file
MAX_RUN = 200 * 1024 * 1024  # bytes uploaded by one stage run


class WorkspaceError(ValueError):
    pass


def clean_path(path: str) -> str:
    p = posixpath.normpath(path.replace("\\", "/")) if path else ""
    if not p or p in (".", "..") or p.startswith(("/", "../")) or "\x00" in p:
        raise WorkspaceError(f"Invalid workspace path: {path!r}")
    return p


def _latest(ticket_id: int):
    return select(func.max(WorkspaceFile.id)).where(WorkspaceFile.ticket_id == ticket_id).group_by(WorkspaceFile.path)


def listing(db: Session, ticket_id: int) -> list[dict]:
    """Current files, sorted by path, with the stage that last wrote each ("upload" for the owner's files)."""
    rows = db.execute(
        select(WorkspaceFile.path, WorkspaceFile.size, WorkspaceFile.sha256, WorkspaceFile.deleted,
               WorkspaceFile.created_at, StageRun.stage)
        .outerjoin(StageRun, StageRun.id == WorkspaceFile.run_id)
        .where(WorkspaceFile.id.in_(_latest(ticket_id)))
        .order_by(WorkspaceFile.path)
    ).all()
    return [{"path": r.path, "size": r.size, "sha256": r.sha256, "stage": r.stage or "upload", "updated_at": r.created_at,
             "deliverable": r.path.startswith(DELIVERABLES)}
            for r in rows if not r.deleted]


def deliverable_counts(db: Session) -> dict[int, int]:
    """Number of current deliverable files per ticket, for the board."""
    latest = select(func.max(WorkspaceFile.id)).group_by(WorkspaceFile.ticket_id, WorkspaceFile.path)
    rows = db.execute(
        select(WorkspaceFile.ticket_id, func.count())
        .where(WorkspaceFile.id.in_(latest), WorkspaceFile.deleted.is_(False), WorkspaceFile.path.like(DELIVERABLES + "%"))
        .group_by(WorkspaceFile.ticket_id)
    ).all()
    return dict(rows)


def read(db: Session, ticket_id: int, path: str) -> WorkspaceFile | None:
    f = db.scalar(select(WorkspaceFile).where(WorkspaceFile.ticket_id == ticket_id, WorkspaceFile.path == path)
                  .order_by(WorkspaceFile.id.desc()).limit(1))
    return None if not f or f.deleted else f


def put(db: Session, ticket_id: int, run: StageRun | None, path: str, data: bytes):
    """Store a new version of a file (skipped when the content is unchanged). `run` is None for owner uploads."""
    path = clean_path(path)
    if len(data) > MAX_FILE:
        raise WorkspaceError(f"{path} is over {MAX_FILE // 2**20} MB")
    if run:
        so_far = db.scalar(select(func.coalesce(func.sum(WorkspaceFile.size), 0)).where(WorkspaceFile.run_id == run.id))
        if so_far + len(data) > MAX_RUN:
            raise WorkspaceError(f"A stage can upload at most {MAX_RUN // 2**20} MB")
    sha = hashlib.sha256(data).hexdigest()
    cur = read(db, ticket_id, path)
    if cur and cur.sha256 == sha:
        return
    key = f"tickets/{ticket_id}/{uuid.uuid4().hex}"
    storage.store().put(key, data)
    db.add(WorkspaceFile(ticket_id=ticket_id, run_id=run.id if run else None, path=path, key=key, sha256=sha, size=len(data)))


def delete(db: Session, ticket_id: int, run: StageRun | None, path: str):
    path = clean_path(path)
    if read(db, ticket_id, path):
        db.add(WorkspaceFile(ticket_id=ticket_id, run_id=run.id if run else None, path=path, deleted=True))


def purge(db: Session, ticket_id: int):
    """Remove every version of every file of a ticket (rows and stored objects)."""
    for key in db.scalars(select(WorkspaceFile.key).where(WorkspaceFile.ticket_id == ticket_id, WorkspaceFile.key != "")):
        storage.store().delete(key)
    db.execute(sql_delete(WorkspaceFile).where(WorkspaceFile.ticket_id == ticket_id))


def stream(f: WorkspaceFile):
    return storage.store().stream(f.key)


def bundle(db: Session, ticket_id: int, prefix: str = ""):
    """Current files (only those under `prefix`, which is stripped from the names) as one zip.
    Returns (file object positioned at 0, size). Caller closes it."""
    tmp = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for item in listing(db, ticket_id):
            if not item["path"].startswith(prefix):
                continue
            with z.open(item["path"][len(prefix):], "w") as out:
                for chunk in stream(read(db, ticket_id, item["path"])):
                    out.write(chunk)
    size = tmp.tell()
    tmp.seek(0)
    return tmp, size
