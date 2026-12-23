from pathlib import Path
from typing import Generator
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


def _ensure_sqlite_dir(database_url: str) -> None:
    if database_url.startswith("sqlite:///"):
        raw_path = database_url.replace("sqlite:///", "", 1)
        if raw_path and raw_path != ":memory:":
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)


settings = get_settings()
_ensure_sqlite_dir(settings.DATABASE_URL)

connect_args = {"check_same_thread": False} if settings.DATABASE_URL.startswith("sqlite") else {}

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True,
    future=True,
)

if settings.DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, future=True)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _ensure_usage_record_columns() -> None:
    """Safely adds additive columns to existing usage_records tables without losing data."""
    try:
        inspector = inspect(engine)
        if not inspector.has_table("usage_records"):
            return
        existing_cols = {c["name"] for c in inspector.get_columns("usage_records")}
        with engine.begin() as conn:
            if "conversation_id" not in existing_cols:
                conn.execute(text("ALTER TABLE usage_records ADD COLUMN conversation_id VARCHAR(36)"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_usage_records_conversation_id "
                        "ON usage_records (conversation_id)"
                    )
                )
            if "task_id" not in existing_cols:
                conn.execute(text("ALTER TABLE usage_records ADD COLUMN task_id VARCHAR(36)"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_usage_records_task_id "
                        "ON usage_records (task_id)"
                    )
                )
            if "tokens_thinking" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE usage_records ADD COLUMN tokens_thinking INTEGER NOT NULL DEFAULT 0")
                )
            if "tokens_cached" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE usage_records ADD COLUMN tokens_cached INTEGER NOT NULL DEFAULT 0")
                )
    except Exception:
        # Never block startup if schema already matches or dialect rejects SQLite syntax
        pass


def _ensure_code_workspace_columns() -> None:
    """Safely adds conversation_id to existing code_workspaces tables without losing data."""
    try:
        inspector = inspect(engine)
        if not inspector.has_table("code_workspaces"):
            return
        existing_cols = {c["name"] for c in inspector.get_columns("code_workspaces")}
        with engine.begin() as conn:
            if "conversation_id" not in existing_cols:
                conn.execute(text("ALTER TABLE code_workspaces ADD COLUMN conversation_id VARCHAR(36)"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_code_workspaces_conversation_id "
                        "ON code_workspaces (conversation_id)"
                    )
                )
    except Exception:
        pass


def init_db() -> None:
    from app.database import models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    _ensure_usage_record_columns()
    _ensure_code_workspace_columns()
