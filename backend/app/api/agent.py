import re
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session
from app.agent.autonomous import autonomous_agent
from app.agent.tools import agent_tools
from app.database.models import User
from app.database.session import get_db
from app.sandbox.docker_runner import docker_runner
from app.schemas.agent import AgentGoalRequest, AgentGoalResponse
from app.security.dependencies import get_current_user
from app.tasks.manager import task_manager

router = APIRouter(prefix="/agent", tags=["Autonomous Agent"])


class VerifyGoalRequest(BaseModel):
    allow_network: bool = False


class BlueprintPreviewRequest(BaseModel):
    prompt: str


@router.post("/blueprint-preview")
def preview_project_blueprint(
    payload: BlueprintPreviewRequest,
    current_user: User = Depends(get_current_user),
):
    """Returns a fast, deterministic, editable project blueprint before starting generation."""
    from app.agent.project_builder import (
        _build_blueprint_example_for_stack,
        _stack_uses_tailwind,
        detect_project_stack,
        extract_structured_requirements,
    )
    from app.agent.ui_design_system import detect_ui_library_preference
    from app.router.classifier import is_full_project_goal

    prompt = (payload.prompt or "").strip()
    if not prompt or not is_full_project_goal(prompt):
        return {"is_project_goal": False}

    stack = detect_project_stack(prompt)
    reqs = extract_structured_requirements(prompt, stack)
    use_tw = _stack_uses_tailwind(stack, goal=prompt, requirements=reqs)
    ui_prefs = detect_ui_library_preference(prompt, stack)
    example_bp, _ = _build_blueprint_example_for_stack(
        stack,
        use_tailwind=use_tw,
        goal=prompt,
        requirements=reqs,
    )

    # Expand generic baseline skeleton with dedicated files for every extracted module & page
    # so the previewed blueprint is complete and passes validate_blueprint_for_stack out of the box.
    req_files: list[dict[str, str]] = [
        {
            "path": str(f.get("path") or ""),
            "layer": str(f.get("layer") or ""),
            "purpose": str(f.get("purpose") or ""),
        }
        for f in (example_bp.get("required_files") or [])
        if isinstance(f, dict) and f.get("path")
    ]
    seen_paths = {f["path"].lower() for f in req_files}

    def _add_file(path: str, layer: str, purpose: str) -> None:
        if path.lower() not in seen_paths:
            seen_paths.add(path.lower())
            req_files.append({"path": path, "layer": layer, "purpose": purpose})

    be_kind = str(stack.get("backend") or "").lower()
    fe_kind = str(stack.get("frontend") or "").lower()
    has_be = bool(stack.get("has_backend"))
    has_fe = bool(stack.get("has_frontend"))
    fe_ext = ".tsx" if stack.get("use_typescript") else ".jsx"
    is_next = fe_kind == "nextjs"
    next_ext = ".tsx" if (stack.get("use_typescript") or any(p.endswith(".tsx") for p in seen_paths)) else ".jsx"
    fe_prefix = "frontend/" if (has_be or not is_next) else ""

    def _fe_page_matches(needle: str) -> bool:
        return any(
            needle in p
            for p in seen_paths
            if (p.startswith("frontend/") if (has_be or not is_next) else (p.startswith("src/") or p.startswith("app/")))
        )

    def _fe_page_path(slug: str, pascal: str) -> str:
        if is_next:
            return f"{fe_prefix}src/app/{slug}/page{next_ext}"
        return f"frontend/src/pages/{pascal}Page{fe_ext}"

    domain_mods = [
        m for m in (reqs.modules or [])
        if m.token not in ("auth", "dashboard")
    ]
    if domain_mods and be_kind == "fastapi":
        # Replace placeholder items.py when real domain modules exist
        req_files = [f for f in req_files if f["path"].lower() != "backend/app/routers/items.py"]
        seen_paths = {f["path"].lower() for f in req_files}

    for mod in domain_mods:
        slug = mod.token
        pascal = "".join(part.capitalize() for part in slug.split("_") if part) or slug.capitalize()
        if has_be and be_kind == "fastapi":
            _add_file(f"backend/app/routers/{slug}.py", "backend_entry", f"{mod.label} API router")
        elif has_be and be_kind == "express":
            _add_file(f"backend/src/routes/{slug}.js", "backend_entry", f"{mod.label} API routes")
        if has_fe and fe_kind in ("react-vite", "nextjs", "react"):
            _add_file(_fe_page_path(slug, pascal), "frontend_ui", f"{mod.label} page")

    if has_fe and fe_kind in ("react-vite", "nextjs", "react"):
        for pg in (reqs.pages or []):
            pg_clean = pg.strip().lower()
            if pg_clean in ("home",):
                if is_next and not any(re.search(r"(?:^|/)(?:src/)?app/page\.(?:tsx|jsx|ts|js)$", p) for p in seen_paths):
                    _add_file(f"{fe_prefix}src/app/page{next_ext}", "frontend_ui", "Home page")
                continue
            pascal = pg_clean.capitalize()
            if not _fe_page_matches(pg_clean):
                _add_file(_fe_page_path(pg_clean, pascal), "frontend_ui", f"{pascal} page")
        if any(c.startswith("auth.") for c in (reqs.auth_capabilities or [])):
            if "auth.login" in reqs.auth_capabilities and not _fe_page_matches("login"):
                _add_file(_fe_page_path("login", "Login"), "frontend_ui", "Login page")
            if "auth.register" in reqs.auth_capabilities and not (_fe_page_matches("register") or _fe_page_matches("signup")):
                _add_file(_fe_page_path("register", "Register"), "frontend_ui", "Registration page")
            if not _fe_page_matches("dashboard") and any(m.token == "dashboard" for m in (reqs.modules or [])):
                _add_file(_fe_page_path("dashboard", "Dashboard"), "frontend_ui", "Dashboard page")

    return {
        "is_project_goal": True,
        "project_name": str(stack.get("slug") or "project"),
        "stack": {
            "frontend": stack.get("frontend"),
            "backend": stack.get("backend"),
            "databases": list(stack.get("databases") or []),
            "is_fullstack": bool(stack.get("is_fullstack")),
            "use_tailwind": use_tw,
        },
        "modules": [m.label for m in (reqs.modules or [])],
        "pages": list(reqs.pages or []),
        "features": list(reqs.features or []),
        "auth_capabilities": list(reqs.auth_capabilities or []),
        "ui_style": {
            "reactbits": bool(ui_prefs["use_reactbits_patterns"]),
            "gluestack": bool(ui_prefs["use_gluestack"] or True),
            "tailwind": use_tw,
            "accent_color": "indigo",
        },
        "folders": list(example_bp.get("folders") or []),
        "required_files": req_files,
        "api_endpoints": list(example_bp.get("api_endpoints") or []),
        "dependencies": dict(example_bp.get("dependencies") or {"python": [], "node": []}),
    }


