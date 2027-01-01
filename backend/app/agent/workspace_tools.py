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
    is_symlink_or_reparse_point,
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
    generated_artifacts: list[dict[str, Any]] = field(default_factory=list)
    previews: list[dict[str, Any]] = field(default_factory=list)
    verification_history: list[dict[str, Any]] = field(default_factory=list)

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

    def created_paths(self) -> list[str]:
        """Paths newly created in the current staged overlay (not present in base_files)."""
        return sorted(
            p for p, ed in self.edits.items()
            if ed.get("action") == "create" and p not in self.base_files
        )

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
        name="find_symbols",
        description=(
            "Read-only, secret-redacted multi-language symbol search (classes, interfaces, structs, "
            "functions, methods). Omit query with path_glob to list a file's symbol outline."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Symbol name to match (optional when path_glob is set)."},
                "path_glob": {"type": "string", "description": "Optional relative path or glob filter."},
                "kind": {"type": "string", "description": "Optional filter: class, interface, struct, function, method, enum, trait, type."},
                "max_results": {"type": "integer", "description": "Maximum symbols to return (default 30)."},
            },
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
        name="generate_pdf",
        description=(
            "Generate a REAL downloadable PDF document from one or more workspace source/text/markdown files "
            "(or from a source file inside a workspace/conversation ZIP archive). "
            "Preserves source-code indentation, monospace formatting, and multi-page pagination. "
            "Returns the real downloadable artifact metadata and download_url."
        ),
        parameters={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Relative workspace file path(s) to include in the PDF (e.g. ['palindrome.py'] or ['src/App.java', 'README.md']).",
                },
                "output_filename": {
                    "type": "string",
                    "description": "Optional output PDF filename (must end in .pdf).",
                },
                "title": {
                    "type": "string",
                    "description": "Optional PDF document title.",
                },
                "selection_reason": {
                    "type": "string",
                    "description": "Optional explanation of why these source file(s) were selected.",
                },
            },
            "required": ["paths"],
        },
    ),
    ToolDefinition(
        name="generate_zip",
        description=(
            "Package selected workspace files (or all non-secret workspace files if paths omitted) "
            "into a REAL downloadable ZIP archive and return its download_url."
        ),
        parameters={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of relative workspace paths to include. Omit to package all safe workspace files.",
                },
                "output_filename": {
                    "type": "string",
                    "description": "Optional ZIP filename (must end in .zip).",
                },
                "title": {
                    "type": "string",
                    "description": "Optional archive title.",
                },
            },
        },
    ),
    ToolDefinition(
        name="generate_document",
        description=(
            "Generate a REAL downloadable document (.pdf, .docx, .pptx, .xlsx, .csv, .txt, .md, .zip) "
            "and attach it directly to the workspace chat response. "
            "When save_to_workspace=true for text formats (.md, .txt, .csv, .json), the file is STAGED "
            "in the Changes Review overlay (never silently overwriting existing project files)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "Output filename with supported extension (e.g. report.pdf, spec.docx, deck.pptx, metrics.xlsx, data.csv, notes.md, summary.txt, bundle.zip).",
                },
                "title": {"type": "string", "description": "Optional document/deck/workbook title."},
                "subtitle": {"type": "string", "description": "Optional subtitle."},
                "content": {"type": "string", "description": "Markdown/plain text content for .pdf, .docx, .md, .txt, or .csv."},
                "slides": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Optional slides list for .pptx: [{title, subtitle, bullets, table, code}].",
                },
                "sheets": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Optional sheets list for .xlsx: [{name, columns, rows}].",
                },
                "columns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional header row for .csv or single-sheet .xlsx.",
                },
                "rows": {
                    "type": "array",
                    "items": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "description": "Optional data rows for .csv or single-sheet .xlsx.",
                },
                "save_to_workspace": {
                    "type": "boolean",
                    "description": "If true for text-based formats (.md, .txt, .csv, .json), also stage the file in workspace Changes Review (refuses to overwrite existing files unless overwrite=true).",
                },
                "workspace_path": {
                    "type": "string",
                    "description": "Optional relative destination path inside the workspace when save_to_workspace=true.",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Must be true to stage an overwrite of an existing workspace file.",
                },
            },
            "required": ["filename"],
        },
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
    ToolDefinition(
        name="prepare_previews",
        description=(
            "Detect runnable web/API services in this workspace and attach interactive Live Preview cards "
            "to the chat response. Already-running services include a verified clickable preview URL; "
            "stopped services include a single-use 'Approve & Run' button that starts the container "
            "and reveals the clickable preview link. Use whenever the user asks to run, start, demo, "
            "launch, or get a link to view the project."
        ),
        parameters={
            "type": "object",
            "properties": {},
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
        db: Optional[Any] = None,
        ws_service: Optional[WorkspaceService] = None,
        verifier: Optional[UniversalVerificationEngine] = None,
        max_output_chars: Optional[int] = None,
    ) -> None:
        self.ws = ws
        self.overlay = overlay
        self.user_id = user_id
        self.db = db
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
        # Ensure target never escapes workspace or resolves via symlink/reparse point
        _, target = self.ws_service.resolve_workspace_file(self.user_id, self.ws.id, clean_rel)
        try:
            if is_symlink_or_reparse_point(target):
                raise ValidationError("Symlink access is denied by workspace security policy.")
        except FileNotFoundError:
            pass
        except OSError:
            raise ValidationError("File is inaccessible due to filesystem error.")
        return clean_rel

    def _canonical_call_key(self, name: str, args: dict[str, Any]) -> str:
        # Read calls are invalidated only when the TARGET file's staged state changes.
        # Normalize default line ranges so {path: X} and {path: X, start_line: 1, end_line: 200}
        # hash identically and cannot bypass duplicate/reread guards.
        norm_args: dict[str, Any] = args if isinstance(args, dict) else {}
        if name == "read_file":
            raw_path = str(norm_args.get("path") or "")
            try:
                clean = sanitize_workspace_rel_path(raw_path)
            except ValidationError:
                clean = raw_path.strip().lstrip("./")
            try:
                start_line = int(norm_args.get("start_line") or 1)
            except (TypeError, ValueError):
                start_line = 1
            try:
                end_line = int(norm_args.get("end_line") or (start_line + 199))
            except (TypeError, ValueError):
                end_line = start_line + 199
            norm_args = {
                "path": clean,
                "start_line": start_line,
                "end_line": end_line,
            }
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
        blob = json.dumps({"tool": name, "args": norm_args, "v": version_tag}, sort_keys=True, default=str)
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

            if name == "find_symbols":
                from app.services.project_intelligence import find_symbols
                query = str(args.get("query") or "")
                path_glob = str(args.get("path_glob") or "")
                kind = str(args.get("kind") or "")
                max_results = max(1, min(int(args.get("max_results") or 30), 80))
                safe_files = {
                    p: c
                    for p, c in self.overlay.current_files().items()
                    if not check_exclusion_reason(p, 0)
                }
                syms = find_symbols(
                    safe_files,
                    query,
                    path_glob=path_glob,
                    kind=kind,
                    max_results=max_results,
                    redactor=redact_file_secrets,
                )
                return _truncate_json_payload(
                    {
                        "ok": True,
                        "untrusted_file_data": True,
                        "query": query,
                        "count": len(syms),
                        "symbols": syms,
                    },
                    self.max_output_chars,
                )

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
                current_files = self.overlay.current_files()
                report = await self.verifier.verify(
                    user_id=self.user_id,
                    files=current_files,
                    project_name=self.ws.name,
                    workspace_dir=None,
                    allow_network=False,
                )
                from app.services.project_intelligence import check_staged_integration
                entry_points = (getattr(self.ws, "profile_json", None) or {}).get("entry_points") or None
                integration_warnings = check_staged_integration(
                    current_files,
                    created_paths=self.overlay.created_paths(),
                    base_files=self.overlay.base_files,
                    entry_points=entry_points,
                )
                report["integration_warnings"] = integration_warnings
                self.overlay.last_verification = report
                self.overlay.verified_version = self.overlay.version
                diag = report.get("diagnosis") or {}
                self.overlay.verification_history.append(
                    {
                        "overlay_version": self.overlay.version,
                        "overall_status": report.get("overall_status"),
                        "passed": bool(report.get("passed")),
                        "runtime_verified": bool(report.get("runtime_verified")),
                        "primary_category": diag.get("primary_category", "none"),
                        "issue_count": len(report.get("issues") or []),
                        "integration_warning_count": len(integration_warnings),
                        "stages": dict(report.get("stages") or {}),
                    }
                )
                if len(self.overlay.verification_history) > 10:
                    self.overlay.verification_history = self.overlay.verification_history[-10:]
                compact = {
                    "ok": True,
                    "overall_status": report.get("overall_status"),
                    "label": report.get("label"),
                    "passed": report.get("passed"),
                    "runtime_verified": report.get("runtime_verified", False),
                    "sandbox_available": report.get("sandbox_available"),
                    "stages": report.get("stages"),
                    "stage_summary": report.get("stage_summary"),
                    "diagnosis": {
                        "primary_category": diag.get("primary_category", "none"),
                        "summary": diag.get("summary", ""),
                        "targeted_files": (diag.get("targeted_files") or [])[:10],
                        "can_auto_repair": bool(diag.get("can_auto_repair", False)),
                        "fingerprint": diag.get("fingerprint", ""),
                        "findings": (diag.get("findings") or [])[:8],
                    },
                    "issues": (report.get("issues") or [])[:15],
                    "failed_checks": [
                        {"name": c.get("name"), "detail": c.get("detail"), "required": c.get("required", True)}
                        for c in (report.get("failed_checks") or [])[:15]
                    ],
                    "integration_warnings": integration_warnings[:20],
                    "not_executed_reasons": report.get("not_executed_reasons") or [],
                }
                return _truncate_json_payload(compact, self.max_output_chars)

            if name == "generate_pdf":
                if self.db is None:
                    return {"ok": False, "error": "Database session unavailable for PDF generation."}
                from app.services.file_reference_resolver import generate_pdf_from_files
                raw_paths = args.get("paths") or []
                if isinstance(raw_paths, str):
                    raw_paths = [raw_paths]
                if not raw_paths:
                    return {"ok": False, "error": "At least one workspace file path is required."}
                current = self.overlay.current_files()
                selected_files: list[tuple[str, str]] = []
                for rp in raw_paths[:25]:
                    clean_rel = self._validate_safe_path(str(rp))
                    body = current.get(clean_rel)
                    if body is None:
                        return {"ok": False, "error": f"File '{clean_rel}' not found in workspace or staged edits."}
                    selected_files.append((clean_rel, body))
                rec, art = generate_pdf_from_files(
                    self.db,
                    user_id=self.user_id,
                    files_to_render=selected_files,
                    output_filename=str(args.get("output_filename") or "") or None,
                    title=str(args.get("title") or ""),
                    subtitle=f"Workspace: {self.ws.name}",
                    conversation_id=self.ws.conversation_id,
                    workspace_id=self.ws.id,
                    selection_reason=str(args.get("selection_reason") or "") or None,
                )
                self.overlay.generated_artifacts.append(art)
                return {
                    "ok": True,
                    "file_id": rec.id,
                    "filename": rec.original_name,
                    "mime_type": rec.mime_type,
                    "size_bytes": rec.size_bytes,
                    "page_count": (rec.metadata_json or {}).get("page_count"),
                    "source_files": [p for p, _ in selected_files],
                    "selection_reason": (rec.metadata_json or {}).get("selection_reason"),
                    "download_url": art.get("download_url"),
                }

            if name == "generate_zip":
                if self.db is None:
                    return {"ok": False, "error": "Database session unavailable for ZIP generation."}
                from app.services.file_generation_service import GeneratedFileSpec, file_generation_service
                current = self.overlay.current_files()
                raw_paths = args.get("paths") or []
                if isinstance(raw_paths, str):
                    raw_paths = [raw_paths]
                if raw_paths:
                    entries = []
                    for rp in raw_paths[:200]:
                        clean_rel = self._validate_safe_path(str(rp))
                        if clean_rel in current:
                            entries.append({"path": clean_rel, "content": current[clean_rel]})
                else:
                    entries = [{"path": p, "content": c} for p, c in sorted(current.items())]
                if not entries:
                    return {"ok": False, "error": "No valid workspace files available to package into a ZIP."}
                zip_name = str(args.get("output_filename") or f"{self.ws.name}.zip").strip()
                spec = GeneratedFileSpec(
                    filename=zip_name if zip_name.lower().endswith(".zip") else f"{zip_name}.zip",
                    title=str(args.get("title") or self.ws.name),
                    files=entries,
                    ensure_readme=True,
                )
                rec, art = file_generation_service.create_file(
                    self.db,
                    user_id=self.user_id,
                    spec=spec,
                    conversation_id=self.ws.conversation_id,
                    workspace_id=self.ws.id,
                )
                meta = dict(rec.metadata_json or {})
                meta["workspace_id"] = self.ws.id
                rec.metadata_json = meta
                self.db.commit()
                art = dict(art)
                art["workspace_id"] = self.ws.id
                self.overlay.generated_artifacts.append(art)
                return {
                    "ok": True,
                    "file_id": rec.id,
                    "filename": rec.original_name,
                    "size_bytes": rec.size_bytes,
                    "file_count": meta.get("file_count"),
                    "files": meta.get("files", []),
                    "download_url": art.get("download_url"),
                }

            if name == "generate_document":
                if self.db is None:
                    return {"ok": False, "error": "Database session unavailable for document generation."}
                from pathlib import Path as _Path
                from app.services.file_generation_service import (
                    GeneratedFileSpec,
                    file_generation_service,
                    sanitize_generated_filename,
                )
                raw_filename = str(args.get("filename") or "").strip()
                if not raw_filename:
                    return {"ok": False, "error": "filename is required."}
                safe_name, ext = sanitize_generated_filename(raw_filename)
                if ext not in (".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".txt", ".md", ".json", ".zip"):
                    return {"ok": False, "error": f"Unsupported document format '{ext}'."}

                zip_entries = None
                if ext == ".zip":
                    current = self.overlay.current_files()
                    zip_entries = [{"path": p, "content": c} for p, c in sorted(current.items())]
                    if not zip_entries:
                        return {"ok": False, "error": "No valid workspace files available to package into a ZIP."}

                spec = GeneratedFileSpec(
                    filename=safe_name,
                    content=args.get("content", ""),
                    title=str(args.get("title") or _Path(safe_name).stem),
                    subtitle=str(args.get("subtitle") or f"Workspace: {self.ws.name}"),
                    slides=args.get("slides") if isinstance(args.get("slides"), list) else None,
                    sheets=args.get("sheets") if isinstance(args.get("sheets"), list) else None,
                    columns=args.get("columns") if isinstance(args.get("columns"), list) else None,
                    rows=args.get("rows") if isinstance(args.get("rows"), list) else None,
                    files=zip_entries,
                    ensure_readme=True,
                )
                rec, art = file_generation_service.create_file(
                    self.db,
                    user_id=self.user_id,
                    spec=spec,
                    conversation_id=self.ws.conversation_id,
                    workspace_id=self.ws.id,
                )
                self.overlay.generated_artifacts.append(art)

                staged_path = None
                save_warning = None
                if bool(args.get("save_to_workspace")) and ext in (".md", ".txt", ".csv", ".json"):
                    dest_rel = str(args.get("workspace_path") or safe_name).strip()
                    clean_rel = self._validate_safe_path(dest_rel)
                    existing = self.overlay.current_files()
                    if clean_rel in existing and not bool(args.get("overwrite")):
                        save_warning = (
                            f"Refused to overwrite existing workspace file '{clean_rel}'. "
                            "Request explicit overwrite approval or choose a new filename."
                        )
                    else:
                        text_content = rec.extracted_text or ""
                        if isinstance(args.get("content"), str) and args["content"].strip():
                            text_content = args["content"]
                        elif ext == ".csv":
                            from app.security.file_validation import resolve_user_storage_path
                            p = resolve_user_storage_path(self.user_id, rec.stored_name)
                            if p.exists():
                                text_content = p.read_text(encoding="utf-8", errors="replace")
                        original = self.overlay.base_files.get(clean_rel)
                        action = "update" if original is not None else "create"
                        diff = make_unified_diff(clean_rel, original, text_content)
                        self.overlay.edits[clean_rel] = {
                            "path": clean_rel,
                            "action": action,
                            "language": detect_language(clean_rel),
                            "original_content": original,
                            "updated_content": text_content,
                            "diff": diff,
                            "summary": f"Generated document {safe_name}",
                            "base_hash": (
                                hashlib.sha256(original.encode("utf-8")).hexdigest()
                                if original is not None
                                else None
                            ),
                        }
                        self.overlay.version += 1
                        staged_path = clean_rel

                result = {
                    "ok": True,
                    "file_id": rec.id,
                    "filename": rec.original_name,
                    "mime_type": rec.mime_type,
                    "extension": ext,
                    "size_bytes": rec.size_bytes,
                    "download_url": art.get("download_url"),
                    "preview_url": art.get("preview_url"),
                }
                if staged_path:
                    result["staged_workspace_path"] = staged_path
                if save_warning:
                    result["workspace_warning"] = save_warning
                return result

            if name == "prepare_previews":
                if self.db is None:
                    return {"ok": False, "error": "Database session unavailable for preview preparation."}
                from app.sandbox.preview_manager import preview_manager

                prep = await preview_manager.prepare_workspace_previews(
                    self.db,
                    self.ws,
                    self.user_id,
                    files_override=self.overlay.current_files(),
                )
                self.overlay.previews = list(prep.get("previews") or [])
                return {
                    "ok": True,
                    "docker_available": bool(prep.get("docker_available")),
                    "preview_count": len(self.overlay.previews),
                    "previews": [
                        {
                            "service_name": p.get("service_name"),
                            "runtime": p.get("runtime"),
                            "app_root": p.get("app_root"),
                            "status": p.get("status"),
                            "verified": bool(p.get("verified")),
                            "preview_url": p.get("preview_url"),
                            "container_port": p.get("container_port"),
                        }
                        for p in self.overlay.previews
                    ],
                    "skipped": prep.get("skipped") or [],
                    "note": (
                        "Interactive Live Preview cards are attached to this chat reply. "
                        "Tell the user concisely to click 'Open Preview' (for running services) or "
                        "'Approve & Run' (to launch the service and reveal the clickable preview link). "
                        "Do NOT dump manual terminal instructions or invent localhost URLs."
                        if self.overlay.previews
                        else (
                            "Docker is currently unavailable on the host, so live preview containers cannot be started right now."
                            if not prep.get("docker_available")
                            else "No runnable web/API services with startup commands were detected."
                        )
                    ),
                }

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
