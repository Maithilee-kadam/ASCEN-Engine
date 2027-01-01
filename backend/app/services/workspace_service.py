import copy
import difflib
import hashlib
import io
import os
import re
import shutil
import stat
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import logger
from app.database.models import CodeWorkspace, WorkspaceConversation, WorkspaceFileVersion
from app.sandbox.universal_verifier import detect_project_profile
from app.services.project_intelligence import (
    build_api_map,
    build_import_graph,
    search_files_literal,
    slice_file_lines,
)
from app.services.workspace.constants import (
    ALLOWED_EXTENSIONLESS,
    ALLOWED_TEXT_EXTENSIONS,
    BLOCKED_EXTENSIONS,
    CONFIG_NAMES,
    ENTRY_POINT_NAMES,
    EXCLUDED_DIRS,
    EXT_LANGUAGE_MAP,
    LARGE_DIFF_BYTES_THRESHOLD,
    LARGE_DIFF_LINES_THRESHOLD,
    MAX_SINGLE_FILE_BYTES,
    MAX_TOTAL_WORKSPACE_BYTES,
    MAX_WORKSPACE_FILES,
    SECRET_FILE_RE,
    _SECRET_VALUE_PATTERNS,
)
from app.services.workspace.diffing import (
    check_exclusion_reason,
    classify_file_role,
    compute_diff_stats,
    compute_staged_diff_summary,
    detect_language,
    is_binary_bytes,
    make_unified_diff,
    redact_file_secrets,
    strip_common_root_prefix,
    utcnow_iso,
)
from app.services.workspace.fs_store import (
    get_files_dir as _fs_get_files_dir,
    get_workspace_root as _fs_get_workspace_root,
    is_reparse_or_symlink_safe,
    is_symlink_or_reparse_point,
    resolve_workspace_file as _fs_resolve_workspace_file,
    safe_lstat,
    safe_read_bytes,
    sanitize_log_path,
    sanitize_workspace_rel_path,
)
from app.services.workspace import chats as _chats
from app.services.workspace import indexing as _indexing
from app.services.workspace import ingestion as _ingestion
from app.services.workspace import staging as _staging


