from datetime import datetime, timezone

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Text, TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def now():
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Columns are timezone-naive in Postgres; always hand back aware UTC datetimes."""
    impl = DateTime
    cache_ok = True

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    repo: Mapped[str | None]  # owner/name; empty for projects whose workflow needs no repository
    token: Mapped[str | None]  # GitHub PAT; never returned by the API
    workflow: Mapped[str] = mapped_column(default="software")  # file name (without .yaml) in workflows/
    default_branch: Mapped[str] = mapped_column(default="main")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=now)


class Ticket(Base):
    __tablename__ = "tickets"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), index=True)
    title: Mapped[str]
    description: Mapped[str] = mapped_column(Text, default="")
    stage: Mapped[str] = mapped_column(default="")
    # backlog | queued (start pressed, waiting on blocked_by) | running | awaiting_gate | awaiting_input | done | failed | cancelled
    state: Mapped[str] = mapped_column(default="running")
    error: Mapped[str] = mapped_column(Text, default="")
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    active_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    branch: Mapped[str] = mapped_column(default="")
    pr_number: Mapped[int | None]
    pr_url: Mapped[str] = mapped_column(default="")
    loops: Mapped[int] = mapped_column(default=0)  # rework rounds so far
    implementer: Mapped[str] = mapped_column(default="")  # role hint chosen by the planner
    rush: Mapped[bool] = mapped_column(default=False)  # "just finish": later stages run with minimal effort
    skip_review: Mapped[bool] = mapped_column(default=False)  # the review stage is passed over
    blocked_by: Mapped[int | None] = mapped_column(ForeignKey("tickets.id"))  # can't start until that ticket is done (merged)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=now)


class StageRun(Base):
    __tablename__ = "stage_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    stage: Mapped[str]
    role: Mapped[str] = mapped_column(default="")  # agency-agents role file actually used
    attempt: Mapped[int] = mapped_column(default=1)
    # queued | running | succeeded | needs_input | failed | cancelled
    status: Mapped[str] = mapped_column(default="queued")
    token: Mapped[str]
    container_id: Mapped[str | None]
    feedback: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    questions: Mapped[str] = mapped_column(Text, default="[]")  # JSON list
    retryable: Mapped[bool] = mapped_column(default=False)  # failed for infrastructure reasons (stall/crash/timeout)
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    active_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=now)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Artifact(Base):
    __tablename__ = "artifacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("stage_runs.id"))
    kind: Mapped[str]
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=now)


class Gate(Base):
    __tablename__ = "gates"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    stage: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending")  # pending | approved | rejected
    comment: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(Text, default="")  # why the human is being asked (e.g. rework limit hit)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=now)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class WorkspaceFile(Base):
    """One version of a file in a ticket's shared workspace. The newest row per (ticket, path) is current;
    a `deleted` row removes the file. Older rows are kept as history."""
    __tablename__ = "workspace_files"
    __table_args__ = (Index("ix_workspace_ticket_path", "ticket_id", "path"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"))
    run_id: Mapped[int | None] = mapped_column(ForeignKey("stage_runs.id"))  # null: uploaded by the ticket owner
    path: Mapped[str]  # relative to .factory/out/, posix separators
    key: Mapped[str] = mapped_column(default="")  # object key in the S3 bucket; empty for a deletion
    sha256: Mapped[str] = mapped_column(default="")
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    deleted: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=now)


class TicketMessage(Base):
    """A note from the ticket owner, sent at any time. A running agent gets it through its inbox file;
    every stage that starts later sees it among the human decisions."""
    __tablename__ = "ticket_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=now)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(index=True)
    run_id: Mapped[int]
    data: Mapped[str] = mapped_column(Text)  # raw stream-json line
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=now)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(default="")


def is_paused(db) -> bool:
    s = db.get(Setting, "paused")
    return bool(s and s.value == "1")
