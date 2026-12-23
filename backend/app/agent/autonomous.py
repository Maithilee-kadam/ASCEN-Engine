import asyncio
import base64
from typing import Any, Optional
from sqlalchemy.orm import Session
from app.agent.planner import PlannedStep, task_planner
from app.agent.project_builder import (
    detect_project_stack,
    parse_multi_file_output,
    save_project_bundle,
    verify_project_files,
)
from app.agent.task_failover import (
    SafeFileStaging,
    TaskFailoverEngine,
    default_output_validator,
    task_failover,
)
from app.sandbox.project_verifier import project_verifier
from app.sandbox.universal_verifier import (
    render_verification_report_markdown,
    universal_verifier,
)
from app.agent.tools import (
    AgentToolRegistry,
    agent_tools,
    extract_code_blocks,
    is_website_goal,
)
from app.core.exceptions import (
    ApprovalRequiredError,
    AscenException,
    NotFoundError,
    TaskCancelledError,
)
from app.database.models import FileRecord, Task
from app.integrations.base import ChatMessage
from app.router.omni_router import OmniRouter, RouteAttemptEvent, omni_router
from app.schemas.agent import (
    AgentGoalFileArtifact,
    AgentGoalResponse,
    AgentGoalStepSummary,
)
from app.services.rendering_service import rendering_service
from app.tasks.events import task_event_bus
from app.tasks.executor import task_executor
from app.tasks.manager import task_manager

AGENT_SYSTEM_PROMPT = (
    "You are ASCEN Engine's autonomous software and planning agent. "
    "Produce complete, accurate, self-contained deliverables without placeholders "
    "or TODO comments. When generating HTML websites, return the complete HTML5 document "
    "inside a single ```html fenced code block with embedded CSS and clean JavaScript."
)


def _to_file_artifact(record: FileRecord) -> AgentGoalFileArtifact:
    return AgentGoalFileArtifact(
        file_id=record.id,
        name=record.original_name,
        mime_type=record.mime_type,
        size_bytes=record.size_bytes,
        url=f"/api/v1/files/{record.id}/download",
    )


