from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database.models import User
from app.database.session import get_db
from app.sandbox.docker_runner import docker_runner
from app.schemas.blueprint import ProjectExecutionBlueprint
from app.security.dependencies import get_current_user
from app.services.universal_analyzer import analyze_project_universal
from app.services.workspace_service import workspace_service

router = APIRouter()


@router.get("/{workspace_id}/summary")
def get_workspace_summary(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return workspace_service.get_project_summary(ws)


@router.get("/{workspace_id}/api-map")
def get_workspace_api_map(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return workspace_service.get_project_api_map(ws)


@router.get("/{workspace_id}/related")
def get_workspace_related_files(
    workspace_id: str,
    path: str = Query(..., min_length=1, max_length=512),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return workspace_service.get_related_files(ws, path)


@router.get("/{workspace_id}/universal/analyze")
async def analyze_workspace_universal(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    files, scan_meta = workspace_service.read_files_for_detection(ws)
    avail = await docker_runner.detect_availability_async()
    local_images = await docker_runner.list_local_images_async() if avail.get("available") else set()
    report = analyze_project_universal(
        files,
        project_name=ws.name,
        workspace_id=ws.id,
        local_images=local_images,
    )
    report["scan_limits"] = scan_meta
    return report


@router.get("/{workspace_id}/universal/blueprint", response_model=ProjectExecutionBlueprint)
async def get_workspace_execution_blueprint(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    files, _ = workspace_service.read_files_for_detection(ws)
    avail = await docker_runner.detect_availability_async()
    local_images = await docker_runner.list_local_images_async() if avail.get("available") else set()
    report = analyze_project_universal(
        files,
        project_name=ws.name,
        workspace_id=ws.id,
        local_images=local_images,
    )
    return ProjectExecutionBlueprint(**report["execution_blueprint"])
