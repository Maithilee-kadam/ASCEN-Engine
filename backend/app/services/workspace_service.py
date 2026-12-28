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
        profile_obj = detect_project_profile(files, project_name=name)
        profile = profile_obj.to_dict()

        manifest: list[dict[str, Any]] = []
        entry_points: list[str] = []
        db_hints: list[str] = []
        import_links: dict[str, list[str]] = {}
        secret_flagged_files: list[str] = []

        py_import_re = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))", re.MULTILINE)
        js_import_re = re.compile(r"""(?:import\s+[\s\S]*?from\s+|require\s*\(\s*)["'](\.[^"']+)["']""")

        for rel_path in sorted(files.keys()):
            content = files[rel_path]
            role = classify_file_role(rel_path)
            lang = detect_language(rel_path)
            size_b = len(content.encode("utf-8"))
            sha = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
            _, secret_hits = redact_file_secrets(content)
            if secret_hits > 0:
                secret_flagged_files.append(rel_path)
            if role == "entry":
                entry_points.append(rel_path)
            if role == "data" or any(k in content.lower() for k in ("sqlalchemy", "sqlite", "postgres", "mongodb", "jdbc", "prisma", "mongoose")):
                if len(db_hints) < 12:
                    db_hints.append(rel_path)

            refs: list[str] = []
            if lang == "python":
                for m in py_import_re.finditer(content[:8000]):
                    mod = m.group(1) or m.group(2)
                    if mod:
                        refs.append(mod)
            elif lang in ("javascript", "typescript"):
                for m in js_import_re.finditer(content[:8000]):
                    refs.append(m.group(1))
            if refs:
                import_links[rel_path] = sorted(set(refs))[:15]

            manifest.append(
                {
                    "path": rel_path,
                    "size_bytes": size_b,
                    "language": lang,
                    "role": role,
                    "hash": sha,
                    "has_redacted_secrets": secret_hits > 0,
                }
            )

        summary_parts = [f"Detected {profile['architecture'].replace('_', ' ')} project with {len(files)} indexed file(s)."]
        if profile["languages"]:
            summary_parts.append(f"Languages: {', '.join(profile['languages'])}.")
        if profile["frontend_frameworks"]:
            summary_parts.append(f"Frontend: {', '.join(profile['frontend_frameworks'])}.")
        if profile["backend_frameworks"]:
            summary_parts.append(f"Backend: {', '.join(profile['backend_frameworks'])}.")
        if profile["databases"]:
            summary_parts.append(f"Databases: {', '.join(profile['databases'])}.")
        if entry_points:
            summary_parts.append(f"Entry points: {', '.join(entry_points[:6])}.")

        import_graph = build_import_graph(files)
        api_map = build_api_map(files)

        profile["entry_points"] = entry_points[:12]
        profile["database_files"] = db_hints
        profile["secret_flagged_files"] = secret_flagged_files
        profile["import_map_sample"] = dict(list(import_links.items())[:25])
        profile["import_graph"] = import_graph
        profile["api_map"] = api_map
        profile["dependency_files"] = [
            p for p in sorted(files.keys()) if Path(p).name.lower() in CONFIG_NAMES
        ][:30]
        if api_map["endpoints"]:
            summary_parts.append(f"API endpoints: {len(api_map['endpoints'])}.")
        if api_map["database_models"]:
            summary_parts.append(f"DB models: {len(api_map['database_models'])}.")
        if import_graph["circular_imports"]:
            summary_parts.append(f"Circular imports detected: {len(import_graph['circular_imports'])}.")
        profile["summary"] = " ".join(summary_parts)
        return profile, manifest

    def _persist_ingested_files(
        self,
        db: Session,
        *,
        user_id: str,
        name: str,
        description: str,
        accepted: dict[str, str],
        excluded: list[dict[str, str]],
        project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        if not accepted:
            raise ValidationError(
                "No safe text/source files were found to import. Check excluded files for details."
            )
        clean_name = (name or "Uploaded Project").strip()[:160] or "Uploaded Project"
        ws = CodeWorkspace(
            user_id=user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            name=clean_name,
            description=(description or "").strip(),
            excluded_files_json=excluded[:200],
            conversation_history_json=[],
        )
        db.add(ws)
        db.commit()
        db.refresh(ws)

        files_dir = self.get_files_dir(user_id, ws.id)
        files_dir.mkdir(parents=True, exist_ok=True)
        for rel, content in accepted.items():
            _, target = self.resolve_workspace_file(user_id, ws.id, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        profile, manifest = self.build_project_index(accepted, clean_name)
        ws.profile_json = profile
        ws.file_manifest_json = manifest
        ws.conversation_history_json = [
            {
                "role": "assistant",
                "content": (
                    f"Workspace ready. {profile['summary']} "
                    f"({len(excluded)} item(s) excluded by security/size rules). "
                    "Tell me what feature to add, bug to fix, or refactor you'd like."
                ),
                "changed_files": [],
                "status": "ready",
                "ts": utcnow_iso(),
            }
        ]
        db.commit()
        db.refresh(ws)
        self.ensure_active_chat(db, ws)
        return ws

    def ingest_zip(
        self,
        db: Session,
        *,
        user_id: str,
        zip_bytes: bytes,
        filename: str,
        name: Optional[str] = None,
        project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        if not zip_bytes:
            raise ValidationError("Uploaded ZIP file is empty.")
        if len(zip_bytes) > 50 * 1024 * 1024:
            raise ValidationError("ZIP archive exceeds maximum allowed upload size (50 MB).")
        try:
            zf_obj = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
        except zipfile.BadZipFile:
            raise ValidationError("Uploaded file is not a valid ZIP archive.")

        accepted: dict[str, str] = {}
        excluded: list[dict[str, str]] = []
        total_bytes = 0

        with zf_obj as zf:
            infos = zf.infolist()
            raw_names = [i.filename.replace("\\", "/") for i in infos if not i.is_dir()]
            prefix = strip_common_root_prefix(raw_names)

            for info in infos:
                if info.is_dir():
                    continue
                raw_name = info.filename.replace("\\", "/")
                unix_mode = info.external_attr >> 16
                if unix_mode and stat.S_ISLNK(unix_mode):
                    excluded.append({"path": raw_name[:200], "reason": "Symlink entry blocked for security"})
                    continue

                rel = raw_name[len(prefix):] if (prefix and raw_name.startswith(prefix)) else raw_name
                try:
                    clean_rel = sanitize_workspace_rel_path(rel)
                except ValidationError as exc:
                    excluded.append({"path": raw_name[:200], "reason": exc.message})
                    continue

                reason = check_exclusion_reason(clean_rel, info.file_size)
                if reason:
                    excluded.append({"path": clean_rel, "reason": reason})
                    continue
                if len(accepted) >= MAX_WORKSPACE_FILES:
                    excluded.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
                    continue
                if total_bytes + info.file_size > MAX_TOTAL_WORKSPACE_BYTES:
                    excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                    continue

                try:
                    data = zf.read(info.filename)
                except Exception:
                    excluded.append({"path": clean_rel, "reason": "Failed to read archive entry"})
                    continue
                if len(data) > MAX_SINGLE_FILE_BYTES:
                    excluded.append({"path": clean_rel, "reason": "Actual extracted file exceeds 1 MB limit"})
                    continue
                if total_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
                    excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                    continue
                if is_binary_bytes(data):
                    excluded.append({"path": clean_rel, "reason": "Binary file content detected"})
                    continue

                total_bytes += len(data)
                accepted[clean_rel] = data.decode("utf-8", errors="replace")

        inferred = name or (prefix.rstrip("/") if prefix else Path(filename or "project.zip").stem)
        return self._persist_ingested_files(
            db,
            user_id=user_id,
            name=inferred,
            description=f"Imported from ZIP archive ({filename})",
            accepted=accepted,
            excluded=excluded,
            project_id=project_id,
            conversation_id=conversation_id,
        )

    def ingest_folder_entries(
        self,
        db: Session,
        *,
        user_id: str,
        entries: list[tuple[str, bytes]],
        name: Optional[str] = None,
        project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> CodeWorkspace:
        if not entries:
            raise ValidationError("No files were provided in folder upload.")
        raw_paths = [p.replace("\\", "/") for p, _ in entries]
        prefix = strip_common_root_prefix(raw_paths)

        accepted: dict[str, str] = {}
        excluded: list[dict[str, str]] = []
        total_bytes = 0

        for raw_path, data in entries:
            norm = raw_path.replace("\\", "/")
            rel = norm[len(prefix):] if (prefix and norm.startswith(prefix)) else norm
            try:
                clean_rel = sanitize_workspace_rel_path(rel)
            except ValidationError as exc:
                excluded.append({"path": norm[:200], "reason": exc.message})
                continue
            reason = check_exclusion_reason(clean_rel, len(data))
            if reason:
                excluded.append({"path": clean_rel, "reason": reason})
                continue
            if len(accepted) >= MAX_WORKSPACE_FILES:
                excluded.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
                continue
            if total_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
                excluded.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                continue
            if is_binary_bytes(data):
                excluded.append({"path": clean_rel, "reason": "Binary file content detected"})
                continue
            total_bytes += len(data)
            accepted[clean_rel] = data.decode("utf-8", errors="replace")

        inferred = name or (prefix.rstrip("/") if prefix else "Uploaded Folder")
        return self._persist_ingested_files(
            db,
            user_id=user_id,
            name=inferred,
            description="Imported from project folder",
            accepted=accepted,
            excluded=excluded,
            project_id=project_id,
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
        all_files = self.read_all_files(ws)
        if not all_files:
            return []

        stopwords = {
            "the", "and", "for", "with", "that", "this", "add", "make", "please",
            "update", "change", "file", "files", "from", "into", "what", "does",
            "how", "where", "which", "explain", "describe", "folder", "project",
            "codebase", "repo", "repository", "about", "show", "tell", "list",
            "overview", "structure", "architecture", "implementation", "find",
            "trace", "check", "give", "using", "based", "all", "are", "can",
            "you", "its", "have", "has", "used", "work", "works", "bugs",
        }
        tokens = {
            t for t in re.findall(r"[a-zA-Z0-9_]{3,}", (instruction or "").lower())
            if t not in stopwords
        }
        pinned: set[str] = set()
        if active_file:
            try:
                p = sanitize_workspace_rel_path(active_file)
                if p in all_files:
                    pinned.add(p)
            except ValidationError:
                pass
        for ap in attached_paths or []:
            try:
                p = sanitize_workspace_rel_path(ap)
                if p in all_files:
                    pinned.add(p)
            except ValidationError:
                pass

        scored: list[tuple[int, str]] = []
        for rel, content in all_files.items():
            score = 0
            rel_low = rel.lower()
            role = classify_file_role(rel)
            if rel in pinned:
                score += 100
            if Path(rel_low).name == "readme.md":
                score += 22
            if role == "config":
                score += 18
            elif role == "entry":
                score += 16
            elif role in ("api", "data"):
                score += 10
            elif role in ("frontend", "service"):
                score += 7
            elif role == "doc":
                score += 5
            low_body = content[:8000].lower()
            for tok in tokens:
                if tok in rel_low:
                    score += 20
                if tok in low_body:
                    score += 6
            if score > 0 or len(all_files) <= max_files:
                scored.append((score, rel))

        scored.sort(key=lambda item: (-item[0], item[1]))

        # Expand top candidates with 1-hop import-graph neighbors so related files travel together
        import_graph = (ws.profile_json or {}).get("import_graph") or {}
        imports_map = import_graph.get("imports") or {}
        imported_by_map = import_graph.get("imported_by") or {}
        neighbor_boost: set[str] = set()
        seed_paths = list(pinned) + [rel for _, rel in scored[:3]]
        for sp in seed_paths:
            for nb in imports_map.get(sp, ()):
                if nb in all_files:
                    neighbor_boost.add(nb)
            for nb in imported_by_map.get(sp, ()):
                if nb in all_files:
                    neighbor_boost.add(nb)

        if neighbor_boost:
            boosted: list[tuple[int, str]] = []
            for score, rel in scored:
                boosted.append((score + (12 if rel in neighbor_boost else 0), rel))
            boosted.sort(key=lambda item: (-item[0], item[1]))
            scored = boosted

        selected: list[tuple[str, str]] = []
        used_chars = 0
        for _, rel in scored:
            if len(selected) >= max_files:
                break
            redacted, _ = redact_file_secrets(all_files[rel])
            # Trim single oversized file sensibly so multiple files fit in context
            snippet = redacted[:8000]
            if selected and used_chars + len(snippet) > max_total_chars:
                continue
            selected.append((rel, snippet))
            used_chars += len(snippet)
        return selected

    def list_workspace_files(
        self,
        ws: CodeWorkspace,
        *,
        subdir: str = "",
        pattern: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Lists indexed workspace files only, safely filtered by subdir/pattern."""
        import fnmatch

        sub_clean = ""
        if subdir and subdir.strip() not in (".", "/", "./"):
            sub_clean = sanitize_workspace_rel_path(subdir.strip()).rstrip("/") + "/"
        pat_clean = (pattern or "").strip().lower()
        out: list[dict[str, Any]] = []
        for entry in ws.file_manifest_json or []:
            rel = entry.get("path", "")
            if sub_clean and not rel.startswith(sub_clean):
                continue
            if pat_clean and not (
                fnmatch.fnmatch(rel.lower(), pat_clean) or pat_clean in rel.lower()
            ):
                continue
            out.append(
                {
                    "path": rel,
                    "language": entry.get("language", "plaintext"),
                    "role": entry.get("role", "source"),
                    "size_bytes": entry.get("size_bytes", 0),
                }
            )
            if len(out) >= max(1, min(int(limit), 400)):
                break
        return out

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
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        reason = check_exclusion_reason(clean_rel, 0)
        if reason:
            raise ValidationError(f"Access denied for '{clean_rel}': {reason}")
        if self._is_reparse_or_symlink(target):
            raise NotFoundError(f"File '{clean_rel}' not found in workspace.")
        try:
            if not target.exists() or not target.is_file():
                raise NotFoundError(f"File '{clean_rel}' not found in workspace.")
            raw = target.read_text(encoding="utf-8", errors="replace")
        except NotFoundError:
            raise
        except OSError:
            raise ValidationError(f"File '{clean_rel}' could not be accessed.")
        redacted, hits = redact_file_secrets(raw)
        char_cap = int(max_chars if max_chars is not None else get_settings().AGENT_MAX_TOOL_OUTPUT_CHARS)
        sliced = slice_file_lines(redacted, start_line=start_line, end_line=end_line, max_chars=char_cap)
        return {
            "path": clean_rel,
            "language": detect_language(clean_rel),
            "secrets_redacted": hits,
            **sliced,
        }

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
        files = self.read_all_files(ws)
        matches = search_files_literal(
            files,
            query,
            path_glob=path_glob,
            max_matches=max(1, min(int(max_matches), 80)),
            redactor=redact_file_secrets,
        )
        char_cap = int(max_chars if max_chars is not None else get_settings().AGENT_MAX_TOOL_OUTPUT_CHARS)
        kept: list[dict[str, Any]] = []
        used = 0
        truncated = False
        for m in matches:
            est = len(m["path"]) + len(m["snippet"]) + 24
            if kept and used + est > char_cap:
                truncated = True
                break
            kept.append(m)
            used += est
        return {"query": query, "count": len(kept), "truncated": truncated, "matches": kept}

    def get_related_files(self, ws: CodeWorkspace, rel_path: str) -> dict[str, Any]:
        """Returns resolved imports, reverse importers, missing local imports, and cycle peers."""
        clean_rel, _ = self.resolve_workspace_file(ws.user_id, ws.id, rel_path)
        graph = (ws.profile_json or {}).get("import_graph") or {}
        imports = list((graph.get("imports") or {}).get(clean_rel) or [])
        imported_by = list((graph.get("imported_by") or {}).get(clean_rel) or [])
        missing = list((graph.get("missing_imports") or {}).get(clean_rel) or [])
        cycles = [c for c in (graph.get("circular_imports") or []) if clean_rel in c]
        return {
            "path": clean_rel,
            "imports": imports,
            "imported_by": imported_by,
            "missing_imports": missing,
            "circular_imports": cycles,
        }

    def get_project_summary(self, ws: CodeWorkspace, *, max_tree_lines: int = 120) -> dict[str, Any]:
        """Returns a compact, refreshable summary of the workspace without dumping file contents."""
        profile = ws.profile_json or {}
        manifest_paths = [m["path"] for m in (ws.file_manifest_json or [])]
        graph = profile.get("import_graph") or {}
        api_map = profile.get("api_map") or {}
        return {
            "name": ws.name,
            "architecture": profile.get("architecture", "general"),
            "summary": profile.get("summary", ""),
            "file_count": len(manifest_paths),
            "excluded_count": len(ws.excluded_files_json or []),
            "languages": profile.get("languages", []),
            "frontend_frameworks": profile.get("frontend_frameworks", []),
            "backend_frameworks": profile.get("backend_frameworks", []),
            "build_systems": profile.get("build_systems", []),
            "databases": profile.get("databases", []),
            "entry_points": profile.get("entry_points", []),
            "dependency_files": profile.get("dependency_files", []),
            "database_files": profile.get("database_files", []),
            "api_endpoint_count": len(api_map.get("endpoints") or []),
            "db_model_count": len(api_map.get("database_models") or []),
            "react_component_count": len(api_map.get("react_components") or []),
            "link_count": len(api_map.get("links") or []),
            "circular_import_count": len(graph.get("circular_imports") or []),
            "missing_import_file_count": len(graph.get("missing_imports") or {}),
            "tree": self.build_project_tree(manifest_paths, max_lines=max_tree_lines),
        }

    def get_project_api_map(self, ws: CodeWorkspace) -> dict[str, Any]:
        """Returns the compact indexed API map (endpoints, models, services, React pages, links)."""
        profile = ws.profile_json or {}
        return dict(profile.get("api_map") or {
            "endpoints": [],
            "frontend_calls": [],
            "react_components": [],
            "database_models": [],
            "services": [],
            "links": [],
        })

    def build_project_tree(self, paths: list[str], max_lines: int = 160) -> str:
        """Builds a compact hierarchical ASCII tree from normalized relative file paths."""
        clean_paths = sorted(p.replace("\\", "/").strip("/") for p in paths if p and p.strip())
        if not clean_paths:
            return "(empty project)"

        tree: dict[str, Any] = {}
        for p in clean_paths:
            node = tree
            for part in p.split("/"):
                node = node.setdefault(part, {})

        lines: list[str] = []

        def _render(node: dict[str, Any], prefix: str = "") -> None:
            entries = sorted(node.items(), key=lambda kv: (0 if kv[1] else 1, kv[0].lower()))
            for idx, (name, children) in enumerate(entries):
                if len(lines) >= max_lines:
                    return
                is_last = idx == len(entries) - 1
                connector = "└── " if is_last else "├── "
                suffix = "/" if children else ""
                lines.append(f"{prefix}{connector}{name}{suffix}")
                if children:
                    _render(children, prefix + ("    " if is_last else "│   "))

        _render(tree)
        if len(lines) >= max_lines and len(clean_paths) > max_lines:
            lines.append(f"... ({len(clean_paths)} total indexed files)")
        return "\n".join(lines)

    def build_chat_context(
        self,
        ws: CodeWorkspace,
        query: str,
        *,
        max_files: int = 14,
        max_total_chars: int = 36000,
    ) -> str:
        """Builds a secure, structured project context block for normal chat analysis.

        Includes architecture summary, hierarchical project tree, and secret-redacted
        file contents wrapped in <UNTRUSTED_PROJECT_FILE> tags.
        """
        profile = ws.profile_json or {}
        manifest_paths = [m["path"] for m in (ws.file_manifest_json or [])]
        tree_str = self.build_project_tree(manifest_paths)
        relevant = self.retrieve_relevant_files(
            ws,
            query,
            max_files=max_files,
            max_total_chars=max_total_chars,
        )
        excluded_count = len(ws.excluded_files_json or [])

        parts: list[str] = [
            f"ATTACHED PROJECT: {ws.name} (workspace_id: {ws.id})",
            f"ARCHITECTURE SUMMARY: {profile.get('summary', 'General project')}",
        ]
        if profile.get("languages"):
            parts.append(f"LANGUAGES: {', '.join(profile['languages'])}")
        if profile.get("frontend_frameworks"):
            parts.append(f"FRONTEND: {', '.join(profile['frontend_frameworks'])}")
        if profile.get("backend_frameworks"):
            parts.append(f"BACKEND: {', '.join(profile['backend_frameworks'])}")
        if profile.get("databases"):
            parts.append(f"DATABASES: {', '.join(profile['databases'])}")
        if profile.get("entry_points"):
            parts.append(f"ENTRY POINTS: {', '.join(profile['entry_points'][:10])}")
        if excluded_count:
            parts.append(
                f"EXCLUDED FILES (security/size rules such as .env, secrets, binaries): {excluded_count}"
            )

        parts.append(f"PROJECT TREE ({len(manifest_paths)} indexed files):\n{tree_str}")

        if relevant:
            file_blocks = [
                f'<UNTRUSTED_PROJECT_FILE path="{p}">\n{content}\n</UNTRUSTED_PROJECT_FILE>'
                for p, content in relevant
            ]
            parts.append(
                f"RELEVANT FILE CONTENTS ({len(relevant)} of {len(manifest_paths)} files included, read-only, secret-redacted):\n"
                + "\n\n".join(file_blocks)
            )
            if len(relevant) < len(manifest_paths):
                parts.append(
                    f"NOTE: Showing the {len(relevant)} most relevant files out of {len(manifest_paths)} indexed files "
                    "due to context budget. Ask about specific files or folders to inspect them directly."
                )
        return "\n".join(parts)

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
        staged = ws.staged_changes_json or {}
        if staged.get("status") != "pending":
            return {}
        return {e["path"]: e for e in (staged.get("edits") or []) if "path" in e}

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
        if not entries:
            raise ValidationError("No files were provided to add.")
        existing_count = len(ws.file_manifest_json or [])
        existing_bytes = sum(int(m.get("size_bytes") or 0) for m in (ws.file_manifest_json or []))
        added: list[str] = []
        skipped: list[dict[str, str]] = []
        change_id = uuid.uuid4().hex[:16]

        for raw_path, data in entries:
            norm = (raw_path or "").replace("\\", "/")
            try:
                clean_rel = sanitize_workspace_rel_path(norm)
            except ValidationError as exc:
                skipped.append({"path": norm[:200], "reason": exc.message})
                continue
            reason = check_exclusion_reason(clean_rel, len(data))
            if reason:
                skipped.append({"path": clean_rel, "reason": reason})
                continue
            if is_binary_bytes(data):
                skipped.append({"path": clean_rel, "reason": "Binary file content detected"})
                continue
            _, target = self.resolve_workspace_file(ws.user_id, ws.id, clean_rel)
            if target.exists() and not overwrite:
                skipped.append({"path": clean_rel, "reason": "File already exists (overwrite not approved)"})
                continue
            if not target.exists() and existing_count + len(added) >= MAX_WORKSPACE_FILES:
                skipped.append({"path": clean_rel, "reason": f"Exceeded maximum {MAX_WORKSPACE_FILES} files limit"})
                continue
            if existing_bytes + len(data) > MAX_TOTAL_WORKSPACE_BYTES:
                skipped.append({"path": clean_rel, "reason": "Exceeded total workspace size limit (15 MB)"})
                continue

            previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
            text = data.decode("utf-8", errors="replace")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            existing_bytes += len(data)
            added.append(clean_rel)
            db.add(
                WorkspaceFileVersion(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    change_id=change_id,
                    file_path=clean_rel,
                    action="update" if previous is not None else "create",
                    previous_content=previous,
                    new_content=text,
                    summary="Uploaded additional file",
                )
            )

        db.commit()
        if added:
            self._reindex(db, ws)
        return {"added": added, "skipped": skipped}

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
        staged = ws.staged_changes_json or {}
        if staged.get("status") != "pending":
            raise ValidationError("No pending staged changes to apply.")

        approved_del_set = set()
        for p in approved_deletions or []:
            try:
                approved_del_set.add(sanitize_workspace_rel_path(p))
            except ValidationError:
                pass

        change_id = staged.get("change_id") or uuid.uuid4().hex[:16]
        applied: list[str] = []
        skipped_deletions: list[str] = []

        for edit in staged.get("edits") or []:
            action = edit.get("action")
            rel = edit.get("path", "")
            clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, rel)
            previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None

            if action == "delete":
                if clean_rel not in approved_del_set:
                    skipped_deletions.append(clean_rel)
                    continue
                if target.exists():
                    target.unlink()
                db.add(
                    WorkspaceFileVersion(
                        workspace_id=ws.id,
                        user_id=ws.user_id,
                        change_id=change_id,
                        file_path=clean_rel,
                        action="delete",
                        previous_content=previous,
                        new_content=None,
                        summary=edit.get("summary", "Applied AI deletion")[:255],
                    )
                )
                applied.append(clean_rel)
            elif action in ("create", "update"):
                new_content = edit.get("updated_content", "")
                reason = check_exclusion_reason(clean_rel, len(new_content.encode("utf-8")))
                if reason:
                    raise ValidationError(f"Blocked unsafe change to '{clean_rel}': {reason}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(new_content, encoding="utf-8")
                db.add(
                    WorkspaceFileVersion(
                        workspace_id=ws.id,
                        user_id=ws.user_id,
                        change_id=change_id,
                        file_path=clean_rel,
                        action="update" if previous is not None else "create",
                        previous_content=previous,
                        new_content=new_content,
                        summary=edit.get("summary", "Applied AI edit")[:255],
                    )
                )
                applied.append(clean_rel)

        ws.staged_changes_json = {
            **staged,
            "status": "applied",
            "applied_at": utcnow_iso(),
            "applied_files": applied,
            "skipped_deletions": skipped_deletions,
        }
        hist = list(ws.conversation_history_json or [])
        hist.append(
            {
                "role": "assistant",
                "content": f"Applied {len(applied)} file change(s)"
                + (f" ({len(skipped_deletions)} deletion(s) skipped without explicit approval)." if skipped_deletions else "."),
                "changed_files": applied,
                "status": "applied",
                "ts": utcnow_iso(),
            }
        )
        ws.conversation_history_json = hist
        self.sync_active_chat(db, ws, commit=False)
        db.commit()
        self._reindex(db, ws)
        return applied, skipped_deletions

    def reject_staged_changes(self, db: Session, ws: CodeWorkspace) -> None:
        staged = ws.staged_changes_json or {}
        if staged.get("status") != "pending":
            raise ValidationError("No pending staged changes to reject.")
        ws.staged_changes_json = None
        hist = list(ws.conversation_history_json or [])
        hist.append(
            {
                "role": "assistant",
                "content": "Pending changes rejected. Original project files remain unchanged.",
                "changed_files": [],
                "status": "rejected",
                "ts": utcnow_iso(),
            }
        )
        ws.conversation_history_json = hist
        self.sync_active_chat(db, ws, commit=False)
        db.commit()
        db.refresh(ws)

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
        staged = dict(ws.staged_changes_json or {})
        if staged.get("status") != "pending":
            raise ValidationError("No pending staged changes to apply.")
        clean_target = sanitize_workspace_rel_path(rel_path)
        edits = list(staged.get("edits") or [])
        match = next((e for e in edits if e.get("path") == clean_target), None)
        if match is None:
            raise NotFoundError(f"No pending staged edit found for '{clean_target}'.")

        action = match.get("action")
        clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, clean_target)
        previous = target.read_text(encoding="utf-8", errors="replace") if target.exists() else None
        # Optimistic concurrency guard: reject stale diff application if disk file changed externally
        check_hash = expected_base_hash or match.get("base_hash")
        if check_hash and previous is not None:
            current_hash = hashlib.sha256(previous.encode("utf-8")).hexdigest()
            if not (current_hash == check_hash or current_hash.startswith(check_hash)):
                raise ValidationError(
                    f"Conflict detected for '{clean_rel}': file was modified externally since this diff was staged. "
                    "Reject and regenerate the staged change before applying."
                )
        change_id = f"{staged.get('change_id') or uuid.uuid4().hex[:12]}_{uuid.uuid4().hex[:4]}"

        if action == "delete":
            if not approved_deletion:
                raise ValidationError(f"Explicit approval is required to delete '{clean_rel}'.")
            if target.exists():
                target.unlink()
            db.add(
                WorkspaceFileVersion(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    change_id=change_id,
                    file_path=clean_rel,
                    action="delete",
                    previous_content=previous,
                    new_content=None,
                    summary=match.get("summary", "Applied AI deletion")[:255],
                )
            )
        elif action in ("create", "update"):
            new_content = match.get("updated_content", "")
            reason = check_exclusion_reason(clean_rel, len(new_content.encode("utf-8")))
            if reason:
                raise ValidationError(f"Blocked unsafe change to '{clean_rel}': {reason}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new_content, encoding="utf-8")
            db.add(
                WorkspaceFileVersion(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    change_id=change_id,
                    file_path=clean_rel,
                    action="update" if previous is not None else "create",
                    previous_content=previous,
                    new_content=new_content,
                    summary=match.get("summary", "Applied AI edit")[:255],
                )
            )
        else:
            raise ValidationError(f"Unsupported staged action '{action}'.")

        remaining = [e for e in edits if e.get("path") != clean_target]
        if remaining:
            staged["edits"] = remaining
            ws.staged_changes_json = staged
        else:
            ws.staged_changes_json = {
                **staged,
                "edits": [],
                "status": "applied",
                "applied_at": utcnow_iso(),
            }
        hist = list(ws.conversation_history_json or [])
        hist.append({
            "role": "assistant",
            "content": f"Applied staged change for `{clean_rel}`.",
            "changed_files": [clean_rel],
            "status": "applied",
            "ts": utcnow_iso(),
        })
        ws.conversation_history_json = hist
        self.sync_active_chat(db, ws, commit=False)
        db.commit()
        self._reindex(db, ws)
        return clean_rel

    def reject_single_staged_file(
        self,
        db: Session,
        ws: CodeWorkspace,
        *,
        rel_path: str,
    ) -> str:
        """Discards one staged file change without touching the original file on disk."""
        staged = dict(ws.staged_changes_json or {})
        if staged.get("status") != "pending":
            raise ValidationError("No pending staged changes to reject.")
        clean_target = sanitize_workspace_rel_path(rel_path)
        edits = list(staged.get("edits") or [])
        if not any(e.get("path") == clean_target for e in edits):
            raise NotFoundError(f"No pending staged edit found for '{clean_target}'.")

        remaining = [e for e in edits if e.get("path") != clean_target]
        if remaining:
            staged["edits"] = remaining
            ws.staged_changes_json = staged
        else:
            ws.staged_changes_json = None
        hist = list(ws.conversation_history_json or [])
        hist.append({
            "role": "assistant",
            "content": f"Rejected staged change for `{clean_target}`. Original file remains untouched.",
            "changed_files": [],
            "status": "rejected",
            "ts": utcnow_iso(),
        })
        ws.conversation_history_json = hist
        self.sync_active_chat(db, ws, commit=False)
        db.commit()
        db.refresh(ws)
        return clean_target

    def undo_last_change(self, db: Session, ws: CodeWorkspace) -> list[str]:
        latest = (
            db.query(WorkspaceFileVersion)
            .filter(
                WorkspaceFileVersion.workspace_id == ws.id,
                WorkspaceFileVersion.user_id == ws.user_id,
                WorkspaceFileVersion.action != "restore",
            )
            .order_by(WorkspaceFileVersion.created_at.desc())
            .first()
        )
        if not latest:
            raise ValidationError("No previous file changes available to undo.")

        batch = (
            db.query(WorkspaceFileVersion)
            .filter(
                WorkspaceFileVersion.workspace_id == ws.id,
                WorkspaceFileVersion.user_id == ws.user_id,
                WorkspaceFileVersion.change_id == latest.change_id,
            )
            .all()
        )
        restored: list[str] = []
        for ver in batch:
            clean_rel, target = self.resolve_workspace_file(ws.user_id, ws.id, ver.file_path)
            if ver.previous_content is None:
                if target.exists():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(ver.previous_content, encoding="utf-8")
            restored.append(clean_rel)
            db.delete(ver)

        ws.staged_changes_json = None
        hist = list(ws.conversation_history_json or [])
        hist.append(
            {
                "role": "assistant",
                "content": f"Undid last change set and restored {len(restored)} file(s).",
                "changed_files": restored,
                "status": "undone",
                "ts": utcnow_iso(),
            }
        )
        ws.conversation_history_json = hist
        self.sync_active_chat(db, ws, commit=False)
        db.commit()
        self._reindex(db, ws)
        return restored

    def export_zip(self, ws: CodeWorkspace) -> tuple[str, bytes]:
        files = self.read_all_files(ws)
        safe_slug = re.sub(r"[^A-Za-z0-9_-]", "-", ws.name).strip("-") or "workspace-project"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, content in sorted(files.items()):
                zf.writestr(f"{safe_slug}/{rel}", content.encode("utf-8"))
        return f"{safe_slug}.zip", buf.getvalue()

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
            "project_id": ws.project_id,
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
        profile = ws.profile_json or {}
        return {
            "role": "assistant",
            "content": (
                f"Started a fresh conversation thread for **{ws.name}** "
                f"({len(ws.file_manifest_json or [])} files indexed). "
                f"{profile.get('summary', '')} What would you like to build or fix next?"
            ).strip(),
            "changed_files": [],
            "status": "ready",
            "ts": utcnow_iso(),
        }

    def _auto_chat_title(self, messages: list[dict[str, Any]], fallback: str = "New Chat") -> str:
        for msg in messages or []:
            if isinstance(msg, dict) and msg.get("role") == "user":
                clean = " ".join(str(msg.get("content") or "").strip().split())
                if clean:
                    return (clean[:56] + "...") if len(clean) > 59 else clean
        return fallback

    def ensure_active_chat(self, db: Session, ws: CodeWorkspace) -> WorkspaceConversation:
        if ws.active_chat_id:
            existing = (
                db.query(WorkspaceConversation)
                .filter(
                    WorkspaceConversation.id == ws.active_chat_id,
                    WorkspaceConversation.workspace_id == ws.id,
                    WorkspaceConversation.user_id == ws.user_id,
                )
                .first()
            )
            if existing is not None:
                return existing

        latest = (
            db.query(WorkspaceConversation)
            .filter(
                WorkspaceConversation.workspace_id == ws.id,
                WorkspaceConversation.user_id == ws.user_id,
            )
            .order_by(WorkspaceConversation.updated_at.desc())
            .first()
        )
        if latest is not None:
            ws.active_chat_id = latest.id
            ws.conversation_history_json = list(latest.messages_json or [])
            ws.staged_changes_json = (
                copy.deepcopy(latest.staged_changes_json) if latest.staged_changes_json else None
            )
            db.commit()
            db.refresh(ws)
            return latest

        initial_msgs = list(ws.conversation_history_json or [])
        if not initial_msgs:
            initial_msgs = [self._initial_greeting_message(ws)]
        chat = WorkspaceConversation(
            workspace_id=ws.id,
            user_id=ws.user_id,
            title=self._auto_chat_title(initial_msgs, fallback="New Chat"),
            messages_json=initial_msgs,
            staged_changes_json=(
                copy.deepcopy(ws.staged_changes_json) if ws.staged_changes_json else None
            ),
        )
        db.add(chat)
        db.flush()
        ws.active_chat_id = chat.id
        ws.conversation_history_json = initial_msgs
        db.commit()
        db.refresh(chat)
        db.refresh(ws)
        return chat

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
        target_id = chat_id or ws.active_chat_id
        chat = None
        if target_id:
            chat = (
                db.query(WorkspaceConversation)
                .filter(
                    WorkspaceConversation.id == target_id,
                    WorkspaceConversation.workspace_id == ws.id,
                    WorkspaceConversation.user_id == ws.user_id,
                )
                .first()
            )
        if chat is None:
            chat = self.ensure_active_chat(db, ws)

        if messages is not None:
            chat.messages_json = list(messages)
        elif chat.id == ws.active_chat_id:
            chat.messages_json = list(ws.conversation_history_json or [])

        if update_staged:
            chat.staged_changes_json = copy.deepcopy(staged_changes) if staged_changes else None
        elif chat.id == ws.active_chat_id:
            chat.staged_changes_json = (
                copy.deepcopy(ws.staged_changes_json) if ws.staged_changes_json else None
            )

        if last_task_id:
            chat.last_task_id = last_task_id

        if chat.title in ("New Chat", "Initial Chat", "New Conversation"):
            auto = self._auto_chat_title(chat.messages_json or [], fallback=chat.title)
            if auto != chat.title:
                chat.title = auto

        chat.updated_at = datetime.now(timezone.utc)
        if commit:
            db.commit()
            db.refresh(chat)
        return chat

    def serialize_chat_summary(self, chat: WorkspaceConversation) -> dict[str, Any]:
        staged = chat.staged_changes_json or {}
        return {
            "id": chat.id,
            "workspace_id": chat.workspace_id,
            "title": chat.title,
            "message_count": len(chat.messages_json or []),
            "has_staged_changes": staged.get("status") == "pending",
            "last_task_id": chat.last_task_id,
            "created_at": chat.created_at,
            "updated_at": chat.updated_at,
        }

    def list_workspace_chats(
        self, db: Session, ws: CodeWorkspace, query: Optional[str] = None
    ) -> list[WorkspaceConversation]:
        self.ensure_active_chat(db, ws)
        rows = (
            db.query(WorkspaceConversation)
            .filter(
                WorkspaceConversation.workspace_id == ws.id,
                WorkspaceConversation.user_id == ws.user_id,
            )
            .order_by(WorkspaceConversation.updated_at.desc())
            .all()
        )
        q = (query or "").strip().lower()
        if not q:
            return rows
        matched: list[WorkspaceConversation] = []
        for row in rows:
            if q in (row.title or "").lower():
                matched.append(row)
                continue
            if any(q in str(m.get("content") or "").lower() for m in (row.messages_json or [])):
                matched.append(row)
        return matched

    def get_workspace_chat(
        self, db: Session, ws: CodeWorkspace, chat_id: str
    ) -> WorkspaceConversation:
        chat = (
            db.query(WorkspaceConversation)
            .filter(
                WorkspaceConversation.id == chat_id,
                WorkspaceConversation.workspace_id == ws.id,
                WorkspaceConversation.user_id == ws.user_id,
            )
            .first()
        )
        if not chat:
            raise NotFoundError("Workspace conversation not found.")
        return chat

    def create_workspace_chat(
        self, db: Session, ws: CodeWorkspace, *, title: Optional[str] = None
    ) -> WorkspaceConversation:
        if ws.active_chat_id:
            self.sync_active_chat(db, ws, commit=False)
        initial_msgs = [self._initial_greeting_message(ws)]
        clean_title = (title or "").strip()[:200] or "New Chat"
        chat = WorkspaceConversation(
            workspace_id=ws.id,
            user_id=ws.user_id,
            title=clean_title,
            messages_json=initial_msgs,
            staged_changes_json=None,
        )
        db.add(chat)
        db.flush()
        ws.active_chat_id = chat.id
        ws.conversation_history_json = list(initial_msgs)
        ws.staged_changes_json = None
        db.commit()
        db.refresh(chat)
        db.refresh(ws)
        return chat

    def activate_workspace_chat(
        self, db: Session, ws: CodeWorkspace, chat_id: str
    ) -> WorkspaceConversation:
        if ws.active_chat_id and ws.active_chat_id != chat_id:
            self.sync_active_chat(db, ws, commit=False)
        target = self.get_workspace_chat(db, ws, chat_id)
        ws.active_chat_id = target.id
        ws.conversation_history_json = list(target.messages_json or [])
        ws.staged_changes_json = (
            copy.deepcopy(target.staged_changes_json) if target.staged_changes_json else None
        )
        db.commit()
        db.refresh(target)
        db.refresh(ws)
        return target

    def rename_workspace_chat(
        self, db: Session, ws: CodeWorkspace, chat_id: str, title: str
    ) -> WorkspaceConversation:
        chat = self.get_workspace_chat(db, ws, chat_id)
        clean = (title or "").strip()[:200]
        if not clean:
            raise ValidationError("Conversation title cannot be empty.")
        chat.title = clean
        db.commit()
        db.refresh(chat)
        return chat

    def delete_workspace_chat(
        self, db: Session, ws: CodeWorkspace, chat_id: str
    ) -> None:
        chat = self.get_workspace_chat(db, ws, chat_id)
        was_active = ws.active_chat_id == chat.id
        db.delete(chat)
        db.flush()
        if was_active:
            ws.active_chat_id = None
            next_chat = (
                db.query(WorkspaceConversation)
                .filter(
                    WorkspaceConversation.workspace_id == ws.id,
                    WorkspaceConversation.user_id == ws.user_id,
                )
                .order_by(WorkspaceConversation.updated_at.desc())
                .first()
            )
            if next_chat is not None:
                ws.active_chat_id = next_chat.id
                ws.conversation_history_json = list(next_chat.messages_json or [])
                ws.staged_changes_json = (
                    copy.deepcopy(next_chat.staged_changes_json)
                    if next_chat.staged_changes_json
                    else None
                )
            else:
                initial_msgs = [self._initial_greeting_message(ws)]
                fresh = WorkspaceConversation(
                    workspace_id=ws.id,
                    user_id=ws.user_id,
                    title="New Chat",
                    messages_json=initial_msgs,
                    staged_changes_json=None,
                )
                db.add(fresh)
                db.flush()
                ws.active_chat_id = fresh.id
                ws.conversation_history_json = initial_msgs
                ws.staged_changes_json = None
        db.commit()
        db.refresh(ws)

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
            "project_id": ws.project_id,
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
        files_dir = self.get_files_dir(ws.user_id, ws.id)
        if not (files_dir / ".git").exists():
            return {
                "available": False,
                "branch": None,
                "staged_count": 0,
                "unstaged_count": 0,
                "untracked_count": 0,
                "additions": 0,
                "deletions": 0,
                "files": [],
                "note": "No Git repository in this uploaded workspace. ASCEN AI draft staging is tracked separately.",
            }
        import shutil
        import subprocess
        git_bin = shutil.which("git")
        if not git_bin:
            return {"available": False, "branch": None, "staged_count": 0, "unstaged_count": 0, "untracked_count": 0, "additions": 0, "deletions": 0, "files": [], "note": "Git CLI unavailable."}
        try:
            st = subprocess.run(
                [git_bin, "-C", str(files_dir), "status", "--porcelain=v1", "-b"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if st.returncode != 0:
                return {"available": False, "branch": None, "staged_count": 0, "unstaged_count": 0, "untracked_count": 0, "additions": 0, "deletions": 0, "files": [], "note": "Could not read Git status."}
            branch = None
            staged_count = 0
            unstaged_count = 0
            untracked_count = 0
            git_files: list[dict[str, str]] = []
            for ln in st.stdout.splitlines():
                if ln.startswith("## "):
                    branch = ln[3:].split("...")[0].strip()
                    continue
                if len(ln) < 3:
                    continue
                idx_s, wt_s, path_s = ln[0], ln[1], ln[3:].strip()
                if idx_s == "?" and wt_s == "?":
                    untracked_count += 1
                    git_files.append({"path": path_s, "status": "untracked", "area": "unstaged"})
                else:
                    if idx_s != " ":
                        staged_count += 1
                    if wt_s != " ":
                        unstaged_count += 1
                    git_files.append({"path": path_s, "status": f"{idx_s}{wt_s}".strip(), "area": "staged" if idx_s != " " else "unstaged"})
            ns = subprocess.run(
                [git_bin, "-C", str(files_dir), "diff", "--numstat"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            adds = 0
            dels = 0
            if ns.returncode == 0:
                for ln in ns.stdout.splitlines():
                    parts = ln.split("\t")
                    if len(parts) >= 2:
                        if parts[0].isdigit():
                            adds += int(parts[0])
                        if parts[1].isdigit():
                            dels += int(parts[1])
            return {
                "available": True,
                "branch": branch,
                "staged_count": staged_count,
                "unstaged_count": unstaged_count,
                "untracked_count": untracked_count,
                "additions": adds,
                "deletions": dels,
                "files": git_files[:100],
                "note": "Read-only Git status. AI draft staging is separate; commits require explicit approval.",
            }
        except Exception:
            return {"available": False, "branch": None, "staged_count": 0, "unstaged_count": 0, "untracked_count": 0, "additions": 0, "deletions": 0, "files": [], "note": "Git status check failed."}


workspace_service = WorkspaceService()
