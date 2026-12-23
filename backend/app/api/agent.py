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
        project_id=payload.project_id,
        conversation_id=payload.conversation_id,
        generate_assets=payload.generate_assets,
        dry_run=payload.dry_run,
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
