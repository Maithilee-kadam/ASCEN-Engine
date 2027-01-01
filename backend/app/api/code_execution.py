"""REST API for universal multi-language code execution inside AI Chat."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import ChatCodeExecution, Conversation, Message, User
from app.database.session import get_db
from app.sandbox.chat_interactive_runner import chat_interactive_runner
from app.sandbox.code_execution_service import (
    MAX_EXECUTION_FILES,
    MAX_STDIN_BYTES,
    code_execution_service,
    detect_language,
    format_execution_summary,
    sanitize_source_filename,
)
from app.sandbox.execution_interpreter import classify_program_kind
from app.security.dependencies import get_current_user

router = APIRouter(prefix="/code-execution", tags=["Code Execution"])


class CodeFileInput(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    content: str = Field(max_length=262144)


class TestCaseInput(BaseModel):
    input: str = Field(default="", max_length=65536)
    expected_output: Optional[str] = Field(default=None, max_length=65536)


class CodeExecutionRequest(BaseModel):
    language: Optional[str] = Field(default=None, max_length=40)
    code: Optional[str] = Field(default=None, max_length=262144)
    files: list[CodeFileInput] = Field(default_factory=list, max_length=25)
    entry_file: Optional[str] = Field(default=None, max_length=160)
    stdin_data: Optional[str] = Field(default=None, max_length=65536)
    cli_args: list[str] = Field(default_factory=list, max_length=20)
    expected_output: Optional[str] = Field(default=None, max_length=65536)
    test_cases: list[TestCaseInput] = Field(default_factory=list, max_length=10)
    timeout_seconds: Optional[int] = Field(default=None, ge=1, le=60)
    conversation_id: Optional[str] = Field(default=None, max_length=36)
    message_id: Optional[str] = Field(default=None, max_length=36)
    replace_execution_id: Optional[str] = Field(default=None, max_length=36)
    allow_network: bool = Field(default=False)
    defer_if_stdin_required: bool = Field(default=False)


class CodeStdinRequest(BaseModel):
    input: str = Field(default="", max_length=65536)


def _sse_event(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, default=str)}\n\n"


def _attach_or_update_message_artifact(
    db: Session,
    *,
    user_id: str,
    message_id: Optional[str],
    artifact: dict[str, Any],
    replace_execution_id: Optional[str] = None,
) -> Optional[str]:
    if not message_id:
        return None
    msg = (
        db.query(Message)
        .join(Conversation, Message.conversation_id == Conversation.id)
        .filter(Message.id == message_id, Conversation.user_id == user_id)
        .first()
    )
    if not msg:
        return None
    existing = list(msg.artifacts or [])
    replaced = False
    updated_content: Optional[str] = None
    if replace_execution_id:
        for i, item in enumerate(existing):
            if isinstance(item, dict) and item.get("type") == "code_execution" and item.get("execution_id") == replace_execution_id:
                existing[i] = artifact
                replaced = True
                break
    if not replaced:
        existing.append(artifact)
    msg.artifacts = existing
    # Keep single-execution assistant narrative synchronized with rerun results (fixes stale duration/output summary)
    if replaced and len([a for a in existing if isinstance(a, dict) and a.get("type") == "code_execution"]) == 1:
        updated_content = format_execution_summary(artifact)
        msg.content = updated_content
    db.commit()
    return updated_content


@router.get("/languages")
async def list_supported_languages(
    current_user: User = Depends(get_current_user),
):
    return await code_execution_service.list_languages()


@router.post("/run")
async def run_code(
    payload: CodeExecutionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.conversation_id:
        conv = (
            db.query(Conversation)
            .filter(Conversation.id == payload.conversation_id, Conversation.user_id == current_user.id)
            .first()
        )
        if not conv:
            raise NotFoundError("Conversation not found.")

    artifact = await code_execution_service.execute(
        db,
        user_id=current_user.id,
        language=payload.language,
        code=payload.code,
        files=[f.model_dump() for f in payload.files] if payload.files else None,
        entry_file=payload.entry_file,
        stdin_data=payload.stdin_data,
        cli_args=payload.cli_args or None,
        expected_output=payload.expected_output,
        test_cases=[tc.model_dump() for tc in payload.test_cases] if payload.test_cases else None,
        timeout_seconds=payload.timeout_seconds,
        conversation_id=payload.conversation_id,
        message_id=payload.message_id,
        allow_network=payload.allow_network,
        defer_if_stdin_required=payload.defer_if_stdin_required,
    )
    updated_content = _attach_or_update_message_artifact(
        db,
        user_id=current_user.id,
        message_id=payload.message_id,
        artifact=artifact,
        replace_execution_id=payload.replace_execution_id,
    )
    if updated_content is not None:
        return {**artifact, "message_content": updated_content}
    return artifact


@router.post("/run/stream")
async def run_code_stream(
    payload: CodeExecutionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """SSE live execution stream for AI Chat code blocks.

    For Python without pre-supplied stdin/test_cases, launches an interactive
    isolated Docker session that emits `input_request` ONLY when the running
    program actually executes `input()` at runtime.
    All other cases fall back cleanly to `code_execution_service.execute()`.
    """
    if payload.conversation_id:
        conv = (
            db.query(Conversation)
            .filter(Conversation.id == payload.conversation_id, Conversation.user_id == current_user.id)
            .first()
        )
        if not conv:
            raise NotFoundError("Conversation not found.")

    raw_files: dict[str, str] = {}
    if payload.files:
        for f in payload.files:
            raw_files[str(f.name)] = str(f.content)

    detected_id = detect_language(
        explicit_language=payload.language,
        filenames=list(raw_files.keys()) if raw_files else None,
        code=payload.code or "\n".join(raw_files.values()),
        registry=code_execution_service.registry,
    )
    use_interactive_python = (
        detected_id == "python"
        and payload.stdin_data is None
        and not payload.test_cases
        and not payload.allow_network
    )

    if not use_interactive_python:
        batch_exec_id = str(uuid.uuid4())
        batch_adapter = code_execution_service.registry.resolve(detected_id) if detected_id else None
        batch_files = (
            [{"name": str(f.name), "content": str(f.content)} for f in payload.files]
            if payload.files
            else ([{"name": batch_adapter.default_filename if batch_adapter else "main.txt", "content": payload.code}] if payload.code else [])
        )
        batch_entry = payload.entry_file or (batch_files[0]["name"] if batch_files else None)

        async def _batch_sse():
            yield _sse_event(
                "start",
                {
                    "mode": "batch",
                    "execution_id": batch_exec_id,
                    "language": detected_id,
                    "language_label": batch_adapter.label if batch_adapter else (detected_id or "Code"),
                    "files": batch_files,
                    "entry_file": batch_entry,
                    "isolated": True,
                    "status": "running",
                },
            )
            try:
                artifact = await code_execution_service.execute(
                    db,
                    user_id=current_user.id,
                    language=payload.language,
                    code=payload.code,
                    files=[f.model_dump() for f in payload.files] if payload.files else None,
                    entry_file=payload.entry_file,
                    stdin_data=payload.stdin_data,
                    cli_args=payload.cli_args or None,
                    expected_output=payload.expected_output,
                    test_cases=[tc.model_dump() for tc in payload.test_cases] if payload.test_cases else None,
                    timeout_seconds=payload.timeout_seconds,
                    conversation_id=payload.conversation_id,
                    message_id=payload.message_id,
                    allow_network=payload.allow_network,
                    defer_if_stdin_required=False,
                )
                updated_content = _attach_or_update_message_artifact(
                    db,
                    user_id=current_user.id,
                    message_id=payload.message_id,
                    artifact=artifact,
                    replace_execution_id=payload.replace_execution_id,
                )
                if artifact.get("stdout"):
                    yield _sse_event("stdout", {"execution_id": artifact.get("execution_id"), "delta": artifact["stdout"]})
                if artifact.get("stderr"):
                    yield _sse_event("stderr", {"execution_id": artifact.get("execution_id"), "delta": artifact["stderr"]})
                done_payload = {**artifact, "message_content": updated_content} if updated_content is not None else artifact
                yield _sse_event("done", done_payload)
            except Exception as exc:
                yield _sse_event("error", {"error": str(exc) or "Code execution failed."})

        return StreamingResponse(
            _batch_sse(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    adapter = code_execution_service.registry.get("python")
    if not raw_files:
        if not payload.code or not payload.code.strip():
            raise ValidationError("No source code provided for execution.")
        raw_files = {adapter.default_filename: payload.code}
    if len(raw_files) > MAX_EXECUTION_FILES:
        raise ValidationError(f"Maximum {MAX_EXECUTION_FILES} source files allowed per execution.")

    sanitized_files: dict[str, str] = {}
    for idx, (raw_name, content) in enumerate(raw_files.items()):
        fallback = adapter.default_filename if idx == 0 else f"file_{idx + 1}{adapter.extensions[0]}"
        sanitized_files[sanitize_source_filename(raw_name, fallback)] = content

    clean_cli_args = [str(a)[:256] for a in (payload.cli_args or []) if a is not None and "\x00" not in str(a)][:20]

    # Reuse existing policy, service detection, Docker availability, and local image checks
    policy_err = code_execution_service._validate_policy(files=sanitized_files, allow_network=False)
    prepared = adapter.prepare_sources(sanitized_files, payload.entry_file)
    program_info = classify_program_kind(adapter.id, sanitized_files, needs_stdin=adapter.detects_stdin_usage(sanitized_files))
    avail = await code_execution_service.runner.detect_availability_async()
    local_images = await code_execution_service.runner.list_local_images_async() if avail.get("available") else None

    if (
        policy_err
        or program_info.get("service")
        or not avail.get("available")
        or not adapter.image
        or (local_images is not None and adapter.image not in local_images)
    ):
        async def _guard_sse():
            artifact = await code_execution_service.execute(
                db,
                user_id=current_user.id,
                language="python",
                files=[{"name": k, "content": v} for k, v in sanitized_files.items()],
                entry_file=payload.entry_file,
                cli_args=clean_cli_args or None,
                expected_output=payload.expected_output,
                timeout_seconds=payload.timeout_seconds,
                conversation_id=payload.conversation_id,
                message_id=payload.message_id,
                allow_network=False,
                defer_if_stdin_required=False,
            )
            updated_content = _attach_or_update_message_artifact(
                db,
                user_id=current_user.id,
                message_id=payload.message_id,
                artifact=artifact,
                replace_execution_id=payload.replace_execution_id,
            )
            yield _sse_event("start", {"mode": "batch", "execution_id": artifact.get("execution_id"), "language": "python"})
            done_payload = {**artifact, "message_content": updated_content} if updated_content is not None else artifact
            yield _sse_event("done", done_payload)

        return StreamingResponse(
            _guard_sse(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    exec_id = str(uuid.uuid4())
    file_list_for_db = [{"name": k, "content": v} for k, v in sanitized_files.items()]
    profile = adapter.resource_profile
    run_timeout = max(1, min(int(payload.timeout_seconds or profile.run_timeout_seconds), 60))

    row = ChatCodeExecution(
        id=exec_id,
        user_id=current_user.id,
        conversation_id=payload.conversation_id,
        message_id=payload.message_id,
        language=adapter.id,
        language_label=adapter.label,
        runtime_id=adapter.runtime_id,
        runtime_version=code_execution_service._version_cache.get(adapter.id),
        image=adapter.image,
        files_json=file_list_for_db,
        entry_file=prepared.entry_file,
        stdin_data=None,
        status="running",
        compile_status="not_applicable",
        isolated=True,
        network_enabled=False,
        needs_input=False,
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    async def _interactive_sse():
        final_result: Optional[dict[str, Any]] = None
        persisted = False

        def _persist_result(res: dict[str, Any]) -> tuple[dict[str, Any], Optional[str]]:
            received = res.get("received_inputs") or []
            row.status = str(res.get("status") or "error")
            row.stdout = str(res.get("stdout") or "")
            row.stderr = str(res.get("stderr") or "")
            row.stdout_truncated = bool(res.get("stdout_truncated"))
            row.stderr_truncated = bool(res.get("stderr_truncated"))
            row.timed_out = bool(res.get("timed_out"))
            row.exit_code = res.get("exit_code")
            row.isolated = bool(res.get("isolated", True))
            row.network_enabled = False
            row.duration_ms = int(res.get("duration_ms") or 0)
            row.error_message = res.get("error_message")
            row.needs_input = bool(res.get("needs_input"))
            row.stdin_data = "\n".join(received) if received else None
            row.completed_at = datetime.now(timezone.utc)
            code_execution_service._finalize_interpretation(
                row,
                files=sanitized_files,
                cli_args=clean_cli_args,
                expected_output=payload.expected_output,
                output_files=res.get("output_files") or [],
                program_info=program_info,
            )
            db.commit()
            db.refresh(row)
            artifact = code_execution_service.serialize_record(row)
            updated_content = _attach_or_update_message_artifact(
                db,
                user_id=current_user.id,
                message_id=payload.message_id,
                artifact=artifact,
                replace_execution_id=payload.replace_execution_id,
            )
            return artifact, updated_content

        try:
            yield _sse_event(
                "start",
                {
                    "mode": "interactive",
                    "execution_id": exec_id,
                    "language": adapter.id,
                    "language_label": adapter.label,
                    "runtime_version": row.runtime_version,
                    "files": file_list_for_db,
                    "entry_file": prepared.entry_file,
                    "isolated": True,
                    "status": "running",
                },
            )
            try:
                async for evt in chat_interactive_runner.stream_python_execution(
                    user_id=current_user.id,
                    exec_id=exec_id,
                    adapter=adapter,
                    sanitized_files=sanitized_files,
                    prepared=prepared,
                    cli_args=clean_cli_args,
                    run_timeout=run_timeout,
                ):
                    etype = evt.get("type")
                    if etype in ("stdout", "stderr"):
                        yield _sse_event(etype, {"execution_id": exec_id, "delta": evt.get("delta", "")})
                    elif etype == "input_request":
                        yield _sse_event(
                            "input_request",
                            {
                                "execution_id": exec_id,
                                "prompt": evt.get("prompt", ""),
                                "input_seq": evt.get("input_seq", 1),
                            },
                        )
                    elif etype == "final":
                        final_result = evt.get("result") or {}
            except Exception:
                if final_result is None:
                    final_result = {
                        "status": "error",
                        "isolated": False,
                        "network_enabled": False,
                        "exit_code": None,
                        "stdout": "",
                        "stderr": "",
                        "stdout_truncated": False,
                        "stderr_truncated": False,
                        "timed_out": False,
                        "duration_ms": 0,
                        "error_message": "Interactive execution stream ended unexpectedly.",
                        "received_inputs": [],
                        "needs_input": False,
                        "output_files": [],
                    }

            res = final_result or {
                "status": "cancelled",
                "isolated": True,
                "network_enabled": False,
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "stdout_truncated": False,
                "stderr_truncated": False,
                "timed_out": False,
                "duration_ms": 0,
                "error_message": "Execution stopped before completion.",
                "received_inputs": [],
                "needs_input": False,
                "output_files": [],
            }
            try:
                artifact, updated_content = _persist_result(res)
                persisted = True
                done_payload = {**artifact, "message_content": updated_content} if updated_content is not None else artifact
                yield _sse_event("done", done_payload)
            except Exception:
                persisted = True
                db.rollback()
                yield _sse_event("error", {"execution_id": exec_id, "error": "Could not finalize execution record."})
        finally:
            if not persisted:
                try:
                    _persist_result(
                        final_result
                        or {
                            "status": "cancelled",
                            "isolated": True,
                            "network_enabled": False,
                            "exit_code": None,
                            "stdout": "",
                            "stderr": "",
                            "stdout_truncated": False,
                            "stderr_truncated": False,
                            "timed_out": False,
                            "duration_ms": 0,
                            "error_message": "Execution stopped before completion.",
                            "received_inputs": [],
                            "needs_input": False,
                            "output_files": [],
                        }
                    )
                except Exception:
                    db.rollback()

    return StreamingResponse(
        _interactive_sse(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/{execution_id}/stdin")
async def submit_execution_stdin(
    execution_id: str,
    payload: CodeStdinRequest,
    current_user: User = Depends(get_current_user),
):
    return await chat_interactive_runner.submit_input(
        user_id=current_user.id,
        execution_id=execution_id,
        value=payload.input,
    )


@router.get("/history")
def list_execution_history(
    conversation_id: Optional[str] = Query(default=None, max_length=36),
    limit: int = Query(default=30, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {
        "executions": code_execution_service.list_history(
            db,
            user_id=current_user.id,
            conversation_id=conversation_id,
            limit=limit,
        )
    }


@router.get("/{execution_id}")
def get_execution_detail(
    execution_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = code_execution_service.get_execution(db, user_id=current_user.id, execution_id=execution_id)
    return code_execution_service.serialize_record(row)


@router.post("/{execution_id}/cancel")
async def cancel_execution(
    execution_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cancelled_live = await chat_interactive_runner.cancel_session(
        user_id=current_user.id, execution_id=execution_id
    )
    if cancelled_live:
        row = code_execution_service.get_execution(db, user_id=current_user.id, execution_id=execution_id)
        if row.status == "running":
            row.status = "cancelled"
            row.error_message = row.error_message or "Execution cancelled by user."
            row.completed_at = row.completed_at or datetime.now(timezone.utc)
            db.commit()
            db.refresh(row)
        return code_execution_service.serialize_record(row)
    return await code_execution_service.cancel(db, user_id=current_user.id, execution_id=execution_id)
