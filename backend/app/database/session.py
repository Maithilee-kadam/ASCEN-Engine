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


def _ensure_file_record_columns() -> None:
    """Safely adds additive columns to existing files tables without losing data."""
    try:
        inspector = inspect(engine)
        if not inspector.has_table("files"):
            return
        existing_cols = {c["name"] for c in inspector.get_columns("files")}
        with engine.begin() as conn:
            if "conversation_id" not in existing_cols:
                conn.execute(text("ALTER TABLE files ADD COLUMN conversation_id VARCHAR(36)"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_files_conversation_id "
                        "ON files (conversation_id)"
                    )
                )
            if "message_id" not in existing_cols:
                conn.execute(text("ALTER TABLE files ADD COLUMN message_id VARCHAR(36)"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_files_message_id "
                        "ON files (message_id)"
                    )
                )
            if "status" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE files ADD COLUMN status VARCHAR(24) NOT NULL DEFAULT 'ready'")
                )
            if "metadata_json" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE files ADD COLUMN metadata_json JSON NOT NULL DEFAULT '{}'")
                )
    except Exception:
        pass


def _ensure_universal_engine_columns() -> None:
    """Safely adds additive lifecycle/network/approval columns and indexes to existing DBs."""
    try:
        inspector = inspect(engine)
        if not inspector.has_table("workspace_service_instances"):
            return
        existing_cols = {c["name"] for c in inspector.get_columns("workspace_service_instances")}
        with engine.begin() as conn:
            additions = [
                ("allow_inter_service_network", "BOOLEAN NOT NULL DEFAULT 0"),
                ("allow_outbound_network", "BOOLEAN NOT NULL DEFAULT 0"),
                ("allow_loopback_preview", "BOOLEAN NOT NULL DEFAULT 0"),
                ("config_json", "JSON NOT NULL DEFAULT '{}'"),
                ("cleanup_attempts", "INTEGER NOT NULL DEFAULT 0"),
                ("approved_at", "DATETIME"),
            ]
            for col_name, col_ddl in additions:
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE workspace_service_instances ADD COLUMN {col_name} {col_ddl}"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_wsi_user_ws_status "
                    "ON workspace_service_instances (user_id, workspace_id, status)"
                )
            )
            if inspector.has_table("runtime_pull_approvals"):
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_rpa_user_ws_status "
                        "ON runtime_pull_approvals (user_id, workspace_id, status)"
                    )
                )
            if inspector.has_table("verification_network_approvals"):
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_vna_user_ws_status "
                        "ON verification_network_approvals (user_id, workspace_id, status)"
                    )
                )
    except Exception:
        pass


def init_db() -> None:
    from app.database import models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    _ensure_usage_record_columns()
    _ensure_code_workspace_columns()
    _ensure_file_record_columns()
    _ensure_universal_engine_columns()
