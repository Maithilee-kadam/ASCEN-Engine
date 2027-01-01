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
            if "active_chat_id" not in existing_cols:
                conn.execute(text("ALTER TABLE code_workspaces ADD COLUMN active_chat_id VARCHAR(36)"))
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
            if "workspace_id" not in existing_cols:
                conn.execute(text("ALTER TABLE files ADD COLUMN workspace_id VARCHAR(36)"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_files_workspace_id "
                        "ON files (workspace_id)"
                    )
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


def _ensure_code_execution_columns() -> None:
    """Safely adds additive interpretation_json column to chat_code_executions."""
    try:
        inspector = inspect(engine)
        if not inspector.has_table("chat_code_executions"):
            return
        existing_cols = {c["name"] for c in inspector.get_columns("chat_code_executions")}
        if "interpretation_json" not in existing_cols:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE chat_code_executions ADD COLUMN interpretation_json JSON NOT NULL DEFAULT '{}'")
                )
    except Exception:
        pass


def _ensure_message_columns() -> None:
    """Safely adds additive message versioning/branching columns to existing messages tables."""
    try:
        inspector = inspect(engine)
        if not inspector.has_table("messages"):
            return
        existing_cols = {c["name"] for c in inspector.get_columns("messages")}
        with engine.begin() as conn:
            if "is_active" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE messages ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT 1")
                )
            if "edit_group_id" not in existing_cols:
                conn.execute(text("ALTER TABLE messages ADD COLUMN edit_group_id VARCHAR(36)"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_messages_edit_group_id "
                        "ON messages (edit_group_id)"
                    )
                )
            if "parked_under_version_id" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE messages ADD COLUMN parked_under_version_id VARCHAR(36)")
                )
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_messages_parked_under_version_id "
                        "ON messages (parked_under_version_id)"
                    )
                )
    except Exception:
        pass


def _build_sqlite_fk_clause(fk_group: list[tuple]) -> str:
    """Rebuilds a SQLite FOREIGN KEY clause from PRAGMA foreign_key_list rows."""
    ordered = sorted(fk_group, key=lambda r: r[1])
    target_table = ordered[0][2]
    src_cols = ", ".join(f'"{r[3]}"' for r in ordered)
    dst_cols = ", ".join(f'"{r[4]}"' for r in ordered)
    on_update = ordered[0][5]
    on_delete = ordered[0][6]
    clause = f'FOREIGN KEY({src_cols}) REFERENCES "{target_table}" ({dst_cols})'
    if on_update and on_update.upper() != "NO ACTION":
        clause += f" ON UPDATE {on_update}"
    if on_delete and on_delete.upper() != "NO ACTION":
        clause += f" ON DELETE {on_delete}"
    return clause


