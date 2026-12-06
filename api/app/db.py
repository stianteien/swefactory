import os

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


# create_all() doesn't add columns to existing tables; keep this list in sync with new model columns.
_ADD_COLUMNS = [
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS project_id INTEGER REFERENCES projects(id)",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS branch VARCHAR DEFAULT '' NOT NULL",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS pr_number INTEGER",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS pr_url VARCHAR DEFAULT '' NOT NULL",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS loops INTEGER DEFAULT 0 NOT NULL",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS implementer VARCHAR DEFAULT '' NOT NULL",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS blocked_by INTEGER REFERENCES tickets(id)",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS rush BOOLEAN DEFAULT FALSE NOT NULL",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS skip_review BOOLEAN DEFAULT FALSE NOT NULL",
    "ALTER TABLE stage_runs ADD COLUMN IF NOT EXISTS role VARCHAR DEFAULT '' NOT NULL",
    "ALTER TABLE gates ADD COLUMN IF NOT EXISTS note TEXT DEFAULT '' NOT NULL",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS tokens BIGINT DEFAULT 0 NOT NULL",
    "ALTER TABLE stage_runs ADD COLUMN IF NOT EXISTS tokens BIGINT DEFAULT 0 NOT NULL",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS active_ms BIGINT DEFAULT 0 NOT NULL",
    "ALTER TABLE stage_runs ADD COLUMN IF NOT EXISTS active_ms BIGINT DEFAULT 0 NOT NULL",
    "ALTER TABLE stage_runs ADD COLUMN IF NOT EXISTS retryable BOOLEAN DEFAULT FALSE NOT NULL",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS workflow VARCHAR DEFAULT 'software' NOT NULL",
    "ALTER TABLE projects ALTER COLUMN repo DROP NOT NULL",
    "ALTER TABLE projects ALTER COLUMN token DROP NOT NULL",
    "ALTER TABLE workspace_files ADD COLUMN IF NOT EXISTS key VARCHAR DEFAULT '' NOT NULL",
    "ALTER TABLE workspace_files DROP COLUMN IF EXISTS content",
    "ALTER TABLE workspace_files ALTER COLUMN run_id DROP NOT NULL",
    # cost_usd was replaced by tokens; old databases still have it as NOT NULL, which breaks inserts.
    "ALTER TABLE tickets DROP COLUMN IF EXISTS cost_usd",
    "ALTER TABLE stage_runs DROP COLUMN IF EXISTS cost_usd",
]


def init_db():
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for stmt in _ADD_COLUMNS:
            conn.execute(text(stmt))
