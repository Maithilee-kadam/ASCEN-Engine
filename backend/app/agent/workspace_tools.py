import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Optional
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import CodeWorkspace
from app.integrations.base import ToolDefinition
from app.sandbox.universal_verifier import UniversalVerificationEngine, universal_verifier
from app.services.workspace_service import (
    WorkspaceService,
    check_exclusion_reason,
    detect_language,
    make_unified_diff,
    redact_file_secrets,
    sanitize_workspace_rel_path,
    workspace_service,
)


def _truncate_json_payload(data: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Ensures serialized tool output stays within configured character limit."""
    raw = json.dumps(data, default=str)
    if len(raw) <= max_chars:
        return data
    # Preserve key metadata while trimming large string or list fields
    trimmed = dict(data)
    if isinstance(trimmed.get("content"), str):
        keep = max(400, max_chars - 500)
        trimmed["content"] = trimmed["content"][:keep] + "\n...[truncated]..."
        trimmed["truncated"] = True
    if isinstance(trimmed.get("matches"), list) and len(json.dumps(trimmed, default=str)) > max_chars:
        trimmed["matches"] = trimmed["matches"][:15]
        trimmed["truncated"] = True
    if isinstance(trimmed.get("files"), list) and len(json.dumps(trimmed, default=str)) > max_chars:
        trimmed["files"] = trimmed["files"][:40]
        trimmed["truncated"] = True
    if isinstance(trimmed.get("endpoints"), list) and len(json.dumps(trimmed, default=str)) > max_chars:
        trimmed["endpoints"] = trimmed["endpoints"][:40]
        trimmed["truncated"] = True
    if len(json.dumps(trimmed, default=str)) > max_chars:
        return {"ok": trimmed.get("ok", True), "truncated": True, "summary": raw[: max_chars - 120]}
    return trimmed


@dataclass
class WorkspaceOverlay:
    """In-memory staged edits overlay. Original disk files are NEVER mutated."""

    base_files: dict[str, str]
    edits: dict[str, dict[str, Any]] = field(default_factory=dict)
    version: int = 0
    last_verification: Optional[dict[str, Any]] = None
    verified_version: int = -1
    analyzed_files: list[str] = field(default_factory=list)

    def current_files(self) -> dict[str, str]:
        merged = dict(self.base_files)
        for path, ed in self.edits.items():
            if ed["action"] == "delete":
                merged.pop(path, None)
            elif ed["action"] in ("create", "update"):
                merged[path] = ed["updated_content"]
        return merged

    def current_content(self, rel_path: str) -> Optional[str]:
        if rel_path in self.edits:
            ed = self.edits[rel_path]
            return None if ed["action"] == "delete" else ed["updated_content"]
        return self.base_files.get(rel_path)

    def record_analyzed(self, rel_path: str) -> None:
        if rel_path and rel_path not in self.analyzed_files:
            self.analyzed_files.append(rel_path)

    def manifest(self) -> list[dict[str, Any]]:
        return [
            {
                "path": p,
                "action": ed["action"],
                "summary": ed.get("summary", ""),
                "requires_approval": ed["action"] == "delete",
            }
            for p, ed in sorted(self.edits.items())
        ]

    def staged_edits_list(self) -> list[dict[str, Any]]:
        return [self.edits[p] for p in sorted(self.edits.keys())]

    def restore_from_staged(self, staged_json: Optional[dict[str, Any]]) -> None:
        if not staged_json or staged_json.get("status") != "pending":
            return
        for ed in staged_json.get("edits") or []:
            path = ed.get("path")
            if not path:
                continue
            self.edits[path] = dict(ed)
        if self.edits:
            self.version += 1
        if staged_json.get("verification"):
            self.last_verification = staged_json["verification"]
        for af in staged_json.get("analyzed_files") or []:
            self.record_analyzed(af)


WORKSPACE_TOOL_DEFINITIONS: list[ToolDefinition] = [
    ToolDefinition(
        name="list_files",
        description="List indexed files in the project workspace, optionally filtered by subdir or glob pattern.",
        parameters={
            "type": "object",
            "properties": {
                "subdir": {"type": "string", "description": "Optional relative subdirectory."},
                "pattern": {"type": "string", "description": "Optional filename pattern (e.g. '*.py')."},
                "limit": {"type": "integer", "description": "Maximum files to return (default 100)."},
            },
        },
    ),
    ToolDefinition(
        name="read_file",
        description="Read a line-numbered, secret-redacted slice of a workspace file (or its latest staged edit).",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path inside the workspace."},
                "start_line": {"type": "integer", "description": "1-indexed start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-indexed end line (default 200)."},
            },
            "required": ["path"],
        },
    ),
    ToolDefinition(
        name="search_code",
        description="Perform a safe literal case-insensitive search across indexed workspace files.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Text to search for."},
                "path_glob": {"type": "string", "description": "Optional path filter."},
                "max_matches": {"type": "integer", "description": "Maximum matches (default 30)."},
            },
            "required": ["query"],
        },
    ),
    ToolDefinition(
        name="get_related_files",
        description="Return resolved imports, reverse importers, missing local imports, and circular import chains for a file.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path."},
            },
            "required": ["path"],
        },
    ),
    ToolDefinition(
        name="get_project_summary",
        description="Get a compact summary of project architecture, languages, frameworks, entry points, counts, and tree.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="get_project_api_map",
        description="Get extracted backend endpoints, DB models, services, React pages/components, and frontend-backend links.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="analyze_project_universal",
        description="Run universal multi-stack analysis (languages, frameworks, runtime versions, entry points, monorepo services, env var keys, lockfiles, discovered build/test/start commands, diagnostics, and local Docker image availability).",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="propose_edit",
        description="Stage creating or updating a complete workspace file in the review overlay. Does NOT modify original disk files.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path."},
                "content": {"type": "string", "description": "Complete updated file contents."},
                "summary": {"type": "string", "description": "Short summary of this change."},
            },
            "required": ["path", "content"],
        },
    ),
    ToolDefinition(
        name="replace_in_file",
        description="Surgically replace one exact section inside an existing (or staged) file without rewriting the whole file.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path."},
                "old_text": {"type": "string", "description": "Exact existing snippet (must match uniquely)."},
                "new_text": {"type": "string", "description": "Replacement snippet."},
                "summary": {"type": "string", "description": "Short summary of this change."},
            },
            "required": ["path", "old_text", "new_text"],
        },
    ),
    ToolDefinition(
        name="propose_delete",
        description="Stage a deletion proposal for user review. Requires explicit user approval before applying.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path to propose deleting."},
                "summary": {"type": "string", "description": "Why this file should be deleted."},
            },
            "required": ["path"],
        },
    ),
    ToolDefinition(
        name="verify_staged",
        description="Run static-only verification on the current staged overlay (never executes generated code on the host).",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="run_command",
        description="Request executing a project command inside an isolated Docker container. Always requires explicit user approval and never runs on the Windows host.",
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run inside /workspace."},
                "runtime": {"type": "string", "description": "Runtime: python, node, javascript, java, go, or rust."},
                "timeout_seconds": {"type": "integer", "description": "Optional timeout in seconds."},
            },
            "required": ["command"],
        },
    ),
]


class WorkspaceToolExecutor:
    """Executes all 10 safe workspace tools with strict Python-enforced security guards."""

    def __init__(
        self,
        ws: CodeWorkspace,
        overlay: WorkspaceOverlay,
        *,
        user_id: str,
        ws_service: Optional[WorkspaceService] = None,
        verifier: Optional[UniversalVerificationEngine] = None,
        max_output_chars: Optional[int] = None,
    ) -> None:
        self.ws = ws
        self.overlay = overlay
        self.user_id = user_id
        self.ws_service = ws_service or workspace_service
        self.verifier = verifier or universal_verifier
        self.max_output_chars = int(
            max_output_chars if max_output_chars is not None else get_settings().AGENT_MAX_TOOL_OUTPUT_CHARS
        )

    def _validate_safe_path(self, raw_path: str, size_bytes: int = 0) -> str:
        clean_rel = sanitize_workspace_rel_path(raw_path)
        reason = check_exclusion_reason(clean_rel, size_bytes)
        if reason:
            raise ValidationError(f"Denied by workspace security policy: {reason}")
        # Ensure target never escapes workspace or resolves via symlink
        _, target = self.ws_service.resolve_workspace_file(self.user_id, self.ws.id, clean_rel)
        if target.exists() and target.is_symlink():
            raise ValidationError("Symlink access is denied by workspace security policy.")
        return clean_rel

    def _canonical_call_key(self, name: str, args: dict[str, Any]) -> str:
        # Read calls are invalidated only when the TARGET file's staged state changes
        if name == "read_file":
            raw_path = str(args.get("path") or "")
            try:
                clean = sanitize_workspace_rel_path(raw_path)
            except ValidationError:
                clean = raw_path
            target_edit = self.overlay.edits.get(clean)
            if target_edit is not None:
                body = target_edit.get("updated_content") or ""
                version_tag = hashlib.sha256(f"{target_edit.get('action')}:{body}".encode("utf-8")).hexdigest()[:12]
            else:
                base_body = self.overlay.base_files.get(clean, "")
                version_tag = hashlib.sha256(base_body.encode("utf-8")).hexdigest()[:12]
        elif name in ("verify_staged", "list_files", "search_code"):
            version_tag = str(self.overlay.version)
        else:
            version_tag = "0"
        blob = json.dumps({"tool": name, "args": args, "v": version_tag}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        try:
            if name == "list_files":
                items = self.ws_service.list_workspace_files(
                    self.ws,
                    subdir=str(args.get("subdir") or ""),
                    pattern=str(args.get("pattern") or ""),
                    limit=int(args.get("limit") or 100),
                )
                return _truncate_json_payload(
                    {"ok": True, "count": len(items), "files": items},
                    self.max_output_chars,
                )

            if name == "read_file":
                clean_rel = self._validate_safe_path(str(args.get("path") or ""))
                start_line = int(args.get("start_line") or 1)
                end_line = int(args.get("end_line") or (start_line + 199))
                self.overlay.record_analyzed(clean_rel)
                if clean_rel in self.overlay.edits:
                    staged_text = self.overlay.current_content(clean_rel)
                    if staged_text is None:
                        return {"ok": True, "path": clean_rel, "staged_deleted": True, "content": ""}
                    from app.services.project_intelligence import slice_file_lines
                    redacted, hits = redact_file_secrets(staged_text)
                    sliced = slice_file_lines(redacted, start_line=start_line, end_line=end_line, max_chars=self.max_output_chars)
                    framed = f'<UNTRUSTED_PROJECT_FILE path="{clean_rel}">\n{sliced["content"]}\n</UNTRUSTED_PROJECT_FILE>'
                    return _truncate_json_payload(
                        {
                            "ok": True,
                            "untrusted_file_data": True,
                            "source": "staged_overlay",
                            "path": clean_rel,
                            "secrets_redacted": hits,
                            **{**sliced, "content": framed},
                        },
                        self.max_output_chars,
                    )
                res = self.ws_service.read_file_range(
                    self.ws, clean_rel, start_line=start_line, end_line=end_line, max_chars=self.max_output_chars
                )
                framed = f'<UNTRUSTED_PROJECT_FILE path="{clean_rel}">\n{res["content"]}\n</UNTRUSTED_PROJECT_FILE>'
                return _truncate_json_payload(
                    {"ok": True, "untrusted_file_data": True, "source": "workspace", **{**res, "content": framed}},
                    self.max_output_chars,
                )

            if name == "search_code":
                query = str(args.get("query") or "")
                res = self.ws_service.search_code(
                    self.ws,
                    query,
                    path_glob=str(args.get("path_glob") or ""),
                    max_matches=int(args.get("max_matches") or 30),
                    max_chars=self.max_output_chars,
                )
                return _truncate_json_payload({"ok": True, "untrusted_file_data": True, **res}, self.max_output_chars)

            if name == "get_related_files":
                clean_rel = self._validate_safe_path(str(args.get("path") or ""))
                res = self.ws_service.get_related_files(self.ws, clean_rel)
                return _truncate_json_payload({"ok": True, **res}, self.max_output_chars)

            if name == "get_project_summary":
                res = self.ws_service.get_project_summary(self.ws)
                return _truncate_json_payload({"ok": True, **res}, self.max_output_chars)

            if name == "get_project_api_map":
                res = self.ws_service.get_project_api_map(self.ws)
                return _truncate_json_payload({"ok": True, **res}, self.max_output_chars)

            if name == "analyze_project_universal":
                from app.services.universal_analyzer import analyze_project_universal
                res = analyze_project_universal(self.overlay.current_files(), project_name=self.ws.name)
                return _truncate_json_payload({"ok": True, **res}, self.max_output_chars)

            if name == "propose_edit":
                content = str(args.get("content") if args.get("content") is not None else "")
                clean_rel = self._validate_safe_path(str(args.get("path") or ""), len(content.encode("utf-8")))
                original = self.overlay.base_files.get(clean_rel)
                action = "update" if original is not None else "create"
                summary = str(args.get("summary") or f"{'Updated' if action == 'update' else 'Created'} {clean_rel}")[:200]
                diff = make_unified_diff(clean_rel, original, content)
                self.overlay.edits[clean_rel] = {
                    "path": clean_rel,
                    "action": action,
                    "language": detect_language(clean_rel),
                    "original_content": original,
                    "updated_content": content,
                    "base_hash": hashlib.sha256(original.encode("utf-8")).hexdigest()[:32] if original is not None else None,
                    "diff": diff,
                    "summary": summary,
                }
                self.overlay.version += 1
                self.overlay.record_analyzed(clean_rel)
                return {"ok": True, "staged": True, "action": action, "path": clean_rel, "bytes": len(content.encode("utf-8"))}

            if name == "replace_in_file":
                clean_rel = self._validate_safe_path(str(args.get("path") or ""))
                old_text = str(args.get("old_text") or "")
                new_text = str(args.get("new_text") if args.get("new_text") is not None else "")
                if not old_text:
                    return {"ok": False, "error": "old_text must be non-empty."}
                current = self.overlay.current_content(clean_rel)
                if current is None:
                    return {"ok": False, "error": f"File '{clean_rel}' does not exist."}
                count = current.count(old_text)
                if count == 0:
                    return {"ok": False, "error": f"old_text was not found in '{clean_rel}'."}
                if count > 1:
                    return {"ok": False, "error": f"old_text matched {count} locations in '{clean_rel}'; provide more context."}
                updated = current.replace(old_text, new_text, 1)
                self._validate_safe_path(clean_rel, len(updated.encode("utf-8")))
                original = self.overlay.base_files.get(clean_rel)
                action = "update" if original is not None else "create"
                summary = str(args.get("summary") or f"Patched {clean_rel}")[:200]
                self.overlay.edits[clean_rel] = {
                    "path": clean_rel,
                    "action": action,
                    "language": detect_language(clean_rel),
                    "original_content": original,
                    "updated_content": updated,
                    "base_hash": hashlib.sha256(original.encode("utf-8")).hexdigest()[:32] if original is not None else None,
                    "diff": make_unified_diff(clean_rel, original, updated),
                    "summary": summary,
                }
                self.overlay.version += 1
                self.overlay.record_analyzed(clean_rel)
                return {"ok": True, "staged": True, "action": action, "path": clean_rel, "bytes": len(updated.encode("utf-8"))}

            if name == "propose_delete":
                clean_rel = self._validate_safe_path(str(args.get("path") or ""))
                original = self.overlay.base_files.get(clean_rel)
                if original is None:
                    return {"ok": False, "error": f"File '{clean_rel}' does not exist in workspace."}
                summary = str(args.get("summary") or f"Proposed deletion of {clean_rel} (requires explicit approval)")[:200]
                self.overlay.edits[clean_rel] = {
                    "path": clean_rel,
                    "action": "delete",
                    "language": detect_language(clean_rel),
                    "original_content": original,
                    "updated_content": None,
                    "base_hash": hashlib.sha256(original.encode("utf-8")).hexdigest()[:32],
                    "diff": make_unified_diff(clean_rel, original, None),
                    "summary": summary,
                }
                self.overlay.version += 1
                return {"ok": True, "staged": True, "action": "delete", "path": clean_rel, "requires_approval": True}

            if name == "verify_staged":
                # Strictly static-only (workspace_dir=None, allow_network=False) — NEVER executes host code!
                report = await self.verifier.verify(
                    user_id=self.user_id,
                    files=self.overlay.current_files(),
                    project_name=self.ws.name,
                    workspace_dir=None,
                    allow_network=False,
                )
                self.overlay.last_verification = report
                self.overlay.verified_version = self.overlay.version
                compact = {
                    "ok": True,
                    "overall_status": report.get("overall_status"),
                    "label": report.get("label"),
                    "passed": report.get("passed"),
                    "sandbox_available": report.get("sandbox_available"),
                    "stages": report.get("stages"),
                    "issues": (report.get("issues") or [])[:15],
                    "failed_checks": [
                        {"name": c.get("name"), "detail": c.get("detail"), "required": c.get("required", True)}
                        for c in (report.get("failed_checks") or [])[:15]
                    ],
                    "not_executed_reasons": report.get("not_executed_reasons") or [],
                }
                return _truncate_json_payload(compact, self.max_output_chars)

            if name == "run_command":
                from app.sandbox.docker_runner import resolve_runtime_profile, validate_sandbox_command
                from app.services.terminal_service import compute_command_hash

                clean_cmd = validate_sandbox_command(str(args.get("command") or ""))
                rt_key, profile = resolve_runtime_profile(str(args.get("runtime") or "python"))
                avail = self.verifier.runner.detect_availability()
                cmd_hash = compute_command_hash(
                    self.ws.id, rt_key, clean_cmd, False, user_id=self.user_id, image=profile["image"]
                )
                return {
                    "ok": True,
                    "executed": False,
                    "requires_approval": True,
                    "status": "awaiting_approval",
                    "command": clean_cmd,
                    "runtime": rt_key,
                    "image": profile["image"],
                    "command_hash": cmd_hash,
                    "sandbox_available": bool(avail.get("available")),
                    "note": (
                        "Command requires explicit user approval in the Terminal pane before execution."
                        if avail.get("available")
                        else "Command was NOT executed because Docker is unavailable on this host (never runs on Windows)."
                    ),
                }

            return {"ok": False, "error": f"Unknown tool '{name}'."}
        except (ValidationError, NotFoundError) as exc:
            return {"ok": False, "error": exc.message}
        except ValueError:
            return {"ok": False, "error": "Invalid tool argument type."}
        except Exception as exc:
            return {"ok": False, "error": f"Tool execution error ({type(exc).__name__})."}