def _remove_legacy_projects_module() -> None:
    """Safely and idempotently removes the legacy standalone Projects table and project_id FKs.

    Preserves all rows, unrelated columns (including additive columns such as
    conversations.workspace_id), non-project foreign keys, and indexes.
    """
    from app.core.logging import logger

    if not settings.DATABASE_URL.startswith("sqlite"):
        inspector = inspect(engine)
        if inspector.has_table("projects"):
            logger.warning(
                "Legacy 'projects' table detected on non-SQLite database; "
                "run an explicit SQL migration to drop project_id FKs and 'projects'."
            )
        return

    raw_conn = engine.raw_connection()
    orig_isolation = raw_conn.isolation_level
    try:
        raw_conn.isolation_level = None
        cur = raw_conn.cursor()

        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        tables = [r[0] for r in cur.fetchall()]
        has_projects_table = "projects" in tables

        known_dependent_tables = {"conversations", "tasks", "files", "code_workspaces"}
        tables_to_rebuild: list[str] = []
        unexpected_dependents: list[str] = []

        for tbl in tables:
            if tbl == "projects":
                continue
            cur.execute(f'PRAGMA table_info("{tbl}")')
            cols = [r[1] for r in cur.fetchall()]
            cur.execute(f'PRAGMA foreign_key_list("{tbl}")')
            fks = cur.fetchall()
            has_proj_fk = any(fk[2] == "projects" for fk in fks)
            has_proj_col = "project_id" in cols

            if has_proj_fk or (has_proj_col and tbl in known_dependent_tables):
                if tbl in known_dependent_tables:
                    tables_to_rebuild.append(tbl)
                else:
                    unexpected_dependents.append(tbl)

        if unexpected_dependents:
            raise RuntimeError(
                f"Refusing to drop legacy 'projects' table: unexpected dependent table(s) "
                f"reference it: {sorted(unexpected_dependents)}"
            )

        if not has_projects_table and not tables_to_rebuild:
            return

        # Snapshot pre-existing FK violations so we never fail on unrelated legacy orphans
        # while still strictly guaranteeing ZERO new violations and ZERO references to 'projects'.
        from collections import Counter

        cur.execute("PRAGMA foreign_key_check")
        before_fk_counts = Counter((r[0], r[2]) for r in cur.fetchall())

        # Must disable FK checks outside an active transaction in SQLite
        cur.execute("PRAGMA foreign_keys=OFF")
        cur.execute("BEGIN IMMEDIATE")
        try:
            for tbl in tables_to_rebuild:
                cur.execute(f'SELECT COUNT(*) FROM "{tbl}"')
                before_count = cur.fetchone()[0]

                cur.execute(f'PRAGMA table_info("{tbl}")')
                col_rows = cur.fetchall()
                kept_cols = [r for r in col_rows if r[1] != "project_id"]

                cur.execute(f'PRAGMA foreign_key_list("{tbl}")')
                fk_rows = cur.fetchall()
                fk_groups: dict[int, list[tuple]] = {}
                for fk in fk_rows:
                    if fk[2] == "projects" or fk[3] == "project_id":
                        continue
                    fk_groups.setdefault(fk[0], []).append(fk)

                cur.execute(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                    (tbl,),
                )
                preserved_indexes: list[str] = []
                for idx_name, idx_sql in cur.fetchall():
                    cur.execute(f'PRAGMA index_info("{idx_name}")')
                    idx_cols = [r[2] for r in cur.fetchall()]
                    if "project_id" not in idx_cols:
                        preserved_indexes.append(idx_sql)

                pk_cols = [r[1] for r in sorted((r for r in kept_cols if r[5] > 0), key=lambda r: r[5])]
                col_defs: list[str] = []
                for _, name, col_type, notnull, dflt_value, pk in kept_cols:
                    parts = [f'"{name}"', col_type or "TEXT"]
                    if notnull:
                        parts.append("NOT NULL")
                    if dflt_value is not None:
                        parts.append(f"DEFAULT {dflt_value}")
                    if pk and len(pk_cols) == 1:
                        parts.append("PRIMARY KEY")
                    col_defs.append(" ".join(parts))

                if len(pk_cols) > 1:
                    col_defs.append("PRIMARY KEY (" + ", ".join(f'"{c}"' for c in pk_cols) + ")")

                for fk_id in sorted(fk_groups):
                    col_defs.append(_build_sqlite_fk_clause(fk_groups[fk_id]))

                tmp_tbl = f"__new_{tbl}"
                cur.execute(f'DROP TABLE IF EXISTS "{tmp_tbl}"')
                cur.execute(f'CREATE TABLE "{tmp_tbl}" ({", ".join(col_defs)})')

                copy_col_names = ", ".join(f'"{r[1]}"' for r in kept_cols)
                cur.execute(
                    f'INSERT INTO "{tmp_tbl}" ({copy_col_names}) '
                    f'SELECT {copy_col_names} FROM "{tbl}"'
                )

                cur.execute(f'SELECT COUNT(*) FROM "{tmp_tbl}"')
                after_count = cur.fetchone()[0]
                if after_count != before_count:
                    raise RuntimeError(
                        f"Row count mismatch rebuilding '{tbl}': before={before_count}, after={after_count}"
                    )

                cur.execute(f'DROP TABLE "{tbl}"')
                cur.execute(f'ALTER TABLE "{tmp_tbl}" RENAME TO "{tbl}"')
                for idx_sql in preserved_indexes:
                    cur.execute(idx_sql)

            # Re-verify zero remaining foreign keys point to 'projects' before dropping it
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
            for (tbl_name,) in cur.fetchall():
                if tbl_name == "projects":
                    continue
                cur.execute(f'PRAGMA foreign_key_list("{tbl_name}")')
                if any(fk[2] == "projects" for fk in cur.fetchall()):
                    raise RuntimeError(
                        f"Aborting DROP TABLE projects: table '{tbl_name}' still references it."
                    )

            if has_projects_table:
                cur.execute('DROP TABLE IF EXISTS "projects"')

            cur.execute("PRAGMA foreign_key_check")
            after_violations = cur.fetchall()
            proj_violations = [v for v in after_violations if v[2] == "projects"]
            if proj_violations:
                raise RuntimeError(
                    f"Foreign key violations still reference 'projects': {proj_violations[:5]}"
                )
            after_fk_counts = Counter((r[0], r[2]) for r in after_violations)
            new_fk_issues = {
                pair: count
                for pair, count in after_fk_counts.items()
                if count > before_fk_counts.get(pair, 0)
            }
            if new_fk_issues:
                raise RuntimeError(
                    f"Migration introduced new foreign key integrity issues: {new_fk_issues}"
                )

            cur.execute("COMMIT")
            logger.info(
                "Removed legacy Projects schema safely (rebuilt=%s, dropped_projects_table=%s).",
                tables_to_rebuild,
                has_projects_table,
            )
        except Exception:
            if raw_conn.in_transaction:
                cur.execute("ROLLBACK")
            raise
        finally:
            cur.execute("PRAGMA foreign_keys=ON")
            raw_conn.isolation_level = orig_isolation
    finally:
        raw_conn.close()


def init_db() -> None:
    from app.database import models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    _remove_legacy_projects_module()
    _ensure_usage_record_columns()
    _ensure_code_workspace_columns()
    _ensure_file_record_columns()
    _ensure_universal_engine_columns()
    _ensure_code_execution_columns()
    _ensure_message_columns()