class AutonomousAgentEngine:
    """End-to-end autonomous goal runner:
    understand -> decompose DAG -> execute parallel/sequential steps with real tools ->
    checkpoint progress -> verify real saved outputs -> gate sensitive actions -> aggregate report.
    """

    def __init__(
        self,
        router: Optional[OmniRouter] = None,
        tools: Optional[AgentToolRegistry] = None,
        failover: Optional[TaskFailoverEngine] = None,
    ) -> None:
        self.router = router or omni_router
        self.tools = tools or agent_tools
        self.failover = failover or TaskFailoverEngine(router=self.router)

    async def run_goal(
        self,
        db: Session,
        *,
        user_id: str,
        goal: str,
        project_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        generate_assets: bool = True,
        dry_run: bool = False,
    ) -> AgentGoalResponse:
        cleaned_goal = (goal or "").strip()
        steps: list[PlannedStep] = task_planner.build_goal_plan(
            cleaned_goal,
            generate_assets=generate_assets,
        )

        # Persist parent goal task & subtask DAG in SQLite
        parent_task = task_manager.create_task(
            db,
            user_id=user_id,
            title=f"Goal: {cleaned_goal[:120]}",
            description=cleaned_goal,
            task_type="autonomous_goal",
            priority=1,
            project_id=project_id,
            conversation_id=conversation_id,
            context_json={"dry_run": dry_run, "generate_assets": generate_assets},
        )

        key_to_task: dict[str, Task] = {}
        task_to_key: dict[str, str] = {}
        subtasks: list[Task] = []

        for step in steps:
            dep_ids = [key_to_task[d].id for d in step.depends_on if d in key_to_task]
            sub = task_manager.create_task(
                db,
                user_id=user_id,
                title=step.title,
                description=step.description,
                task_type=step.capability,
                priority=step.priority,
                project_id=project_id,
                conversation_id=conversation_id,
                parent_task_id=parent_task.id,
                dependencies=dep_ids,
                context_json={"key": step.key, "tool": step.tool},
                requires_approval=step.requires_approval,
            )
            key_to_task[step.key] = sub
            task_to_key[sub.id] = step.key
            subtasks.append(sub)

        await task_event_bus.broadcast(
            user_id,
            "plan_created",
            {
                "parent_task_id": parent_task.id,
                "steps": [
                    {
                        "task_id": s.id,
                        "key": task_to_key[s.id],
                        "title": s.title,
                        "type": s.task_type,
                        "tool": (s.context_json or {}).get("tool"),
                        "requires_approval": s.requires_approval,
                        "depends_on": s.dependencies,
                    }
                    for s in subtasks
                ],
            },
        )

        if dry_run:
            return self._build_response(parent_task, subtasks, [], None, None, "Plan created (dry run; no tasks executed).")

        await task_manager.update_status(
            db,
            parent_task,
            "running",
            progress=5,
            event_message=f"Starting autonomous execution ({len(subtasks)} steps).",
        )

        db_lock = asyncio.Lock()
        saved_files: list[FileRecord] = []
        verification_result: Optional[dict[str, Any]] = None
        html_preview: Optional[str] = None
        bundle_artifacts: list[dict[str, Any]] = []
        hero_image_record: Optional[FileRecord] = None
        primary_deliverable_file: Optional[FileRecord] = None
        awaiting_approval_ids: list[str] = []
        staging = SafeFileStaging()
        plan_snapshot = [
            {"task_id": s.id, "key": task_to_key[s.id], "title": s.title, "depends_on": s.dependencies or []}
            for s in subtasks
        ]
        completed_keys: list[str] = []

        # Separate non-approval runnable subtasks from approval-gated external actions
        runnable_subtasks = [s for s in subtasks if not (s.requires_approval and not s.approved)]
        gated_subtasks = [s for s in subtasks if s.requires_approval and not s.approved]
        for gs in gated_subtasks:
            awaiting_approval_ids.append(gs.id)
            task_manager.add_history(
                db,
                task_id=gs.id,
                event_type="awaiting_approval",
                status="pending",
                message="Paused: explicit user approval required before external action.",
            )

        async def _execute_step(
            task_obj: Task, dep_context: dict[str, str]
        ) -> tuple[str, dict[str, Any]]:
            nonlocal hero_image_record, primary_deliverable_file, verification_result, html_preview, bundle_artifacts
            step_key = task_to_key.get(task_obj.id, "")
            tool_name = (task_obj.context_json or {}).get("tool")

            async def _on_attempt(event: RouteAttemptEvent) -> None:
                async with db_lock:
                    task_manager.add_history(
                        db,
                        task_id=task_obj.id,
                        event_type=f"route_{event.status}",
                        status=task_obj.status,
                        message=event.detail,
                        provider_internal=event.provider,
                        model_internal=event.model_id,
                        attempt=event.attempt,
                        latency_ms=event.latency_ms,
                    )

            # 1. Image asset generation tool (non-fatal optional asset; never fake!)
            if tool_name == "generate_image":
                try:
                    img_rec = await self.tools.generate_image(
                        db=db,
                        user_id=user_id,
                        prompt=task_obj.description,
                        width=768,
                        height=512,
                        project_id=project_id,
                    )
                    async with db_lock:
                        hero_image_record = img_rec
                        saved_files.append(img_rec)
                        task_obj.checkpoint_json = {
                            "tool": "generate_image",
                            "file_id": img_rec.id,
                            "bytes": img_rec.size_bytes,
                            "verified": True,
                        }
                        db.commit()
                    return (
                        f"Generated hero image asset: {img_rec.original_name} ({img_rec.size_bytes} bytes).",
                        {"file_id": img_rec.id, "url": f"/api/v1/files/{img_rec.id}/download"},
                    )
                except AscenException as exc:
                    async with db_lock:
                        task_obj.checkpoint_json = {
                            "tool": "generate_image",
                            "skipped_asset": True,
                            "reason": exc.message,
                        }
                        db.commit()
                    return (
                        f"Image asset generation unavailable ({exc.message}); continuing without generated hero image.",
                        {"asset_available": False},
                    )

            # 2b. Parse, verify, optionally repair, and package a multi-file project bundle
            if tool_name == "save_verify_project":
                stack = detect_project_stack(cleaned_goal)
                merged_files: dict[str, str] = dict(staging.files)
                for dep_id, dep_text in dep_context.items():
                    if not dep_text:
                        continue
                    extracted = parse_multi_file_output(dep_text, strip_root_prefix=stack["slug"])
                    staging.stage_and_merge(
                        task_id=dep_id,
                        candidate_files=extracted,
                        allow_overwrite_other_task=False,
                    )
                merged_files = dict(staging.files)

                if not merged_files:
                    raise AscenException(
                        "Project build steps did not produce structured files (=== FILE: path ===).",
                        status_code=500,
                        error_code="empty_project_output",
                    )

                report = await universal_verifier.verify(
                    user_id=user_id,
                    files=merged_files,
                    project_name=stack["slug"],
                    workspace_dir=None,
                    allow_network=False,
                )
                repaired = False
                max_repair_attempts = 2
                repair_attempts = 0

                # Bounded AI repair loop routed through TaskFailoverEngine
                # (never removes failing tests or weakens verification!)
                while not report["passed"] and report["issues"] and repair_attempts < max_repair_attempts:
                    repair_attempts += 1
                    existing_list = "\n".join(f"- {p}" for p in sorted(merged_files.keys()))
                    issue_lines = "\n".join(f"- {i}" for i in report["issues"][:12])
                    exec_errs = "\n".join(
                        f"- [{l.get('stage')}] {l.get('stderr') or l.get('error_message')}"
                        for l in (report.get("execution_logs") or [])
                        if l.get("status") in ("failed", "timeout", "error")
                    )
                    repair_prompt = (
                        f"Fix the following verification failures for '{cleaned_goal}' "
                        f"(repair attempt {repair_attempts}/{max_repair_attempts}).\n\n"
                        f"Failed checks:\n{issue_lines}\n"
                        + (f"\nExecution errors:\n{exec_errs}\n" if exec_errs else "")
                        + f"\nFiles currently generated:\n{existing_list}\n\n"
                        "Output ONLY the new or corrected complete files using:\n"
                        "=== FILE: relative/path.ext ===\n"
                        "```lang\n<complete code>\n```\n"
                        "NEVER remove failing tests or weaken checks. Do NOT use CDN React/Babel imports. "
                        "Ensure relative imports resolve and configs are valid. No TODOs."
                    )
                    try:
                        fix_resp = await self.failover.execute_step_with_failover(
                            db=db,
                            task_obj=task_obj,
                            parent_task=parent_task,
                            user_id=user_id,
                            capability="code",
                            system_prompt=AGENT_SYSTEM_PROMPT,
                            user_prompt=repair_prompt,
                            original_request=cleaned_goal,
                            plan_steps=plan_snapshot,
                            completed_subtasks=list(completed_keys),
                            remaining_work=["save_verify_project"],
                            staging=staging,
                            max_tokens=8000,
                            output_validator=lambda txt: default_output_validator(txt, expect_files=True),
                        )
                        fixed_files = parse_multi_file_output(
                            fix_resp.content, strip_root_prefix=stack["slug"]
                        )
                        if fixed_files:
                            staging.stage_and_merge(
                                task_id=f"{task_obj.id}:repair:{repair_attempts}",
                                candidate_files=fixed_files,
                                allow_overwrite_other_task=True,
                            )
                            merged_files = dict(staging.files)
                            report = await universal_verifier.verify(
                                user_id=user_id,
                                files=merged_files,
                                project_name=stack["slug"],
                                workspace_dir=None,
                                allow_network=False,
                            )
                            repaired = True
                        else:
                            break
                    except AscenException:
                        break

                # Package VERIFICATION_REPORT.md alongside preserved generated files
                bundle_files = dict(merged_files)
                bundle_files["VERIFICATION_REPORT.md"] = render_verification_report_markdown(report)

                zip_rec, bundle_art = save_project_bundle(
                    db,
                    user_id=user_id,
                    project_slug=stack["slug"],
                    files=bundle_files,
                    verification=report,
                    project_id=project_id,
                )
                async with db_lock:
                    saved_files.append(zip_rec)
                    primary_deliverable_file = zip_rec
                    bundle_artifacts.append(bundle_art)
                    verification_result = report
                    task_obj.checkpoint_json = {
                        "tool": "save_verify_project",
                        "file_id": zip_rec.id,
                        "file_count": len(bundle_files),
                        "repaired": repaired,
                        "repair_attempts": repair_attempts,
                        "overall_status": report["overall_status"],
                        "verification_passed": report["passed"],
                    }
                    db.commit()

                passed_cnt = sum(1 for c in report["checks"] if c["passed"])
                total_cnt = len(report["checks"])
                summary_line = (
                    f"Packaged {len(bundle_files)} files (including VERIFICATION_REPORT.md) into {zip_rec.original_name} "
                    f"({zip_rec.size_bytes} bytes). Status: {report['overall_status']} ({passed_cnt}/{total_cnt} checks passed)."
                )
                if report.get("not_executed_reasons"):
                    summary_line += "\nNotes: " + " ".join(report["not_executed_reasons"])
                return summary_line, {
                    "file_id": zip_rec.id,
                    "file_count": len(bundle_files),
                    "verification": report,
                }

            # 2. Save real artifacts to user-scoped disk storage
            if tool_name == "write_file":
                source_text = "\n\n".join(dep_context.values()).strip()
                if not source_text:
                    raise AscenException(
                        "Previous build step produced no content to save.",
                        status_code=500,
                        error_code="empty_deliverable",
                    )
                blocks = extract_code_blocks(source_text)
                written: list[FileRecord] = []

                if is_website_goal(cleaned_goal):
                    html_blocks = blocks.get("html") or []
                    # Prefer the longest complete HTML block containing </html>
                    complete_blocks = [b for b in html_blocks if "</html>" in b.lower() and "<body" in b.lower()]
                    if complete_blocks:
                        html_body = max(complete_blocks, key=len)
                    elif html_blocks:
                        html_body = max(html_blocks, key=len)
                    elif "<html" in source_text.lower():
                        html_body = source_text
                    else:
                        html_body = ""
                    if not html_body:
                        raise AscenException(
                            "Website build step did not produce valid HTML content.",
                            status_code=500,
                            error_code="missing_html_output",
                        )
                    rec_html = self.tools.write_file(
                        db,
                        user_id=user_id,
                        filename="index.html",
                        content=html_body,
                        project_id=project_id,
                    )
                    written.append(rec_html)
                    primary_deliverable_file = rec_html
                    html_preview = self._to_preview(
                        db, user_id=user_id, html_body=html_body, files=saved_files + written, title="Portfolio Preview"
                    )

                    # Save companion CSS/JS if emitted separately
                    if blocks.get("css"):
                        written.append(
                            self.tools.write_file(
                                db, user_id=user_id, filename="styles.css", content=blocks["css"][0], project_id=project_id
                            )
                        )
                    if blocks.get("js") or blocks.get("javascript"):
                        js_src = (blocks.get("js") or blocks.get("javascript"))[0]
                        written.append(
                            self.tools.write_file(
                                db, user_id=user_id, filename="script.js", content=js_src, project_id=project_id
                            )
                        )

                    readme = (
                        f"# {cleaned_goal}\n\n"
                        "Generated autonomously by ASCEN Engine.\n\n"
                        "## Files\n" + "\n".join(f"- `{f.original_name}` ({f.size_bytes} bytes)" for f in written)
                    )
                    written.append(
                        self.tools.write_file(
                            db, user_id=user_id, filename="README.md", content=readme, project_id=project_id
                        )
                    )
                else:
                    filename = "deliverable.md"
                    content = source_text
                    if blocks.get("html"):
                        filename = "output.html"
                        content = blocks["html"][0]
                        html_preview = rendering_service.build_preview_document(content, title="Output Preview")
                    elif blocks.get("python"):
                        filename = "output.txt"
                        content = blocks["python"][0]
                    rec_out = self.tools.write_file(
                        db, user_id=user_id, filename=filename, content=content, project_id=project_id
                    )
                    written.append(rec_out)
                    primary_deliverable_file = rec_out

                saved_files.extend(written)
                checkpoint = {
                    "tool": "write_file",
                    "files": [{"file_id": f.id, "name": f.original_name, "bytes": f.size_bytes} for f in written],
                }
                task_obj.checkpoint_json = checkpoint
                db.commit()
                return (
                    "Saved files: " + ", ".join(f"{f.original_name} ({f.size_bytes} bytes)" for f in written),
                    checkpoint,
                )

            # 3. Verify actual saved file on disk (with 1 targeted autonomous repair attempt
            #    if HTML structure check fails; NEVER claim done without passing verification!)
            if tool_name == "verify_html":
                if not primary_deliverable_file:
                    raise AscenException(
                        "Verification failed: no saved deliverable file exists on disk.",
                        status_code=500,
                        error_code="verification_failed",
                    )
                report = self.tools.verify_saved_html(
                    db,
                    user_id=user_id,
                    file_id=primary_deliverable_file.id,
                )
                repaired = False
                if not report.passed and is_website_goal(cleaned_goal):
                    try:
                        _, broken_bytes = self.tools.read_file(
                            db, user_id=user_id, file_id=primary_deliverable_file.id
                        )
                        repair_prompt = (
                            "Fix this HTML5 file so it is a complete, valid, responsive document "
                            "with <!DOCTYPE html>, <html>, <head>, <title>, <meta name='viewport'>, "
                            "closed <style>, full <body> content, </body>, and </html>. "
                            f"Validator issues: {'; '.join(report.issues)}. "
                            "Return ONLY the fixed complete HTML inside a single ```html code block.\n\n"
                            + broken_bytes.decode("utf-8", errors="replace")[:4000]
                        )
                        fix_resp = await self.router.route_chat(
                            db=db,
                            messages=[
                                ChatMessage(role="system", content=AGENT_SYSTEM_PROMPT),
                                ChatMessage(role="user", content=repair_prompt),
                            ],
                            capability="code",
                            user_id=user_id,
                            max_tokens=5000,
                            on_attempt=_on_attempt,
                        )
                        fix_blocks = extract_code_blocks(fix_resp.content).get("html") or []
                        if fix_blocks:
                            fixed_html = max(fix_blocks, key=len)
                            fixed_rec = self.tools.write_file(
                                db,
                                user_id=user_id,
                                filename="index.html",
                                content=fixed_html,
                                project_id=project_id,
                            )
                            primary_deliverable_file = fixed_rec
                            saved_files.append(fixed_rec)
                            html_preview = self._to_preview(
                                db, user_id=user_id, html_body=fixed_html, files=saved_files, title="Portfolio Preview"
                            )
                            report = self.tools.verify_saved_html(
                                db, user_id=user_id, file_id=fixed_rec.id
                            )
                            repaired = True
                    except AscenException:
                        pass

                verification_result = report.to_dict()
                task_obj.checkpoint_json = {
                    "tool": "verify_html",
                    "file_id": primary_deliverable_file.id,
                    "verification": verification_result,
                    "repaired": repaired,
                }
                db.commit()
                if not report.passed:
                    raise AscenException(
                        "Output verification failed: " + "; ".join(report.issues[:3]),
                        status_code=500,
                        error_code="verification_failed",
                    )
                summary_line = (
                    f"Verified {primary_deliverable_file.original_name}: "
                    f"{sum(1 for c in report.checks if c['passed'])}/{len(report.checks)} checks passed."
                )
                return summary_line, verification_result

            # 4. LLM-backed reasoning / code step routed through TaskFailoverEngine
            #    with pre-attempt persistent checkpoints, validation, and context forwarding
            ctx_parts = [v for v in dep_context.values() if v]
            prompt_text = task_obj.description
            if ctx_parts:
                prompt_text = (
                    "[Context from previous verified steps]\n"
                    + "\n\n".join(ctx_parts)
                    + f"\n\n[Current step]\n{task_obj.description}"
                )
            cap = task_obj.task_type if task_obj.task_type in ("chat", "reasoning", "code", "vision") else "chat"
            token_budget = 8000 if step_key in ("build_backend", "build_frontend", "build_project") else (5000 if cap == "code" else 1800)
            expect_files = step_key in ("build_backend", "build_frontend", "build_project", "build_docs")
            remaining_keys = [
                k for k in task_to_key.values() if k not in completed_keys and k != step_key
            ]
            response = await self.failover.execute_step_with_failover(
                db=db,
                task_obj=task_obj,
                parent_task=parent_task,
                user_id=user_id,
                capability=cap,
                system_prompt=AGENT_SYSTEM_PROMPT,
                user_prompt=prompt_text,
                original_request=cleaned_goal,
                plan_steps=plan_snapshot,
                completed_subtasks=list(completed_keys),
                remaining_work=remaining_keys,
                staging=staging,
                max_tokens=token_budget,
                output_validator=(lambda txt: default_output_validator(txt, expect_files=expect_files)),
            )
            async with db_lock:
                if expect_files:
                    stack_hint = detect_project_stack(cleaned_goal)
                    extracted = parse_multi_file_output(
                        response.content, strip_root_prefix=stack_hint["slug"]
                    )
                    if extracted:
                        staging.stage_and_merge(
                            task_id=task_obj.id,
                            candidate_files=extracted,
                            allow_overwrite_other_task=False,
                        )
                if step_key and step_key not in completed_keys:
                    completed_keys.append(step_key)
                cp = dict(task_obj.checkpoint_json or {})
                cp["generated_files"] = staging.manifest()
                task_obj.checkpoint_json = cp
                db.commit()
            return response.content, {"output_chars": len(response.content)}

        # Execute the DAG
        try:
            outputs = await task_executor.execute_dag(
                db=db,
                tasks=runnable_subtasks,
                runner=_execute_step,
                parent_task=parent_task,
            )
            err_texts = [v for k, v in outputs.items() if k.startswith("__err__:")]
            if err_texts or (verification_result and not verification_result.get("passed")):
                err_msg = err_texts[0] if err_texts else "Output verification did not pass."
                await task_manager.update_status(
                    db,
                    parent_task,
                    "failed",
                    error_message=err_msg,
                    checkpoint_json={
                        "file_ids": [f.id for f in saved_files],
                        "verification": verification_result,
                        "awaiting_approval": awaiting_approval_ids,
                    },
                    event_message=err_msg,
                )
                return self._build_response(
                    parent_task, subtasks, saved_files, verification_result, html_preview, f"Goal could not be completed: {err_msg}", artifacts=bundle_artifacts
                )

            final_summary = (
                f"Completed and verified goal with {len(saved_files)} saved file(s)."
            )
            if bundle_artifacts:
                b = bundle_artifacts[0]
                ver = b.get("verification") or {}
                passed_cnt = sum(1 for c in (ver.get("checks") or []) if c.get("passed"))
                total_cnt = len(ver.get("checks") or [])
                state_desc = ver.get("label") or ver.get("overall_status") or "Generated"
                final_summary = (
                    f"Generated {b['file_count']} project files and packaged them into `{b['filename']}`.\n"
                    f"Status: {ver.get('overall_status', 'UNVERIFIED')} — {state_desc} ({passed_cnt}/{total_cnt} checks passed)."
                )
                lims = ver.get("not_executed_reasons") or ver.get("limitations") or []
                if lims:
                    final_summary += "\n\nNot executed / environment notes:\n" + "\n".join(f"- {l}" for l in lims)
            if awaiting_approval_ids:
                final_summary += " Sensitive external action is paused awaiting your explicit approval."

            await task_manager.update_status(
                db,
                parent_task,
                "completed",
                progress=100,
                result_text=final_summary,
                result_data={
                    "file_ids": [f.id for f in saved_files],
                    "verification": verification_result,
                    "has_html_preview": bool(html_preview),
                    "artifacts": bundle_artifacts,
                    "awaiting_approval_steps": awaiting_approval_ids,
                },
                checkpoint_json={
                    "file_ids": [f.id for f in saved_files],
                    "verification": verification_result,
                    "awaiting_approval": awaiting_approval_ids,
                },
                event_message=final_summary,
            )
            return self._build_response(
                parent_task, subtasks, saved_files, verification_result, html_preview, final_summary, artifacts=bundle_artifacts
            )

        except (TaskCancelledError, ApprovalRequiredError) as exc:
            await task_manager.update_status(
                db,
                parent_task,
                "cancelled" if isinstance(exc, TaskCancelledError) else "pending",
                error_message=exc.message,
                event_message=exc.message,
            )
            return self._build_response(
                parent_task, subtasks, saved_files, verification_result, html_preview, exc.message
            )

        except AscenException as exc:
            await task_manager.update_status(
                db,
                parent_task,
                "failed",
                error_message=exc.message,
                event_message=exc.message,
            )
            return self._build_response(
                parent_task, subtasks, saved_files, verification_result, html_preview, exc.message
            )

    async def verify_goal_bundle(
        self,
        db: Session,
        *,
        user_id: str,
        goal_task_id: str,
        allow_network: bool = False,
    ) -> dict[str, Any]:
        """Runs stack-aware static + isolated Docker verification on a saved project ZIP."""
        import tempfile
        import zipfile
        import io
        from pathlib import Path

        parent = task_manager.get_task(db, user_id, goal_task_id)
        file_ids = (parent.result_data or {}).get("file_ids") or []
        zip_rec = None
        if file_ids:
            zip_rec = (
                db.query(FileRecord)
                .filter(
                    FileRecord.id.in_(file_ids),
                    FileRecord.user_id == user_id,
                    FileRecord.mime_type == "application/zip",
                )
                .first()
            )
        if not zip_rec:
            raise NotFoundError("No generated project ZIP archive found for this task.")

        _, zip_bytes = self.tools.read_file(db, user_id=user_id, file_id=zip_rec.id)
        files = project_verifier.load_files_from_zip(zip_bytes)

        # If Docker is available, extract safely into a temporary user-scoped workspace dir
        workspace_dir: Optional[Path] = None
        tmp_cleanup = None
        try:
            avail = project_verifier.runner.detect_availability()
            if avail.get("available"):
                from app.core.config import get_settings
                user_root = (get_settings().storage_path / user_id).resolve()
                tmp_base = user_root / "sandbox_tmp"
                tmp_base.mkdir(parents=True, exist_ok=True)
                tmp_cleanup = tempfile.TemporaryDirectory(dir=str(tmp_base))
                workspace_dir = Path(tmp_cleanup.name)
                for rel, content in files.items():
                    dest = (workspace_dir / rel).resolve()
                    dest.relative_to(workspace_dir.resolve())
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(content, encoding="utf-8")

            report = await universal_verifier.verify(
                user_id=user_id,
                files=files,
                project_name=detect_project_stack(parent.description or parent.title)["slug"],
                workspace_dir=workspace_dir,
                allow_network=allow_network,
            )
        finally:
            if tmp_cleanup is not None:
                tmp_cleanup.cleanup()

        # Persist latest verification result onto the parent task
        res_data = dict(parent.result_data or {})
        res_data["verification"] = report
        if res_data.get("artifacts"):
            updated_arts = []
            for a in res_data["artifacts"]:
                if a.get("type") == "project_bundle":
                    a = {**a, "verification": report}
                updated_arts.append(a)
            res_data["artifacts"] = updated_arts
        parent.result_data = res_data
        db.commit()
        return {"goal_task_id": parent.id, "file_id": zip_rec.id, "verification": report}

    async def resume_goal(
        self,
        db: Session,
        *,
        user_id: str,
        goal_task_id: str,
    ) -> AgentGoalResponse:
        """Resumes a failed or cancelled goal from its last completed checkpoint.

        Completed subtasks and their saved outputs/files are preserved and NOT re-executed.
        """
        parent = task_manager.get_task(db, user_id, goal_task_id)
        subtasks = (
            db.query(Task)
            .filter(Task.parent_task_id == parent.id, Task.user_id == user_id)
            .order_by(Task.created_at.asc())
            .all()
        )
        if not subtasks:
            return await self.run_goal(
                db,
                user_id=user_id,
                goal=parent.description,
                project_id=parent.project_id,
                conversation_id=parent.conversation_id,
            )

        completed_outputs: dict[str, str] = {}
        pending_subtasks: list[Task] = []
        for s in subtasks:
            if s.status == "completed" and s.result_text is not None:
                completed_outputs[s.id] = s.result_text
            elif not (s.requires_approval and not s.approved):
                s.status = "pending"
                s.error_message = None
                pending_subtasks.append(s)
        db.commit()

        if not pending_subtasks:
            return self.get_goal_status(db, user_id=user_id, goal_task_id=parent.id)

        await task_manager.update_status(
            db,
            parent,
            "running",
            progress=max(parent.progress or 10, 15),
            error_message=None,
            event_message=f"Resuming from checkpoint ({len(completed_outputs)} step(s) preserved, {len(pending_subtasks)} remaining).",
        )

        cleaned_goal = (parent.description or "").strip()
        project_id = parent.project_id
        task_to_key = {s.id: str((s.context_json or {}).get("key") or s.id[:8]) for s in subtasks}
        saved_files: list[FileRecord] = []
        existing_file_ids = (parent.result_data or {}).get("file_ids") or []
        if existing_file_ids:
            saved_files = (
                db.query(FileRecord)
                .filter(FileRecord.id.in_(existing_file_ids), FileRecord.user_id == user_id)
                .all()
            )
        bundle_artifacts: list[dict[str, Any]] = list((parent.result_data or {}).get("artifacts") or [])
        verification_result: Optional[dict[str, Any]] = (parent.result_data or {}).get("verification")
        db_lock = asyncio.Lock()

        orig_deps = {s.id: list(s.dependencies or []) for s in pending_subtasks}
        resume_staging = SafeFileStaging()
        resume_plan = [
            {"task_id": s.id, "key": task_to_key[s.id], "title": s.title, "depends_on": s.dependencies or []}
            for s in subtasks
        ]
        resume_completed_keys = [
            task_to_key[s.id] for s in subtasks if s.id in completed_outputs
        ]
        # Pre-populate staging with any completed file-producing outputs (preserving ownership)
        stack_resume = detect_project_stack(cleaned_goal)
        for cid, ctext in completed_outputs.items():
            ext_files = parse_multi_file_output(ctext, strip_root_prefix=stack_resume["slug"])
            if ext_files:
                resume_staging.stage_and_merge(
                    task_id=cid,
                    candidate_files=ext_files,
                    allow_overwrite_other_task=False,
                )

        async def _resume_runner(task_obj: Task, dep_context: dict[str, str]) -> tuple[str, dict[str, Any]]:
            nonlocal verification_result
            merged_ctx = dict(dep_context)
            for dep_id in orig_deps.get(task_obj.id, []):
                if dep_id in completed_outputs and dep_id not in merged_ctx:
                    merged_ctx[dep_id] = completed_outputs[dep_id]

            tool_name = (task_obj.context_json or {}).get("tool")
            step_key = task_to_key.get(task_obj.id, "")

            if tool_name == "save_verify_project":
                for dep_id, txt in merged_ctx.items():
                    if txt:
                        resume_staging.stage_and_merge(
                            task_id=dep_id,
                            candidate_files=parse_multi_file_output(txt, strip_root_prefix=stack_resume["slug"]),
                            allow_overwrite_other_task=False,
                        )
                merged_files = dict(resume_staging.files)
                report = await universal_verifier.verify(
                    user_id=user_id,
                    files=merged_files,
                    project_name=stack_resume["slug"],
                    workspace_dir=None,
                    allow_network=False,
                )
                bundle_files = dict(merged_files)
                bundle_files["VERIFICATION_REPORT.md"] = render_verification_report_markdown(report)
                zip_rec, bundle_art = save_project_bundle(
                    db,
                    user_id=user_id,
                    project_slug=stack_resume["slug"],
                    files=bundle_files,
                    verification=report,
                    project_id=project_id,
                )
                async with db_lock:
                    saved_files.append(zip_rec)
                    bundle_artifacts.append(bundle_art)
                    verification_result = report
                return f"Packaged {len(merged_files)} files into {zip_rec.original_name}.", {"file_id": zip_rec.id}

            ctx_parts = [v for v in merged_ctx.values() if v]
            prompt_text = (
                ("[Context from completed checkpoint steps]\n" + "\n\n".join(ctx_parts) + f"\n\n[Current step]\n{task_obj.description}")
                if ctx_parts
                else task_obj.description
            )
            cap = task_obj.task_type if task_obj.task_type in ("chat", "reasoning", "code", "vision") else "chat"
            expect_files = step_key in ("build_backend", "build_frontend", "build_project", "build_docs")
            remaining = [k for k in task_to_key.values() if k not in resume_completed_keys and k != step_key]
            resp = await self.failover.execute_step_with_failover(
                db=db,
                task_obj=task_obj,
                parent_task=parent,
                user_id=user_id,
                capability=cap,
                system_prompt=AGENT_SYSTEM_PROMPT,
                user_prompt=prompt_text,
                original_request=cleaned_goal,
                plan_steps=resume_plan,
                completed_subtasks=list(resume_completed_keys),
                remaining_work=remaining,
                staging=resume_staging,
                max_tokens=8000 if step_key in ("build_backend", "build_frontend", "build_project") else 1800,
                output_validator=(lambda txt: default_output_validator(txt, expect_files=expect_files)),
            )
            async with db_lock:
                completed_outputs[task_obj.id] = resp.content
                if step_key not in resume_completed_keys:
                    resume_completed_keys.append(step_key)
                if expect_files:
                    extracted = parse_multi_file_output(resp.content, strip_root_prefix=stack_resume["slug"])
                    if extracted:
                        resume_staging.stage_and_merge(
                            task_id=task_obj.id,
                            candidate_files=extracted,
                            allow_overwrite_other_task=False,
                        )
                db.commit()
            return resp.content, {"resumed": True}

        # Execute remaining pending subtasks (already-completed dependencies are preserved in orig_deps)
        try:
            for s in pending_subtasks:
                s.dependencies = [d for d in orig_deps[s.id] if d not in completed_outputs]
            outputs = await task_executor.execute_dag(
                db=db,
                tasks=pending_subtasks,
                runner=_resume_runner,
                parent_task=parent,
            )
        finally:
            for s in pending_subtasks:
                s.dependencies = orig_deps[s.id]
            db.commit()

        err_texts = [v for k, v in outputs.items() if k.startswith("__err__:")]
        if err_texts:
            err_msg = err_texts[0]
            await task_manager.update_status(db, parent, "failed", error_message=err_msg, event_message=err_msg)
            return self._build_response(parent, subtasks, saved_files, verification_result, None, f"Resume failed: {err_msg}", artifacts=bundle_artifacts)

        summary = f"Resumed and completed goal ({len(completed_outputs)} step(s) preserved from checkpoint)."
        await task_manager.update_status(
            db,
            parent,
            "completed",
            progress=100,
            result_text=summary,
            result_data={
                "file_ids": [f.id for f in saved_files],
                "verification": verification_result,
                "artifacts": bundle_artifacts,
            },
            event_message=summary,
        )
        return self._build_response(parent, subtasks, saved_files, verification_result, None, summary, artifacts=bundle_artifacts)

    def get_goal_status(self, db: Session, *, user_id: str, goal_task_id: str) -> AgentGoalResponse:
        parent = task_manager.get_task(db, user_id, goal_task_id)
        subtasks = (
            db.query(Task)
            .filter(Task.parent_task_id == parent.id, Task.user_id == user_id)
            .order_by(Task.created_at.asc())
            .all()
        )
        file_ids = (parent.result_data or {}).get("file_ids") or []
        files: list[FileRecord] = []
        if file_ids:
            files = (
                db.query(FileRecord)
                .filter(FileRecord.id.in_(file_ids), FileRecord.user_id == user_id)
                .all()
            )
        verification = (parent.result_data or {}).get("verification")
        html_preview = None
        for f in files:
            if f.original_name.endswith(".html"):
                try:
                    _, raw = self.tools.read_file(db, user_id=user_id, file_id=f.id)
                    html_preview = self._to_preview(
                        db, user_id=user_id, html_body=raw.decode("utf-8", errors="replace"), files=files, title=f.original_name
                    )
                    break
                except NotFoundError:
                    pass
        return self._build_response(
            parent, subtasks, files, verification, html_preview, parent.result_text or parent.error_message or ""
        )

    def _inline_preview_assets(
        self,
        db: Session,
        *,
        user_id: str,
        html_body: str,
        files: list[FileRecord],
    ) -> str:
        """Replaces relative generated image filenames with safe data URIs for srcDoc preview."""
        result = html_body
        for f in files:
            if not f.mime_type.startswith("image/"):
                continue
            if f.original_name not in result:
                continue
            try:
                _, img_bytes = self.tools.read_file(db, user_id=user_id, file_id=f.id)
                b64 = base64.b64encode(img_bytes).decode("ascii")
                result = result.replace(f.original_name, f"data:{f.mime_type};base64,{b64}")
            except Exception:
                continue
        return result

    def _to_preview(
        self,
        db: Session,
        *,
        user_id: str,
        html_body: str,
        files: list[FileRecord],
        title: str = "Portfolio Preview",
    ) -> str:
        inlined = self._inline_preview_assets(db, user_id=user_id, html_body=html_body, files=files)
        return rendering_service.build_preview_document(inlined, title=title)

    def _build_response(
        self,
        parent: Task,
        subtasks: list[Task],
        files: list[FileRecord],
        verification: Optional[dict[str, Any]],
        html_preview: Optional[str],
        summary: str,
        artifacts: Optional[list[dict[str, Any]]] = None,
    ) -> AgentGoalResponse:
        step_summaries = [
            AgentGoalStepSummary(
                task_id=s.id,
                key=str((s.context_json or {}).get("key") or s.id[:8]),
                title=s.title,
                task_type=s.task_type,
                tool=(s.context_json or {}).get("tool"),
                status=s.status,
                depends_on=s.dependencies or [],
                requires_approval=s.requires_approval,
                approved=s.approved,
                error_message=s.error_message,
                checkpoint=s.checkpoint_json or {},
            )
            for s in subtasks
        ]
        return AgentGoalResponse(
            goal_task_id=parent.id,
            goal=parent.description,
            status=parent.status,
            summary=summary,
            steps=step_summaries,
            files=[_to_file_artifact(f) for f in files],
            verification=verification,
            html_preview=html_preview,
            artifacts=artifacts if artifacts is not None else ((parent.result_data or {}).get("artifacts") or []),
            requires_approval_steps=[s.id for s in subtasks if s.requires_approval and not s.approved],
        )


autonomous_agent = AutonomousAgentEngine()