@router.get("/tools")
def list_available_tools(current_user: User = Depends(get_current_user)):
    return {"tools": agent_tools.list_tools()}


@router.get("/sandbox/status")
def get_sandbox_status(current_user: User = Depends(get_current_user)):
    return docker_runner.detect_availability()


@router.post("/goals", response_model=AgentGoalResponse)
async def execute_goal(
    payload: AgentGoalRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await autonomous_agent.run_goal(
        db=db,
        user_id=current_user.id,
        goal=payload.goal,
        conversation_id=payload.conversation_id,
        generate_assets=payload.generate_assets,
        dry_run=payload.dry_run,
        allow_network=payload.allow_network,
    )


@router.get("/goals/{goal_task_id}", response_model=AgentGoalResponse)
def get_goal(
    goal_task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return autonomous_agent.get_goal_status(
        db=db,
        user_id=current_user.id,
        goal_task_id=goal_task_id,
    )


@router.post("/goals/{goal_task_id}/verify")
async def verify_goal(
    goal_task_id: str,
    payload: VerifyGoalRequest = VerifyGoalRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await autonomous_agent.verify_goal_bundle(
        db=db,
        user_id=current_user.id,
        goal_task_id=goal_task_id,
        allow_network=payload.allow_network,
    )


@router.post("/goals/{goal_task_id}/resume", response_model=AgentGoalResponse)
async def resume_goal(
    goal_task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await autonomous_agent.resume_goal(
        db=db,
        user_id=current_user.id,
        goal_task_id=goal_task_id,
    )


@router.post("/executions/{execution_id}/cancel")
async def cancel_sandbox_execution(
    execution_id: str,
    current_user: User = Depends(get_current_user),
):
    cancelled = await docker_runner.cancel_execution(execution_id, user_id=current_user.id)
    return {"execution_id": execution_id, "cancelled": cancelled}


@router.post("/goals/{goal_task_id}/cancel")
async def cancel_goal(
    goal_task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = await task_manager.cancel_task(db, current_user.id, goal_task_id)
    return {"goal_task_id": task.id, "status": task.status}
