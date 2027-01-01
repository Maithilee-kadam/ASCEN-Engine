"""Workspace indexing, retrieval, search, summary, API map, and read-only Git status helpers."""

import fnmatch
import hashlib
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import CodeWorkspace
from app.sandbox.universal_verifier import detect_project_profile
from app.services.project_intelligence import (
    build_api_map,
    build_import_graph,
    extract_file_symbols,
    find_symbols,
    search_files_literal,
    slice_file_lines,
)
from app.services.workspace.constants import CONFIG_NAMES
from app.services.workspace.diffing import (
    check_exclusion_reason,
    classify_file_role,
    detect_language,
    redact_file_secrets,
)
from app.services.workspace.fs_store import (
    safe_read_bytes,
    sanitize_workspace_rel_path,
)


def build_project_index(
    files: dict[str, str], name: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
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
        if role == "data" or any(
            k in content.lower()
            for k in ("sqlalchemy", "sqlite", "postgres", "mongodb", "jdbc", "prisma", "mongoose")
        ):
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

    summary_parts = [
        f"Detected {profile['architecture'].replace('_', ' ')} project with {len(files)} indexed file(s)."
    ]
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


def retrieve_relevant_files(
    svc: Any,
    ws: CodeWorkspace,
    instruction: str,
    *,
    active_file: Optional[str] = None,
    attached_paths: Optional[list[str]] = None,
    max_files: int = 10,
    max_total_chars: int = 26000,
) -> list[tuple[str, str]]:
    """Selects only the most relevant project files for the current request (secret-redacted)."""
    all_files = svc.read_all_files(ws)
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
        t
        for t in re.findall(r"[a-zA-Z0-9_]{3,}", (instruction or "").lower())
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

    import_graph = (ws.profile_json or {}).get("import_graph") or {}
    imports_map = import_graph.get("imports") or {}
    imported_by_map = import_graph.get("imported_by") or {}
    api_links = ((ws.profile_json or {}).get("api_map") or {}).get("links") or []

    # Boost files that define identifier/symbol names mentioned in the prompt
    symbol_boost: set[str] = set()
    id_tokens = [t for t in tokens if len(t) >= 4][:8]
    if id_tokens:
        for tok in id_tokens:
            for hit in find_symbols(all_files, tok, max_results=6, redactor=redact_file_secrets):
                symbol_boost.add(hit["path"])

    neighbor_boost: set[str] = set()
    api_peer_boost: set[str] = set()
    seed_paths = list(pinned) + [rel for _, rel in scored[:3]]
    for sp in seed_paths:
        for nb in imports_map.get(sp, ()):
            if nb in all_files:
                neighbor_boost.add(nb)
        for nb in imported_by_map.get(sp, ()):
            if nb in all_files:
                neighbor_boost.add(nb)
        for lk in api_links:
            if lk.get("frontend_file") == sp and lk.get("backend_file") in all_files:
                api_peer_boost.add(lk["backend_file"])
            elif lk.get("backend_file") == sp and lk.get("frontend_file") in all_files:
                api_peer_boost.add(lk["frontend_file"])

    if neighbor_boost or api_peer_boost or symbol_boost:
        boosted = [
            (
                score
                + (12 if rel in neighbor_boost else 0)
                + (14 if rel in api_peer_boost else 0)
                + (18 if rel in symbol_boost else 0),
                rel,
            )
            for score, rel in scored
        ]
        boosted.sort(key=lambda item: (-item[0], item[1]))
        scored = boosted

    selected: list[tuple[str, str]] = []
    used_chars = 0
    for _, rel in scored:
        if len(selected) >= max_files:
            break
        redacted, _ = redact_file_secrets(all_files[rel])
        snippet = redacted[:8000]
        if selected and used_chars + len(snippet) > max_total_chars:
            continue
        selected.append((rel, snippet))
        used_chars += len(snippet)
    return selected


def list_workspace_files(
    ws: CodeWorkspace,
    *,
    subdir: str = "",
    pattern: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Lists indexed workspace files only, safely filtered by subdir/pattern."""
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
    svc: Any,
    ws: CodeWorkspace,
    rel_path: str,
    *,
    start_line: int = 1,
    end_line: int = 200,
    max_chars: Optional[int] = None,
) -> dict[str, Any]:
    """Reads a line-numbered, secret-redacted slice of a workspace file (symlink-safe)."""
    clean_rel, target = svc.resolve_workspace_file(ws.user_id, ws.id, rel_path)
    reason = check_exclusion_reason(clean_rel, 0)
    if reason:
        raise ValidationError(f"Access denied for '{clean_rel}': {reason}")
    if svc._is_reparse_or_symlink(target):
        raise NotFoundError(f"File '{clean_rel}' not found in workspace.")
    try:
        if not target.exists() or not target.is_file():
            raise NotFoundError(f"File '{clean_rel}' not found in workspace.")
        raw = safe_read_bytes(target).decode("utf-8", errors="replace")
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
    svc: Any,
    ws: CodeWorkspace,
    query: str,
    *,
    path_glob: str = "",
    max_matches: int = 40,
    max_chars: Optional[int] = None,
) -> dict[str, Any]:
    """Literal case-insensitive search across indexed workspace files with secret redaction."""
    files = svc.read_all_files(ws)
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


def get_related_files(svc: Any, ws: CodeWorkspace, rel_path: str) -> dict[str, Any]:
    """Returns resolved imports, reverse importers, missing local imports, cycle peers,
    linked frontend/backend API peers, and a compact secret-redacted symbol outline.
    """
    clean_rel, target = svc.resolve_workspace_file(ws.user_id, ws.id, rel_path)
    profile = ws.profile_json or {}
    graph = profile.get("import_graph") or {}
    imports = list((graph.get("imports") or {}).get(clean_rel) or [])
    imported_by = list((graph.get("imported_by") or {}).get(clean_rel) or [])
    missing = list((graph.get("missing_imports") or {}).get(clean_rel) or [])
    cycles = [c for c in (graph.get("circular_imports") or []) if clean_rel in c]

    api_peers: set[str] = set()
    for lk in (profile.get("api_map") or {}).get("links") or []:
        if lk.get("frontend_file") == clean_rel and lk.get("backend_file"):
            api_peers.add(lk["backend_file"])
        elif lk.get("backend_file") == clean_rel and lk.get("frontend_file"):
            api_peers.add(lk["frontend_file"])

    symbols_summary: list[dict[str, Any]] = []
    try:
        if not check_exclusion_reason(clean_rel, 0) and not svc._is_reparse_or_symlink(target) and target.exists() and target.is_file():
            raw = safe_read_bytes(target).decode("utf-8", errors="replace")
            symbols_summary = extract_file_symbols(
                clean_rel, raw, max_symbols=25, redactor=redact_file_secrets
            )
    except OSError:
        symbols_summary = []

    return {
        "path": clean_rel,
        "imports": imports,
        "imported_by": imported_by,
        "missing_imports": missing,
        "circular_imports": cycles,
        "api_peers": sorted(api_peers),
        "symbols": symbols_summary,
    }


def build_project_tree(paths: list[str], max_lines: int = 160) -> str:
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


def get_project_summary(
    svc: Any, ws: CodeWorkspace, *, max_tree_lines: int = 120
) -> dict[str, Any]:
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
        "tree": svc.build_project_tree(manifest_paths, max_lines=max_tree_lines),
    }


def get_project_api_map(ws: CodeWorkspace) -> dict[str, Any]:
    """Returns the compact indexed API map (endpoints, models, services, React pages, links)."""
    profile = ws.profile_json or {}
    return dict(
        profile.get("api_map")
        or {
            "endpoints": [],
            "frontend_calls": [],
            "react_components": [],
            "database_models": [],
            "services": [],
            "links": [],
        }
    )


def build_chat_context(
    svc: Any,
    ws: CodeWorkspace,
    query: str,
    *,
    max_files: int = 14,
    max_total_chars: int = 36000,
) -> str:
    """Builds a secure, structured project context block for normal chat analysis."""
    profile = ws.profile_json or {}
    manifest_paths = [m["path"] for m in (ws.file_manifest_json or [])]
    tree_str = svc.build_project_tree(manifest_paths)
    relevant = svc.retrieve_relevant_files(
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


def get_workspace_git_status(svc: Any, ws: CodeWorkspace) -> dict[str, Any]:
    """Strictly read-only Git status inspector for a workspace (never commits, adds, or pushes)."""
    files_dir = svc.get_files_dir(ws.user_id, ws.id)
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
    git_bin = shutil.which("git")
    if not git_bin:
        return {
            "available": False,
            "branch": None,
            "staged_count": 0,
            "unstaged_count": 0,
            "untracked_count": 0,
            "additions": 0,
            "deletions": 0,
            "files": [],
            "note": "Git CLI unavailable.",
        }
    try:
        st = subprocess.run(
            [git_bin, "-C", str(files_dir), "status", "--porcelain=v1", "-b"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if st.returncode != 0:
            return {
                "available": False,
                "branch": None,
                "staged_count": 0,
                "unstaged_count": 0,
                "untracked_count": 0,
                "additions": 0,
                "deletions": 0,
                "files": [],
                "note": "Could not read Git status.",
            }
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
                git_files.append(
                    {
                        "path": path_s,
                        "status": f"{idx_s}{wt_s}".strip(),
                        "area": "staged" if idx_s != " " else "unstaged",
                    }
                )
        ns = subprocess.run(
            [git_bin, "-C", str(files_dir), "diff", "--numstat"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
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
        return {
            "available": False,
            "branch": None,
            "staged_count": 0,
            "unstaged_count": 0,
            "untracked_count": 0,
            "additions": 0,
            "deletions": 0,
            "files": [],
            "note": "Git status check failed.",
        }
