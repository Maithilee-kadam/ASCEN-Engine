"""Closed-loop container crash diagnosis -> targeted AI patch -> auto-restart.

Safely repairs approved workspace service containers that fail startup (or fail
a headless browser blank-screen smoke check) by:
1. Extracting strictly confined workspace file paths from container logs/errors.
2. Supplying the exact failing file(s), sibling exported symbol contracts, and traceback
   to the code-capable free model router.
3. Validating every patched path against workspace confinement and forbidden extensions.
4. Saving patched files back into the workspace (preserving version history) and
   restarting the approved service container (capped at ``max_attempts``).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.agent.project_builder import (
    PROJECT_FORBIDDEN_EXTENSIONS,
    parse_multi_file_output_detailed,
)
from app.core.logging import logger
from app.integrations.base import ChatMessage
from app.router.omni_router import omni_router
from app.sandbox.browser_verifier import smoke_check_live_url
from app.sandbox.service_manager import service_manager
from app.services.workspace_service import workspace_service

_LOG_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"""File\s+["']/workspace/([^"']+\.py)["'](?:,\s*line\s+(\d+))?"""),
    re.compile(r"""/workspace/([A-Za-z0-9_./-]+\.(?:py|jsx|tsx|js|ts|mjs|cjs|css|json|html))(?::(\d+))?"""),
    re.compile(r"""\b((?:src|app|backend|frontend)/[A-Za-z0-9_./-]+\.(?:py|jsx|tsx|js|ts|mjs|cjs|css|json|html))(?::(\d+))?"""),
)
_JS_NAMED_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_JS_EXPORT_BLOCK_RE = re.compile(r"^\s*export\s*\{([^}]+)\}", re.MULTILINE)
_JS_DEFAULT_EXPORT_RE = re.compile(r"^\s*export\s+default\s+(?:function|class)?\s*([A-Za-z_][A-Za-z0-9_]*)?", re.MULTILINE)
_SYSTEM_PROMPT = (
    "You are a surgical software repair engineer. Fix ONLY the exact runtime/browser error "
    "described using minimal, complete-file patches. Never add TODOs, placeholders, or unrelated edits. "
    "Respect every exported symbol in sibling files listed below. "
    "Output ONLY changed files using:\n"
    "=== FILE: relative/path.ext ===\n"
    "```lang\n<complete updated file>\n```\n"
    "=== END FILE ==="
)


def extract_failing_paths_from_logs(
    logs: str,
    workspace_files: dict[str, str],
    subdir: str = "",
    *,
    max_files: int = 4,
) -> list[str]:
    """Extracts existing workspace file paths referenced in container tracebacks or Vite/Node errors."""
    text = logs or ""
    norm_files = {p.replace("\\", "/").lstrip("./"): p for p in (workspace_files or {})}
    sub_prefix = f"{subdir.strip('/').replace(chr(92), '/')}/" if subdir and subdir.strip("/") != "." else ""

    found: list[str] = []
    seen: set[str] = set()

    def _match_candidate(raw: str) -> Optional[str]:
        clean = raw.replace("\\", "/").lstrip("./")
        if not clean or ".." in clean.split("/") or "node_modules/" in clean:
            return None
        for cand in (clean, f"{sub_prefix}{clean}" if sub_prefix and not clean.startswith(sub_prefix) else ""):
            if cand and cand in norm_files:
                return norm_files[cand]
        return None

    for pat in _LOG_PATH_PATTERNS:
        for m in pat.finditer(text):
            matched = _match_candidate(m.group(1))
            if matched and matched not in seen:
                seen.add(matched)
                found.append(matched)
                if len(found) >= max_files:
                    return found
    return found


def extract_sibling_export_contract(
    workspace_files: dict[str, str],
    failing_paths: list[str],
    *,
    max_entries: int = 10,
) -> list[str]:
    """Builds compact exported-symbol summaries for JS/JSX/TS/TSX files imported by failing files."""
    norm_map = {p.replace("\\", "/").lstrip("./"): p for p in (workspace_files or {})}
    lines: list[str] = []
    seen: set[str] = set()

    for fp in failing_paths:
        content = workspace_files.get(fp) or ""
        fp_norm = fp.replace("\\", "/")
        fp_dir = fp_norm.rsplit("/", 1)[0] if "/" in fp_norm else ""
        for m in re.finditer(r"""\bfrom\s+['"](\.[^'"]+)['"]""", content):
            spec = m.group(1)
            parts = (f"{fp_dir}/{spec}" if fp_dir else spec).replace("\\", "/").split("/")
            resolved_parts: list[str] = []
            for part in parts:
                if not part or part == ".":
                    continue
                if part == "..":
                    if resolved_parts:
                        resolved_parts.pop()
                else:
                    resolved_parts.append(part)
            base = "/".join(resolved_parts)
            target = None
            for cand in (
                base,
                f"{base}.jsx",
                f"{base}.js",
                f"{base}.tsx",
                f"{base}.ts",
                f"{base}/index.jsx",
                f"{base}/index.js",
                f"{base}/index.tsx",
                f"{base}/index.ts",
            ):
                if cand in norm_map:
                    target = norm_map[cand]
                    break
            if not target or target in seen:
                continue
            seen.add(target)
            src = workspace_files.get(target) or ""
            named: list[str] = list(_JS_NAMED_EXPORT_RE.findall(src))
            for blk in _JS_EXPORT_BLOCK_RE.findall(src):
                for item in blk.split(","):
                    tok = item.strip().split(" as ")[-1].strip()
                    if tok:
                        named.append(tok)
            named_unique = list(dict.fromkeys(named))[:20]
            def_m = _JS_DEFAULT_EXPORT_RE.search(src)
            def_name = (def_m.group(1) or "default") if def_m else None
            if named_unique or def_name:
                summary = f"- `{target}`: "
                segs: list[str] = []
                if def_name:
                    segs.append(f"default={def_name}")
                if named_unique:
                    segs.append(f"named=[{', '.join(named_unique)}]")
                lines.append(summary + "; ".join(segs))
                if len(lines) >= max_entries:
                    return lines
    return lines


def build_container_repair_prompt(
    *,
    service_name: str,
    runtime: str,
    error_summary: str,
    logs_excerpt: str,
    workspace_files: dict[str, str],
    failing_paths: list[str],
    max_file_chars: int = 8000,
) -> str:
    """Builds a minimal, high-signal prompt for fixing a live container crash or blank screen."""
    parts = [
        f"Service `{service_name}` ({runtime}) failed at runtime.",
        f"\nError summary:\n{error_summary or 'Startup failure'}",
    ]
    if logs_excerpt:
        parts.append(f"\nRecent container/browser logs:\n```text\n{logs_excerpt[-3000:]}\n```")

    export_lines = extract_sibling_export_contract(workspace_files, failing_paths)
    if export_lines:
        parts.append("\nExported symbol contract of imported sibling files:\n" + "\n".join(export_lines))

    if failing_paths:
        parts.append("\nFailing file(s):")
        for fp in failing_paths:
            raw = workspace_files.get(fp) or ""
            ext = Path(fp).suffix.lstrip(".") or "txt"
            snippet = raw if len(raw) <= max_file_chars else raw[:max_file_chars].rstrip() + "\n// ... [truncated]"
            parts.append(f"\n--- {fp} ---\n```{ext}\n{snippet}\n```")
    parts.append(
        "\nReturn ONLY the minimal corrected file(s) using `=== FILE: relative/path.ext ===` blocks. "
        "Do NOT modify unrelated files."
    )
    return "\n".join(parts)


def _is_safe_patch_path(path: str) -> bool:
    clean = (path or "").replace("\\", "/").strip()
    if not clean or clean.startswith("/") or ":" in clean.split("/", 1)[0]:
        return False
    parts = [p for p in clean.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return False
    if Path(clean).suffix.lower() in PROJECT_FORBIDDEN_EXTENSIONS:
        return False
    return True


async def repair_and_restart_service(
    db: Session,
    *,
    user_id: str,
    workspace_id: str,
    service_id: str,
    max_attempts: int = 2,
    run_smoke_check: bool = True,
) -> dict[str, Any]:
    """Runs a bounded closed-loop repair: inspect logs/smoke-check -> AI patch -> save -> restart."""
    bounded_attempts = max(1, min(int(max_attempts), 3))
    ws = workspace_service.get_user_workspace(db, user_id, workspace_id)
    applied_files_all: list[str] = []
    attempt_history: list[dict[str, Any]] = []
    healed = False
    last_error: Optional[str] = None
    last_smoke: Optional[dict[str, Any]] = None

    svc = service_manager.get_service_detail(db, user_id=user_id, workspace_id=ws.id, service_id=service_id)
    for attempt in range(1, bounded_attempts + 1):
        logs_res = await service_manager.get_logs(
            db, user_id=user_id, workspace_id=ws.id, service_id=service_id, tail=150
        )
        logs_text = str(logs_res.get("logs") or "")
        err_summary = str(svc.get("error_message") or "")
        smoke_issues_text = ""

        if svc.get("status") == "running" and svc.get("health_status") == "healthy":
            if run_smoke_check and svc.get("allow_loopback_preview") and svc.get("host_port"):
                last_smoke = await smoke_check_live_url(
                    f"http://127.0.0.1:{int(svc['host_port'])}/"
                )
                if last_smoke.get("status") in ("PASSED", "SKIPPED"):
                    healed = True
                    break
                smoke_issues_text = "; ".join(
                    list(last_smoke.get("page_errors") or [])
                    + list(last_smoke.get("console_errors") or [])
                    + ([last_smoke["reason"]] if last_smoke.get("reason") else [])
                )
                err_summary = f"Browser smoke check failed: {smoke_issues_text}"
            else:
                healed = True
                break

        ws_files = workspace_service.read_all_files(ws)
        combined_diag = f"{err_summary}\n{smoke_issues_text}\n{logs_text}"
        failing_paths = extract_failing_paths_from_logs(
            combined_diag, ws_files, subdir=str(svc.get("subdir") or "")
        )
        if not failing_paths and str(svc.get("runtime") or "").lower() == "node":
            for cand in (
                f"{svc.get('subdir', 'frontend').strip('/')}/src/App.jsx",
                f"{svc.get('subdir', 'frontend').strip('/')}/src/pages/HomePage.jsx",
                f"{svc.get('subdir', 'frontend').strip('/')}/src/main.jsx",
            ):
                if cand in ws_files:
                    failing_paths.append(cand)
        if not failing_paths and str(svc.get("runtime") or "").lower() == "python":
            for cand in (
                f"{svc.get('subdir', 'backend').strip('/')}/app/main.py",
                f"{svc.get('subdir', 'backend').strip('/')}/requirements.txt",
            ):
                if cand in ws_files:
                    failing_paths.append(cand)

        prompt = build_container_repair_prompt(
            service_name=str(svc.get("service_name") or "service"),
            runtime=str(svc.get("runtime") or "unknown"),
            error_summary=err_summary,
            logs_excerpt=f"{smoke_issues_text}\n{logs_text}".strip(),
            workspace_files=ws_files,
            failing_paths=failing_paths[:4],
        )

        try:
            resp = await omni_router.chat(
                db=db,
                messages=[
                    ChatMessage(role="system", content=_SYSTEM_PROMPT),
                    ChatMessage(role="user", content=prompt),
                ],
                capability="code",
                user_id=user_id,
                max_tokens=4000,
                temperature=0.1,
            )
        except Exception as exc:
            last_error = f"AI repair call failed: {type(exc).__name__}"
            attempt_history.append({"attempt": attempt, "status": "model_error", "error": last_error})
            break

        parsed = parse_multi_file_output_detailed(resp.content or "")
        patches = {
            p.replace("\\", "/").lstrip("./"): c
            for p, c in (parsed.complete_files or {}).items()
            if _is_safe_patch_path(p) and (c or "").strip()
        }
        if not patches:
            last_error = "Model did not return valid patched files."
            attempt_history.append({"attempt": attempt, "status": "no_patches", "error": last_error})
            break

        saved_paths: list[str] = []
        for rel_path, new_content in patches.items():
            try:
                workspace_service.write_file(
                    db,
                    ws,
                    rel_path=rel_path,
                    content=new_content,
                    actor="ai_self_heal",
                )
                saved_paths.append(rel_path)
            except Exception as exc:
                logger.warning(f"Self-heal write skipped for {rel_path}: {type(exc).__name__}")
        if not saved_paths:
            last_error = "No safe patches could be written to the workspace."
            attempt_history.append({"attempt": attempt, "status": "write_failed", "error": last_error})
            break

        applied_files_all.extend(p for p in saved_paths if p not in applied_files_all)
        svc = await service_manager.restart_service(
            db, user_id=user_id, workspace_id=ws.id, service_id=service_id
        )
        ok = svc.get("status") == "running" and svc.get("health_status") == "healthy"
        if ok and run_smoke_check and svc.get("allow_loopback_preview") and svc.get("host_port"):
            last_smoke = await smoke_check_live_url(
                f"http://127.0.0.1:{int(svc['host_port'])}/"
            )
            ok = last_smoke.get("status") in ("PASSED", "SKIPPED")
            if not ok:
                last_error = last_smoke.get("reason") or "Browser smoke check failed after restart."
        elif not ok:
            last_error = str(svc.get("error_message") or "Service failed to restart cleanly.")

        attempt_history.append({
            "attempt": attempt,
            "status": "healed" if ok else "retry_needed",
            "applied_files": saved_paths,
            "service_status": svc.get("status"),
            "health_status": svc.get("health_status"),
            "error": None if ok else last_error,
        })
        if ok:
            healed = True
            last_error = None
            break

    return {
        "healed": healed,
        "attempts": len(attempt_history),
        "applied_files": applied_files_all,
        "attempt_history": attempt_history,
        "smoke_check": last_smoke,
        "service": svc,
        "remaining_error": None if healed else last_error,
    }
