"""Unified tool registry and executor for ASCEN Engine's main AI Chat agent loop.

Wraps ASCEN's existing real, user-scoped services (documents/RAG, datasets,
isolated Docker code sandbox, file generation, image generation, read-only
workspace inspection, and structured `ask_user` clarification) behind clean
ToolDefinition schemas with parallel-read safety classification.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import AscenException
from app.core.logging import redact_secrets
from app.database.models import CodeWorkspace, FileRecord
from app.integrations.base import ToolDefinition
from app.services.data_analysis_service import data_analysis_service
from app.services.document_service import (
    escape_untrusted_attr,
    neutralize_untrusted_body,
)
from app.services.embedding_service import embedding_service
from app.services.file_generation_service import (
    GeneratedFileSpec,
    file_generation_service,
)
from app.services.image_service import image_service
from app.services.workspace_service import workspace_service

# Read-only tools that never mutate state and are safe to execute in parallel via asyncio.gather.
PARALLEL_SAFE_CHAT_TOOLS: frozenset[str] = frozenset(
    {
        "list_attached_files",
        "search_documents",
        "read_document",
        "profile_dataset",
        "ws_list_files",
        "ws_read_file",
        "ws_search_code",
        "ws_find_symbols",
        "ws_get_project_summary",
    }
)


def is_parallel_safe_chat_tool(name: str) -> bool:
    return name in PARALLEL_SAFE_CHAT_TOOLS


def _truncate_payload(data: dict[str, Any], max_chars: int) -> dict[str, Any]:
    raw = json.dumps(data, default=str)
    if len(raw) <= max_chars:
        return data
    trimmed = dict(data)
    if isinstance(trimmed.get("content"), str):
        keep = max(400, max_chars - 500)
        trimmed["content"] = trimmed["content"][:keep] + "\n...[truncated]..."
        trimmed["truncated"] = True
    if isinstance(trimmed.get("matches"), list) and len(json.dumps(trimmed, default=str)) > max_chars:
        trimmed["matches"] = trimmed["matches"][:15]
        trimmed["truncated"] = True
    if isinstance(trimmed.get("chunks"), list) and len(json.dumps(trimmed, default=str)) > max_chars:
        trimmed["chunks"] = trimmed["chunks"][:6]
        trimmed["truncated"] = True
    if isinstance(trimmed.get("files"), list) and len(json.dumps(trimmed, default=str)) > max_chars:
        trimmed["files"] = trimmed["files"][:40]
        trimmed["truncated"] = True
    if len(json.dumps(trimmed, default=str)) > max_chars:
        return {
            "ok": bool(trimmed.get("ok", True)),
            "truncated": True,
            "summary": raw[: max(200, max_chars - 120)],
        }
    return trimmed


BASE_CHAT_TOOL_DEFINITIONS: list[ToolDefinition] = [
    ToolDefinition(
        name="list_attached_files",
        description="List documents, datasets, or media files attached to this message or available in this conversation.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="search_documents",
        description="Search attached documents semantically or lexically for relevant excerpts to ground your answer.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "file_id": {"type": "string", "description": "Optional specific file_id to restrict search."},
                "top_k": {"type": "integer", "description": "Maximum chunks to return (default 5)."},
            },
            "required": ["query"],
        },
    ),
    ToolDefinition(
        name="read_document",
        description="Read a character slice of an attached document's extracted text.",
        parameters={
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "ID of the attached file."},
                "offset": {"type": "integer", "description": "Start character offset (default 0)."},
                "limit": {"type": "integer", "description": "Maximum characters to return (default 4000)."},
            },
            "required": ["file_id"],
        },
    ),
    ToolDefinition(
        name="profile_dataset",
        description="Compute real schema, row count, column statistics, missing counts, and preview rows for an attached CSV/XLSX/JSON dataset.",
        parameters={
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "ID of the dataset file."},
            },
            "required": ["file_id"],
        },
    ),
    ToolDefinition(
        name="query_dataset",
        description="Filter, sort, group, and aggregate an attached CSV/XLSX/JSON dataset accurately using real data.",
        parameters={
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "ID of the dataset file."},
                "filters": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Optional filters: [{column, op, value}].",
                },
                "sort_by": {"type": "string", "description": "Optional column to sort by."},
                "sort_desc": {"type": "boolean", "description": "Sort descending if true."},
                "group_by": {"type": "string", "description": "Optional column to group by."},
                "agg_column": {"type": "string", "description": "Optional numeric column to aggregate."},
                "agg_func": {"type": "string", "description": "Aggregation: count, sum, avg, min, max."},
                "limit": {"type": "integer", "description": "Max rows returned (default 25)."},
            },
            "required": ["file_id"],
        },
    ),
    ToolDefinition(
        name="execute_code",
        description=(
            "Execute a complete, self-contained program inside ASCEN Engine's isolated Docker sandbox "
            "to compute, verify, or demonstrate output. Never runs on the host machine."
        ),
        parameters={
            "type": "object",
            "properties": {
                "language": {
                    "type": "string",
                    "description": "Language id (e.g. python, javascript, typescript, java, c, cpp, go, rust, bash, sql).",
                },
                "filename": {"type": "string", "description": "Source filename (e.g. main.py)."},
                "code": {"type": "string", "description": "Complete runnable source code."},
                "stdin": {"type": "string", "description": "Optional standard input text."},
            },
            "required": ["language", "code"],
        },
    ),
    ToolDefinition(
        name="generate_file",
        description=(
            "Generate a real downloadable file (.pdf, .docx, .pptx, .xlsx, .csv, .txt, .md, .json) "
            "and attach it directly to the assistant response."
        ),
        parameters={
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "Output filename with supported extension."},
                "title": {"type": "string", "description": "Optional document title."},
                "subtitle": {"type": "string", "description": "Optional subtitle."},
                "content": {"type": "string", "description": "Text or Markdown content for PDF/DOCX/MD/TXT/JSON."},
                "columns": {"type": "array", "items": {"type": "string"}, "description": "Headers for CSV/XLSX."},
                "rows": {
                    "type": "array",
                    "items": {"type": "array", "items": {"type": "string"}},
                    "description": "Rows for CSV/XLSX.",
                },
                "slides": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Slides list for PPTX.",
                },
                "sheets": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Sheets list for XLSX.",
                },
            },
            "required": ["filename"],
        },
    ),
    ToolDefinition(
        name="generate_image",
        description="Generate an image using the configured free-tier hosted AI image provider and attach it to the response.",
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Clear visual description of the image to generate."},
                "width": {"type": "integer", "description": "Optional width in pixels (default 768)."},
                "height": {"type": "integer", "description": "Optional height in pixels (default 512)."},
            },
            "required": ["prompt"],
        },
    ),
    ToolDefinition(
        name="ask_user",
        description=(
            "Pause and ask the user a concise clarifying question with selectable options "
            "when essential requirements are genuinely ambiguous. Do not use for trivial questions."
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Clear, concise clarifying question."},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "2 to 5 concise suggested answers the user can click.",
                },
            },
            "required": ["question", "options"],
        },
    ),
]

WORKSPACE_READONLY_CHAT_TOOL_DEFINITIONS: list[ToolDefinition] = [
    ToolDefinition(
        name="ws_get_project_summary",
        description="Get summary, languages, frameworks, entry points, and directory tree of the attached project workspace.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="ws_list_files",
        description="List indexed files in the attached project workspace.",
        parameters={
            "type": "object",
            "properties": {
                "subdir": {"type": "string", "description": "Optional relative subdirectory."},
                "pattern": {"type": "string", "description": "Optional filename pattern."},
                "limit": {"type": "integer", "description": "Max files (default 100)."},
            },
        },
    ),
    ToolDefinition(
        name="ws_read_file",
        description="Read a line-numbered, secret-redacted slice of a file in the attached project workspace.",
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
        name="ws_search_code",
        description="Search literal case-insensitive text across files in the attached project workspace.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Text to search for."},
                "path_glob": {"type": "string", "description": "Optional glob filter."},
                "max_matches": {"type": "integer", "description": "Max matches (default 30)."},
            },
            "required": ["query"],
        },
    ),
    ToolDefinition(
        name="ws_find_symbols",
        description="Search classes, functions, methods, interfaces, or outline symbols in the attached project workspace.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Symbol name query."},
                "path_glob": {"type": "string", "description": "Optional path/glob filter."},
                "kind": {"type": "string", "description": "Optional symbol kind filter."},
                "max_results": {"type": "integer", "description": "Max results (default 30)."},
            },
        },
    ),
]


def build_chat_tool_definitions(
    *,
    has_documents: bool = False,
    has_datasets: bool = False,
    has_workspace: bool = False,
    allow_media: bool = True,
) -> list[ToolDefinition]:
    """Selects relevant tools for the current turn to save input tokens while keeping flexibility."""
    tools: list[ToolDefinition] = []
    doc_only = {"list_attached_files", "search_documents", "read_document"}
    data_only = {"profile_dataset", "query_dataset"}
    media_only = {"generate_image"}

    for td in BASE_CHAT_TOOL_DEFINITIONS:
        if td.name in doc_only and not (has_documents or has_datasets):
            continue
        if td.name in data_only and not has_datasets:
            continue
        if td.name in media_only and not allow_media:
            continue
        tools.append(td)

    if has_workspace:
        tools.extend(WORKSPACE_READONLY_CHAT_TOOL_DEFINITIONS)
    return tools


@dataclass
class ChatToolContext:
    user_id: str
    conversation_id: str
    attached_files: list[FileRecord] = field(default_factory=list)
    workspace: Optional[CodeWorkspace] = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    clarification: Optional[dict[str, Any]] = None
    mcp_bindings: dict[str, tuple[Any, str]] = field(default_factory=dict)


class ChatToolExecutor:
    """Executes main-chat tools with strict per-user scoping, secret redaction, and safe limits."""

    def __init__(
        self,
        db: Session,
        ctx: ChatToolContext,
        *,
        max_output_chars: Optional[int] = None,
    ) -> None:
        self.db = db
        self.ctx = ctx
        self.max_output_chars = int(max_output_chars or get_settings().AGENT_MAX_TOOL_OUTPUT_CHARS)
        self._ws_executor: Any = None

    def _get_ws_executor(self):
        if self.ctx.workspace is None:
            return None
        if self._ws_executor is None:
            from app.agent.workspace_tools import WorkspaceOverlay, WorkspaceToolExecutor

            base_files = workspace_service.read_all_files(self.ctx.workspace)
            overlay = WorkspaceOverlay(base_files=base_files)
            self._ws_executor = WorkspaceToolExecutor(
                self.ctx.workspace,
                overlay,
                user_id=self.ctx.user_id,
                db=self.db,
                ws_service=workspace_service,
                max_output_chars=self.max_output_chars,
            )
        return self._ws_executor

    def _find_user_file(self, file_id: str) -> Optional[FileRecord]:
        fid = str(file_id or "").strip()
        if not fid:
            return None
        for f in self.ctx.attached_files:
            if f.id == fid:
                return f
        return (
            self.db.query(FileRecord)
            .filter(FileRecord.id == fid, FileRecord.user_id == self.ctx.user_id)
            .first()
        )

    def _canonical_key(self, name: str, args: dict[str, Any]) -> str:
        try:
            payload = json.dumps(args or {}, sort_keys=True, default=str)
        except Exception:
            payload = str(args)
        return f"{name}:{payload}"

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        try:
            if name == "list_attached_files":
                items = [
                    {
                        "file_id": f.id,
                        "name": f.original_name,
                        "mime_type": f.mime_type,
                        "size_bytes": f.size_bytes,
                        "has_extracted_text": bool(f.extracted_text),
                    }
                    for f in self.ctx.attached_files
                ]
                return {"ok": True, "count": len(items), "files": items}

            if name == "search_documents":
                query = str(args.get("query") or "").strip()
                if not query:
                    return {"ok": False, "error": "query is required."}
                fid = str(args.get("file_id") or "").strip() or None
                top_k = max(1, min(int(args.get("top_k") or 5), 10))
                file_ids = [fid] if fid else [f.id for f in self.ctx.attached_files]
                if not file_ids:
                    return {"ok": True, "count": 0, "chunks": []}
                # Ensure ownership
                owned_ids = [
                    r.id
                    for r in self.db.query(FileRecord.id)
                    .filter(FileRecord.id.in_(file_ids), FileRecord.user_id == self.ctx.user_id)
                    .all()
                ]
                if not owned_ids:
                    return {"ok": False, "error": "No matching user-owned documents found."}
                hits = await embedding_service.semantic_search(
                    db=self.db,
                    user_id=self.ctx.user_id,
                    query=query,
                    file_ids=owned_ids,
                    top_k=top_k,
                )
                if not hits:
                    # Lightweight lexical fallback over extracted_text
                    q_terms = {t for t in re.findall(r"[a-zA-Z0-9_]{2,}", query.lower())}
                    fallback_hits: list[dict[str, Any]] = []
                    for rec in self.ctx.attached_files:
                        if rec.id not in owned_ids or not rec.extracted_text:
                            continue
                        text = rec.extracted_text
                        for i in range(0, min(len(text), 24000), 700):
                            chunk = text[i : i + 800]
                            low = chunk.lower()
                            score = sum(1 for t in q_terms if t in low)
                            if score > 0:
                                fallback_hits.append(
                                    {
                                        "source_name": escape_untrusted_attr(rec.original_name),
                                        "file_id": rec.id,
                                        "score": float(score),
                                        "content": neutralize_untrusted_body(redact_secrets(chunk)),
                                    }
                                )
                    fallback_hits.sort(key=lambda h: -h["score"])
                    hits = fallback_hits[:top_k]
                else:
                    hits = [
                        {
                            "source_name": escape_untrusted_attr(h.get("source_name") or "document"),
                            "file_id": h.get("file_id"),
                            "page": h.get("page"),
                            "score": float(h.get("score") or 0.0),
                            "content": neutralize_untrusted_body(redact_secrets(str(h.get("content") or ""))),
                        }
                        for h in hits
                    ]
                return _truncate_payload(
                    {"ok": True, "count": len(hits), "chunks": hits, "untrusted_data": True},
                    self.max_output_chars,
                )

            if name == "read_document":
                rec = self._find_user_file(str(args.get("file_id") or ""))
                if not rec:
                    return {"ok": False, "error": "Document not found or inaccessible."}
                offset = max(0, int(args.get("offset") or 0))
                limit = max(200, min(int(args.get("limit") or 4000), self.max_output_chars))
                text = rec.extracted_text or ""
                if not text:
                    return {"ok": False, "error": f"No extracted text available for '{rec.original_name}'."}
                snippet = neutralize_untrusted_body(redact_secrets(text[offset : offset + limit]))
                return _truncate_payload(
                    {
                        "ok": True,
                        "file_id": rec.id,
                        "name": rec.original_name,
                        "offset": offset,
                        "total_chars": len(text),
                        "has_more": (offset + limit) < len(text),
                        "content": snippet,
                        "untrusted_data": True,
                    },
                    self.max_output_chars,
                )

            if name == "profile_dataset":
                rec = self._find_user_file(str(args.get("file_id") or ""))
                if not rec:
                    return {"ok": False, "error": "Dataset file not found or inaccessible."}
                prof = data_analysis_service.profile_dataset(self.db, self.ctx.user_id, rec.id)
                return _truncate_payload({"ok": True, "untrusted_data": True, **prof}, self.max_output_chars)

            if name == "query_dataset":
                rec = self._find_user_file(str(args.get("file_id") or ""))
                if not rec:
                    return {"ok": False, "error": "Dataset file not found or inaccessible."}
                res = data_analysis_service.query_dataset(
                    self.db,
                    self.ctx.user_id,
                    rec.id,
                    filters=list(args.get("filters") or []),
                    sort_by=args.get("sort_by"),
                    sort_desc=bool(args.get("sort_desc", False)),
                    group_by=args.get("group_by"),
                    agg_column=args.get("agg_column"),
                    agg_func=str(args.get("agg_func") or "count"),
                    limit=max(1, min(int(args.get("limit") or 25), 100)),
                )
                return _truncate_payload({"ok": True, "untrusted_data": True, **res}, self.max_output_chars)

            if name == "execute_code":
                from app.sandbox.code_execution_service import code_execution_service

                language = str(args.get("language") or "python").strip().lower()
                code = str(args.get("code") or "")
                if not code.strip():
                    return {"ok": False, "error": "code is required."}
                ext_map = {
                    "python": ".py", "py": ".py",
                    "javascript": ".js", "js": ".js", "node": ".js",
                    "typescript": ".ts", "ts": ".ts",
                    "java": ".java", "c": ".c", "cpp": ".cpp",
                    "go": ".go", "rust": ".rs", "bash": ".sh", "sh": ".sh", "sql": ".sql",
                }
                default_name = f"main{ext_map.get(language, '.txt')}"
                filename = str(args.get("filename") or default_name).strip() or default_name
                stdin_data = args.get("stdin")
                exec_art = await code_execution_service.execute(
                    self.db,
                    user_id=self.ctx.user_id,
                    language=language,
                    files=[{"name": filename, "content": code}],
                    stdin_data=str(stdin_data) if stdin_data is not None else None,
                    conversation_id=self.ctx.conversation_id,
                    prompt_text=f"Tool execution: {filename}",
                    defer_if_stdin_required=True,
                )
                self.ctx.artifacts.append(exec_art)
                return _truncate_payload(
                    {
                        "ok": exec_art.get("status") not in ("failed", "error", "timeout"),
                        "execution_id": exec_art.get("execution_id"),
                        "status": exec_art.get("status"),
                        "exit_code": exec_art.get("exit_code"),
                        "stdout": redact_secrets(str(exec_art.get("stdout") or "")),
                        "stderr": redact_secrets(str(exec_art.get("stderr") or "")),
                        "error_message": exec_art.get("error_message"),
                    },
                    self.max_output_chars,
                )

            if name == "generate_file":
                filename = str(args.get("filename") or "").strip()
                if not filename:
                    return {"ok": False, "error": "filename is required."}
                spec = GeneratedFileSpec(
                    filename=filename,
                    title=str(args.get("title") or ""),
                    subtitle=str(args.get("subtitle") or ""),
                    content=args.get("content") or "",
                    columns=args.get("columns"),
                    rows=args.get("rows"),
                    slides=args.get("slides"),
                    sheets=args.get("sheets"),
                )
                rec, art = file_generation_service.create_file(
                    self.db,
                    user_id=self.ctx.user_id,
                    spec=spec,
                    conversation_id=self.ctx.conversation_id,
                    workspace_id=self.ctx.workspace.id if self.ctx.workspace else None,
                )
                self.ctx.artifacts.append(art)
                return {
                    "ok": True,
                    "file_id": rec.id,
                    "filename": rec.original_name,
                    "size_bytes": rec.size_bytes,
                    "download_url": f"/api/v1/files/{rec.id}/download",
                }

            if name == "generate_image":
                prompt = str(args.get("prompt") or "").strip()
                if not prompt:
                    return {"ok": False, "error": "prompt is required."}
                width = max(256, min(int(args.get("width") or 768), 1024))
                height = max(256, min(int(args.get("height") or 512), 1024))
                img_rec, art = await image_service.generate_artifact(
                    db=self.db,
                    user_id=self.ctx.user_id,
                    prompt=prompt,
                    width=width,
                    height=height,
                )
                self.ctx.artifacts.append(art)
                return {
                    "ok": True,
                    "file_id": img_rec.id,
                    "filename": img_rec.original_name,
                    "width": width,
                    "height": height,
                }

            if name == "ask_user":
                question = str(args.get("question") or "").strip()
                raw_opts = args.get("options") or []
                options = [str(o).strip()[:120] for o in raw_opts if str(o).strip()][:5]
                if not question or len(options) < 2:
                    return {"ok": False, "error": "ask_user requires a question and 2-5 non-empty options."}
                clarif = {
                    "type": "clarification",
                    "question": question[:400],
                    "options": options,
                }
                self.ctx.clarification = clarif
                self.ctx.artifacts.append(clarif)
                return {"ok": True, "paused_for_user": True, "question": question, "options": options}

            if name.startswith("ws_"):
                ws_exec = self._get_ws_executor()
                if ws_exec is None:
                    return {"ok": False, "error": "No project workspace is attached to this conversation."}
                mapped = name[3:]
                if mapped not in (
                    "get_project_summary",
                    "list_files",
                    "read_file",
                    "search_code",
                    "find_symbols",
                ):
                    return {"ok": False, "error": f"Workspace tool '{name}' is not allowed in read-only chat mode."}
                return await ws_exec.execute(mapped, args)

            if name in self.ctx.mcp_bindings:
                from app.services.mcp_client import mcp_client_service

                srv, orig_tool_name = self.ctx.mcp_bindings[name]
                return await mcp_client_service.call_tool(
                    self.db,
                    user_id=self.ctx.user_id,
                    server=srv,
                    original_tool_name=orig_tool_name,
                    arguments=args,
                )

            return {"ok": False, "error": f"Unknown tool: {name}"}

        except AscenException as exc:
            return {"ok": False, "error": redact_secrets(exc.message)}
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")[:300]}


def compact_chat_tool_summary(name: str, args: dict[str, Any], result: dict[str, Any]) -> str:
    if not result.get("ok", True):
        return f"{name} failed: {str(result.get('error') or 'error')[:120]}"
    if name == "list_attached_files":
        return f"Listed {result.get('count', 0)} attached file(s)"
    if name == "search_documents":
        return f"Searched documents for '{str(args.get('query', ''))[:40]}' ({result.get('count', 0)} match(es))"
    if name == "read_document":
        return f"Read {result.get('name', 'document')} (offset {result.get('offset', 0)})"
    if name == "profile_dataset":
        return f"Profiled dataset {result.get('filename', '')} ({result.get('row_count', '?')} rows)"
    if name == "query_dataset":
        return f"Queried dataset ({len(result.get('rows') or [])} row(s))"
    if name == "execute_code":
        return f"Ran {args.get('language', 'code')} in sandbox (status: {result.get('status', 'done')})"
    if name == "generate_file":
        return f"Generated file {result.get('filename', '')}"
    if name == "generate_image":
        return f"Generated image ({result.get('width', '?')}×{result.get('height', '?')})"
    if name == "ask_user":
        return "Paused to ask a clarifying question"
    if name == "ws_get_project_summary":
        return f"Inspected project summary ({result.get('file_count', 0)} files)"
    if name == "ws_list_files":
        return f"Listed {result.get('count', 0)} workspace file(s)"
    if name == "ws_read_file":
        return f"Read {args.get('path', '')} (L{result.get('start_line', 1)}–{result.get('end_line', 0)})"
    if name == "ws_search_code":
        return f"Searched workspace '{str(args.get('query', ''))[:40]}' ({result.get('count', 0)} match(es))"
    if name == "ws_find_symbols":
        return f"Searched symbols '{str(args.get('query', ''))[:40]}' ({result.get('count', 0)} match(es))"
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        label = f"{parts[1]}:{parts[2]}" if len(parts) == 3 else name
        return f"Called MCP tool {label}"
    return f"Executed {name}"