class WorkspaceService:
    """Secure, persistent workspace storage, project indexing, diffing, and versioning service."""

    def get_workspace_root(self, user_id: str, workspace_id: str) -> Path:
        return _fs_get_workspace_root(user_id, workspace_id)

    def get_files_dir(self, user_id: str, workspace_id: str) -> Path:
        return _fs_get_files_dir(user_id, workspace_id)

    def resolve_workspace_file(self, user_id: str, workspace_id: str, rel_path: str) -> tuple[str, Path]:
        return _fs_resolve_workspace_file(user_id, workspace_id, rel_path)

    def get_user_workspace(self, db: Session, user_id: str, workspace_id: str) -> CodeWorkspace:
        ws = (
            db.query(CodeWorkspace)
            .filter(CodeWorkspace.id == workspace_id, CodeWorkspace.user_id == user_id)
            .first()
        )
        if not ws:
            raise NotFoundError("Workspace not found.")
        return ws

    def get_conversation_workspace(
        self, db: Session, user_id: str, conversation_id: str
    ) -> Optional[CodeWorkspace]:
        return (
            db.query(CodeWorkspace)
            .filter(
                CodeWorkspace.user_id == user_id,
                CodeWorkspace.conversation_id == conversation_id,
            )
            .order_by(CodeWorkspace.updated_at.desc())
            .first()
        )

    @staticmethod
    def _is_reparse_or_symlink(path: Path) -> bool:
        """Returns True for symlinks, NTFS reparse points (incl. WSL/Docker LX symlinks), or un-lstat-able paths."""
        return is_reparse_or_symlink_safe(path)

    def read_all_files(self, ws: CodeWorkspace) -> dict[str, str]:
        files_dir = self.get_files_dir(ws.user_id, ws.id)
        if not files_dir.exists():
            return {}
        try:
            root_resolved = files_dir.resolve()
        except OSError as exc:
            logger.warning(
                "Could not resolve workspace files directory "
                f"[ws={ws.id[:8]}]: {type(exc).__name__} "
                f"({getattr(exc, 'winerror', None) or getattr(exc, 'errno', None) or 'n/a'})"
            )
            return {}
        out: dict[str, str] = {}
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        for root, dirs, filenames in os.walk(files_dir, topdown=True, followlinks=False):
            root_path = Path(root)
            safe_dirs: list[str] = []
            for d in sorted(dirs):
                if d.lower() in EXCLUDED_DIRS:
                    continue
                dp = root_path / d
                if self._is_reparse_or_symlink(dp):
                    continue
                try:
                    dp.resolve().relative_to(root_resolved)
                except (OSError, ValueError) as exc:
                    logger.warning(
                        "Skipped inaccessible workspace directory "
                        f"[ws={ws.id[:8]} path={sanitize_log_path(dp, files_dir)}]: "
                        f"{type(exc).__name__} ({getattr(exc, 'winerror', None) or getattr(exc, 'errno', None) or 'n/a'})"
                    )
                    continue
                safe_dirs.append(d)
            dirs[:] = safe_dirs

            for fname in sorted(filenames):
                fpath = root_path / fname
                try:
                    st = safe_lstat(fpath)
                except OSError as exc:
                    logger.warning(
                        "Skipped unreadable workspace entry "
                        f"[ws={ws.id[:8]} path={sanitize_log_path(fpath, files_dir)}]: "
                        f"{type(exc).__name__} ({getattr(exc, 'winerror', None) or getattr(exc, 'errno', None) or 'n/a'})"
                    )
                    continue
                if (
                    stat.S_ISLNK(st.st_mode)
                    or not stat.S_ISREG(st.st_mode)
                    or (getattr(st, "st_file_attributes", 0) & reparse_flag)
                ):
                    continue
                try:
                    resolved = fpath.resolve()
                    resolved.relative_to(root_resolved)
                    rel = fpath.relative_to(files_dir).as_posix()
                except (OSError, ValueError) as exc:
                    logger.warning(
                        "Skipped unsafe/unresolvable workspace file "
                        f"[ws={ws.id[:8]} path={sanitize_log_path(fpath, files_dir)}]: "
                        f"{type(exc).__name__}"
                    )
                    continue
                if SECRET_FILE_RE.search(rel):
                    continue
                try:
                    raw = safe_read_bytes(resolved)
                    if b"\x00" in raw[:1024]:
                        continue
                    out[rel] = raw.decode("utf-8", errors="replace")
                except OSError as exc:
                    logger.warning(
                        "Failed reading workspace file "
                        f"[ws={ws.id[:8]} path={sanitize_log_path(fpath, files_dir)}]: "
                        f"{type(exc).__name__} ({getattr(exc, 'winerror', None) or getattr(exc, 'errno', None) or 'n/a'})"
                    )
                    continue
                except Exception as exc:
                    logger.warning(
                        "Failed decoding workspace file "
                        f"[ws={ws.id[:8]} path={sanitize_log_path(fpath, files_dir)}]: "
                        f"{type(exc).__name__}"
                    )
                    continue
        return dict(sorted(out.items()))

    def read_files_for_detection(
        self,
        ws: CodeWorkspace,
        *,
        max_files: int = 2000,
        max_file_bytes: int = 512 * 1024,
        max_depth: int = 12,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        """Safely scans workspace files for Layer 1 detection without executing code or reading secrets."""
        from app.services.project_detectors import (
            IGNORED_DIRS,
            is_ignored_path,
            is_secret_path,
        )

        files_dir = self.get_files_dir(ws.user_id, ws.id)
        meta: dict[str, Any] = {
            "skipped_secrets": [],
            "skipped_oversized": [],
            "skipped_symlinks": 0,
            "skipped_depth": 0,
            "skipped_binary": 0,
            "truncated_by_limit": False,
        }
        if not files_dir.exists():
            return {}, meta

        root_resolved = files_dir.resolve()
        out: dict[str, str] = {}
        for root, dirs, filenames in os.walk(files_dir, topdown=True, followlinks=False):
            root_path = Path(root)
            try:
                rel_dir = root_path.relative_to(files_dir)
                depth = len(rel_dir.parts)
            except ValueError:
                dirs[:] = []
                continue

            if depth >= max_depth:
                meta["skipped_depth"] += len(filenames)
                dirs[:] = []
                continue

            # Prune ignored and symlinked directories before descending
            safe_dirs: list[str] = []
            for d in sorted(dirs):
                if d.lower() in IGNORED_DIRS:
                    continue
                dp = root_path / d
                if self._is_reparse_or_symlink(dp):
                    meta["skipped_symlinks"] += 1
                    continue
                try:
                    dp.resolve().relative_to(root_resolved)
                except (OSError, ValueError):
                    meta["skipped_symlinks"] += 1
                    continue
                safe_dirs.append(d)
            dirs[:] = safe_dirs

            for fname in sorted(filenames):
                if len(out) >= max_files:
                    meta["truncated_by_limit"] = True
                    dirs[:] = []
                    break
                fpath = root_path / fname
                if self._is_reparse_or_symlink(fpath):
                    meta["skipped_symlinks"] += 1
                    continue
                try:
                    resolved = fpath.resolve()
                    resolved.relative_to(root_resolved)
                except (OSError, ValueError):
                    meta["skipped_symlinks"] += 1
                    continue

                rel = fpath.relative_to(files_dir).as_posix()
                if is_secret_path(rel):
                    meta["skipped_secrets"].append(rel)
                    continue
                if is_ignored_path(rel):
                    meta["skipped_binary"] += 1
                    continue
                try:
                    size = safe_lstat(fpath).st_size
                except OSError:
                    continue
                if size > max_file_bytes:
                    meta["skipped_oversized"].append(rel)
                    continue
                try:
                    raw = safe_read_bytes(fpath)
                    if b"\x00" in raw[:1024]:
                        meta["skipped_binary"] += 1
                        continue
                    out[rel] = raw.decode("utf-8", errors="replace")
                except Exception:
                    continue
        return out, meta

    def build_project_index(self, files: dict[str, str], name: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Builds structured file manifest + dynamic architecture profile without calling an LLM."""
        return _indexing.build_project_index(files, name)

    def _persist_ingested_files(
        self,
        db: Session,
        *,
        user_id: str,
        name: str,
        description: str,
        accepted: dict[str, str],
        excluded: list[dict[str, str]],
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        return _ingestion.persist_ingested_files(
            self,
            db,
            user_id=user_id,
            name=name,
            description=description,
            accepted=accepted,
            excluded=excluded,
            conversation_id=conversation_id,
        )

    def ingest_zip(
        self,
        db: Session,
        *,
        user_id: str,
        zip_bytes: bytes,
        filename: str,
        name: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        return _ingestion.ingest_zip(
            self,
            db,
            user_id=user_id,
            zip_bytes=zip_bytes,
            filename=filename,
            name=name,
            conversation_id=conversation_id,
        )

    def ingest_folder_entries(
        self,
        db: Session,
        *,
        user_id: str,
        entries: list[tuple[str, bytes]],
        name: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        return _ingestion.ingest_folder_entries(
            self,
            db,
            user_id=user_id,
            entries=entries,
            name=name,
            conversation_id=conversation_id,
        )

    def retrieve_relevant_files(
        self,
        ws: CodeWorkspace,
        instruction: str,
        *,
        active_file: Optional[str] = None,
        attached_paths: Optional[list[str]] = None,
        max_files: int = 10,
        max_total_chars: int = 26000,
    ) -> list[tuple[str, str]]:
        """Selects only the most relevant project files for the current request (secret-redacted)."""
        return _indexing.retrieve_relevant_files(
            self,
            ws,
            instruction,
            active_file=active_file,
            attached_paths=attached_paths,
            max_files=max_files,
            max_total_chars=max_total_chars,
        )

    def list_workspace_files(
        self,
        ws: CodeWorkspace,
        *,
        subdir: str = "",
        pattern: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Lists indexed workspace files only, safely filtered by subdir/pattern."""
        return _indexing.list_workspace_files(ws, subdir=subdir, pattern=pattern, limit=limit)

    def read_file_range(
        self,
        ws: CodeWorkspace,
        rel_path: str,
        *,
        start_line: int = 1,
        end_line: int = 200,
        max_chars: Optional[int] = None,
    ) -> dict[str, Any]:
        """Reads a line-numbered, secret-redacted slice of a workspace file (symlink-safe)."""
        return _indexing.read_file_range(
            self, ws, rel_path, start_line=start_line, end_line=end_line, max_chars=max_chars
        )

    def search_code(
        self,
        ws: CodeWorkspace,
        query: str,
        *,
        path_glob: str = "",
        max_matches: int = 40,
        max_chars: Optional[int] = None,
    ) -> dict[str, Any]:
        """Literal case-insensitive search across indexed workspace files with secret redaction."""
        return _indexing.search_code(
            self, ws, query, path_glob=path_glob, max_matches=max_matches, max_chars=max_chars
        )

    def get_related_files(self, ws: CodeWorkspace, rel_path: str) -> dict[str, Any]:
        """Returns resolved imports, reverse importers, missing local imports, and cycle peers."""
        return _indexing.get_related_files(self, ws, rel_path)

    def get_project_summary(self, ws: CodeWorkspace, *, max_tree_lines: int = 120) -> dict[str, Any]:
        """Returns a compact, refreshable summary of the workspace without dumping file contents."""
        return _indexing.get_project_summary(self, ws, max_tree_lines=max_tree_lines)

    def get_project_api_map(self, ws: CodeWorkspace) -> dict[str, Any]:
        """Returns the compact indexed API map (endpoints, models, services, React pages, links)."""
        return _indexing.get_project_api_map(ws)

    def build_project_tree(self, paths: list[str], max_lines: int = 160) -> str:
        """Builds a compact hierarchical ASCII tree from normalized relative file paths."""
        return _indexing.build_project_tree(paths, max_lines=max_lines)

    def build_chat_context(
        self,
        ws: CodeWorkspace,
        query: str,
        *,
        max_files: int = 14,
        max_total_chars: int = 36000,
    ) -> str:
        """Builds a secure, structured project context block for normal chat analysis."""
        return _indexing.build_chat_context(
            self, ws, query, max_files=max_files, max_total_chars=max_total_chars
        )

    def read_single_file(self, ws: CodeWorkspace, rel_path: str) -> dict[str, Any]:
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        staged_map = self._staged_edits_map(ws)
        staged_entry = staged_map.get(clean_rel)

        try:
            if is_symlink_or_reparse_point(target):
                raise ValidationError(f"Symlink access is denied for '{clean_rel}'.")
            file_exists = target.is_file()
        except FileNotFoundError:
            file_exists = False
        except OSError:
            raise ValidationError(f"File '{clean_rel}' could not be accessed.")

        if file_exists:
            content = target.read_text(encoding="utf-8", errors="replace")
        elif staged_entry and staged_entry.get("action") == "create":
            content = ""
        else:
            raise NotFoundError(f"File '{clean_rel}' not found in workspace.")

        raw_bytes = content.encode("utf-8")
        return {
            "path": clean_rel,
            "content": content,
            "language": detect_language(clean_rel),
            "size_bytes": len(raw_bytes),
            "file_hash": hashlib.sha256(raw_bytes).hexdigest()[:24],
            "staged_action": staged_entry.get("action") if staged_entry else None,
            "staged_content": staged_entry.get("updated_content") if staged_entry else None,
            "diff": staged_entry.get("diff") if staged_entry else None,
        }

    def _staged_edits_map(self, ws: CodeWorkspace) -> dict[str, dict[str, Any]]:
        return _staging.staged_edits_map(ws)

    def _reindex(self, db: Session, ws: CodeWorkspace) -> dict[str, str]:
        files = self.read_all_files(ws)
        profile, manifest = self.build_project_index(files, ws.name)
        ws.profile_json = profile
        ws.file_manifest_json = manifest
        ws.updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(ws)
        return files

    def write_manual_file(
        self,
        db: Session,
        ws: CodeWorkspace,
        rel_path: str,
        content: str,
        summary: str = "Manual edit",
        expected_hash: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        size_b = len((content or "").encode("utf-8"))
        reason = check_exclusion_reason(clean_rel, size_b)
        if reason:
            raise ValidationError(f"Cannot write '{clean_rel}': {reason}")

        previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
        if expected_hash and previous is not None:
            current_hash = hashlib.sha256(previous.encode("utf-8")).hexdigest()[:24]
            if current_hash != expected_hash:
                from app.core.exceptions import AscenException
                raise AscenException(
                    message=f"Conflict: '{clean_rel}' was modified since you opened it. Reload before saving.",
                    error_code="file_conflict",
                    status_code=409,
                )
        action = "update" if previous is not None else "create"
        change_id = uuid.uuid4().hex[:16]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_rel,
                action=action,
                previous_content=previous,
                new_content=content,
                summary=summary[:255],
            )
        )
        db.commit()
        self._reindex(db, ws)
        return self.read_single_file(ws, clean_rel)

    def add_files_to_workspace(
        self,
        db: Session,
        ws: CodeWorkspace,
        entries: list[tuple[str, bytes]],
        *,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Safely attaches additional files into an existing workspace without silent overwrites."""
        return _ingestion.add_files_to_workspace(self, db, ws, entries, overwrite=overwrite)

    def rename_file(self, db: Session, ws: CodeWorkspace, old_path: str, new_path: str) -> None:
        clean_old, src = self.resolve_workspace_file(ws.user_id, ws.id, old_path)
        clean_new, dst = self.resolve_workspace_file(ws.user_id, ws.id, new_path)
        if not src.exists() or not src.is_file():
            raise NotFoundError(f"File '{clean_old}' not found.")
        reason = check_exclusion_reason(clean_new, src.stat().st_size)
        if reason:
            raise ValidationError(f"Cannot rename to '{clean_new}': {reason}")
        if dst.exists():
            raise ValidationError(f"Target file '{clean_new}' already exists.")

        content = src.read_text(encoding="utf-8", errors="replace")
        change_id = uuid.uuid4().hex[:16]
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
        src.unlink()

        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_old,
                action="delete",
                previous_content=content,
                new_content=None,
                summary=f"Renamed to {clean_new}",
            )
        )
        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=change_id,
                file_path=clean_new,
                action="create",
                previous_content=None,
                new_content=content,
                summary=f"Renamed from {clean_old}",
            )
        )
        db.commit()
        self._reindex(db, ws)

    def delete_file(self, db: Session, ws: CodeWorkspace, rel_path: str, confirmed: bool) -> None:
        if not confirmed:
            raise ValidationError("Explicit approval is required to delete a file.")
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        if not target.exists() or not target.is_file():
            raise NotFoundError(f"File '{clean_rel}' not found.")
        previous = target.read_text(encoding="utf-8", errors="replace")
        target.unlink()
        db.add(
            WorkspaceFileVersion(
                workspace_id=ws.id,
                user_id=ws.user_id,
                change_id=uuid.uuid4().hex[:16],
                file_path=clean_rel,
                action="delete",
                previous_content=previous,
                new_content=None,
                summary="Deleted by user",
            )
        )
        db.commit()
        self._reindex(db, ws)

    def apply_staged_changes(
        self,
        db: Session,
        ws: CodeWorkspace,
        *,
        approved_deletions: Optional[list[str]] = None,
    ) -> tuple[list[str], list[str]]:
        return _staging.apply_staged_changes(
            self, db, ws, approved_deletions=approved_deletions
        )

    def reject_staged_changes(self, db: Session, ws: CodeWorkspace) -> None:
        _staging.reject_staged_changes(self, db, ws)

    def apply_single_staged_file(
        self,
        db: Session,
        ws: CodeWorkspace,
        *,
        rel_path: str,
        approved_deletion: bool = False,
        expected_base_hash: Optional[str] = None,
    ) -> str:
        """Applies one staged file change and keeps remaining staged edits pending."""
        return _staging.apply_single_staged_file(
            self,
            db,
            ws,
            rel_path=rel_path,
            approved_deletion=approved_deletion,
            expected_base_hash=expected_base_hash,
        )

    def reject_single_staged_file(
        self,
        db: Session,
        ws: CodeWorkspace,
        *,
        rel_path: str,
    ) -> str:
        """Discards one staged file change without touching the original file on disk."""
        return _staging.reject_single_staged_file(self, db, ws, rel_path=rel_path)

    def undo_last_change(self, db: Session, ws: CodeWorkspace) -> list[str]:
        return _staging.undo_last_change(self, db, ws)

    def export_zip(self, ws: CodeWorkspace) -> tuple[str, bytes]:
        return _ingestion.export_zip(self, ws)

    def delete_workspace(self, db: Session, ws: CodeWorkspace) -> None:
        ws_root = self.get_workspace_root(ws.user_id, ws.id)
        db.delete(ws)
        db.commit()
        if ws_root.exists():
            shutil.rmtree(ws_root, ignore_errors=True)

    def serialize_summary(self, ws: CodeWorkspace) -> dict[str, Any]:
        profile = ws.profile_json or {}
        staged = ws.staged_changes_json or {}
        return {
            "id": ws.id,
            "name": ws.name,
            "description": ws.description,
            "conversation_id": ws.conversation_id,
            "file_count": len(ws.file_manifest_json or []),
            "excluded_count": len(ws.excluded_files_json or []),
            "has_staged_changes": staged.get("status") == "pending",
            "architecture": profile.get("architecture", "general"),
            "languages": profile.get("languages", []),
            "created_at": ws.created_at,
            "updated_at": ws.updated_at,
        }

    def _initial_greeting_message(self, ws: CodeWorkspace) -> dict[str, Any]:
        return _chats.initial_greeting_message(ws)

    def _auto_chat_title(self, messages: list[dict[str, Any]], fallback: str = "New Chat") -> str:
        return _chats.auto_chat_title(messages, fallback=fallback)

    def ensure_active_chat(self, db: Session, ws: CodeWorkspace) -> WorkspaceConversation:
        return _chats.ensure_active_chat(self, db, ws)

    def sync_active_chat(
        self,
        db: Session,
        ws: CodeWorkspace,
        *,
        chat_id: Optional[str] = None,
        messages: Optional[list[dict[str, Any]]] = None,
        staged_changes: Optional[dict[str, Any]] = None,
        update_staged: bool = False,
        last_task_id: Optional[str] = None,
        commit: bool = True,
    ) -> WorkspaceConversation:
        return _chats.sync_active_chat(
            self,
            db,
            ws,
            chat_id=chat_id,
            messages=messages,
            staged_changes=staged_changes,
            update_staged=update_staged,
            last_task_id=last_task_id,
            commit=commit,
        )

    def serialize_chat_summary(self, chat: WorkspaceConversation) -> dict[str, Any]:
        return _chats.serialize_chat_summary(chat)

    def list_workspace_chats(
        self, db: Session, ws: CodeWorkspace, query: Optional[str] = None
    ) -> list[WorkspaceConversation]:
        return _chats.list_workspace_chats(self, db, ws, query=query)

    def get_workspace_chat(
        self, db: Session, ws: CodeWorkspace, chat_id: str
    ) -> WorkspaceConversation:
        return _chats.get_workspace_chat(db, ws, chat_id)

    def create_workspace_chat(
        self, db: Session, ws: CodeWorkspace, *, title: Optional[str] = None
    ) -> WorkspaceConversation:
        return _chats.create_workspace_chat(self, db, ws, title=title)

    def activate_workspace_chat(
        self, db: Session, ws: CodeWorkspace, chat_id: str
    ) -> WorkspaceConversation:
        return _chats.activate_workspace_chat(self, db, ws, chat_id)

    def rename_workspace_chat(
        self, db: Session, ws: CodeWorkspace, chat_id: str, title: str
    ) -> WorkspaceConversation:
        return _chats.rename_workspace_chat(self, db, ws, chat_id, title)

    def delete_workspace_chat(
        self, db: Session, ws: CodeWorkspace, chat_id: str
    ) -> None:
        _chats.delete_workspace_chat(self, db, ws, chat_id)

    def serialize_detail(self, db: Session, ws: CodeWorkspace) -> dict[str, Any]:
        self.ensure_active_chat(db, ws)
        staged_map = self._staged_edits_map(ws)
        files_out: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        for entry in ws.file_manifest_json or []:
            p = entry["path"]
            seen_paths.add(p)
            st = staged_map.get(p)
            files_out.append({**entry, "staged_action": st.get("action") if st else None})
        for p, st in staged_map.items():
            if p not in seen_paths and st.get("action") == "create":
                files_out.append(
                    {
                        "path": p,
                        "size_bytes": len((st.get("updated_content") or "").encode("utf-8")),
                        "language": detect_language(p),
                        "role": classify_file_role(p),
                        "hash": "",
                        "has_redacted_secrets": False,
                        "staged_action": "create",
                    }
                )
        files_out.sort(key=lambda x: x["path"])

        recent_versions = (
            db.query(WorkspaceFileVersion)
            .filter(WorkspaceFileVersion.workspace_id == ws.id, WorkspaceFileVersion.user_id == ws.user_id)
            .order_by(WorkspaceFileVersion.created_at.desc())
            .limit(40)
            .all()
        )
        return {
            "id": ws.id,
            "name": ws.name,
            "description": ws.description,
            "conversation_id": ws.conversation_id,
            "active_chat_id": ws.active_chat_id,
            "profile": ws.profile_json or {},
            "files": files_out,
            "excluded_files": ws.excluded_files_json or [],
            "staged_changes": ws.staged_changes_json,
            "last_verification": ws.last_verification_json,
            "conversation_history": ws.conversation_history_json or [],
            "versions": [
                {
                    "id": v.id,
                    "change_id": v.change_id,
                    "file_path": v.file_path,
                    "action": v.action,
                    "summary": v.summary,
                    "created_at": v.created_at.isoformat(),
                }
                for v in recent_versions
            ],
            "can_undo": len(recent_versions) > 0,
            "diff_stats": compute_staged_diff_summary(ws.staged_changes_json),
            "created_at": ws.created_at,
            "updated_at": ws.updated_at,
        }

    def get_workspace_git_status(self, ws: CodeWorkspace) -> dict[str, Any]:
        """Strictly read-only Git status inspector for a workspace (never commits, adds, or pushes)."""
        return _indexing.get_workspace_git_status(self, ws)


workspace_service = WorkspaceService()
