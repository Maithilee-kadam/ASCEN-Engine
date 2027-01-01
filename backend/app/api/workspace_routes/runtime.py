import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError, ValidationError
from app.database.models import RuntimePullApproval, User, VerificationNetworkApproval
from app.database.session import get_db
from app.sandbox.docker_runner import docker_runner
from app.sandbox.execution_planner import prepare_execution_plan
from app.sandbox.runtime_registry import is_allowlisted_image, list_runtime_registry
from app.sandbox.service_manager import service_manager
from app.sandbox.universal_verifier import universal_verifier
from app.schemas.blueprint import ProjectExecutionBlueprint
from app.schemas.workspace import (
    RuntimePullRequest,
    ServiceStartRequest,
    WorkspaceActionResponse,
    WorkspaceDetailResponse,
    WorkspaceVerifyRequest,
)
from app.security.dependencies import get_current_user
from app.services.universal_analyzer import analyze_project_universal
from app.services.workspace_service import workspace_service

router = APIRouter()


@router.post("/{workspace_id}/verify")
async def verify_workspace(
    workspace_id: str,
    payload: WorkspaceVerifyRequest = WorkspaceVerifyRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    files = workspace_service.read_all_files(ws)
    verification_approval: Optional[VerificationNetworkApproval] = None

    if payload.allow_network:
        files_digest = hashlib.sha256(
            json.dumps(sorted(files.items()), ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:24]
        expected_hash = hashlib.sha256(
            f"{current_user.id}|{ws.id}|verify_outbound|{files_digest}".encode("utf-8")
        ).hexdigest()[:32]
        if not payload.approved:
            req = VerificationNetworkApproval(
                workspace_id=ws.id,
                user_id=current_user.id,
                allow_outbound_network=True,
                request_hash=expected_hash,
                status="awaiting_approval",
            )
            db.add(req)
            db.commit()
            db.refresh(req)
            created_utc = req.created_at.replace(tzinfo=timezone.utc) if req.created_at.tzinfo is None else req.created_at
            return {
                "id": req.id,
                "workspace_id": ws.id,
                "status": "awaiting_approval",
                "allow_outbound_network": True,
                "request_hash": expected_hash,
                "expires_at": (created_utc + timedelta(seconds=300)).isoformat(),
                "message": "Explicit server-verified approval is required for outbound network verification.",
            }
        if not payload.approval_id or not payload.request_hash:
            raise ValidationError("approval_id and request_hash are required for network-enabled verification.")
        row = (
            db.query(VerificationNetworkApproval)
            .filter(
                VerificationNetworkApproval.id == payload.approval_id,
                VerificationNetworkApproval.user_id == current_user.id,
                VerificationNetworkApproval.workspace_id == ws.id,
            )
            .first()
        )
        if not row:
            raise NotFoundError("Pending network verification approval not found for this user and workspace.")
        if row.status != "awaiting_approval":
            raise ValidationError(f"Network verification approval cannot be used (current status: {row.status}).")
        created_utc = row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at
        if (datetime.now(timezone.utc) - created_utc) > timedelta(seconds=300):
            row.status = "cancelled"
            row.error_message = "Approval expired."
            row.completed_at = datetime.now(timezone.utc)
            db.commit()
            raise ValidationError("Network verification approval has expired.")
        if (
            not hmac.compare_digest(payload.request_hash.strip(), row.request_hash)
            or not hmac.compare_digest(expected_hash, row.request_hash)
        ):
            raise ValidationError("Network verification approval failed: workspace files or hash changed.")
        claimed = (
            db.query(VerificationNetworkApproval)
            .filter(
                VerificationNetworkApproval.id == row.id,
                VerificationNetworkApproval.user_id == current_user.id,
                VerificationNetworkApproval.workspace_id == ws.id,
                VerificationNetworkApproval.status == "awaiting_approval",
            )
            .update({"status": "running", "approved_at": datetime.now(timezone.utc)}, synchronize_session=False)
        )
        db.commit()
        if claimed != 1:
            raise ValidationError("Network verification approval has already been used.")
        verification_approval = row

    ws_dir = None
    avail = await universal_verifier.runner.detect_availability_async()
    if avail.get("available"):
        ws_dir = workspace_service.get_files_dir(current_user.id, ws.id)
    verification = await universal_verifier.verify(
        user_id=current_user.id,
        files=files,
        project_name=ws.name,
        workspace_dir=ws_dir,
        allow_network=payload.allow_network,
    )
    if verification_approval is not None:
        verification_approval.status = "completed" if verification.get("passed") else "failed"
        verification_approval.completed_at = datetime.now(timezone.utc)
    ws.last_verification_json = verification
    db.commit()
    db.refresh(ws)
    return WorkspaceActionResponse(
        status="verified",
        message=f"Verification finished: {verification.get('overall_status', 'COMPLETED')}.",
        workspace=WorkspaceDetailResponse(**workspace_service.serialize_detail(db, ws)),
        verification=verification,
    )


@router.get("/{workspace_id}/runtimes")
async def list_universal_runtimes(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    avail = await docker_runner.detect_availability_async()
    local_images = await docker_runner.list_local_images_async() if avail.get("available") else None
    return {
        "docker": avail,
        "runtimes": list_runtime_registry(local_images),
    }


@router.post("/{workspace_id}/runtimes/pull")
async def pull_runtime_image(
    workspace_id: str,
    payload: RuntimePullRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    clean_img = payload.image.strip()
    if not is_allowlisted_image(clean_img):
        raise ValidationError(
            f"Image '{clean_img}' is not in the approved ASCEN Engine runtime registry."
        )
    expected_hash = hashlib.sha256(f"{ws.id}|{current_user.id}|{clean_img}".encode("utf-8")).hexdigest()[:24]

    if not payload.approved:
        row = RuntimePullApproval(
            workspace_id=ws.id,
            user_id=current_user.id,
            image=clean_img,
            request_hash=expected_hash,
            status="awaiting_approval",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        expires = (row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at) + timedelta(seconds=300)
        return {
            "id": row.id,
            "workspace_id": ws.id,
            "image": clean_img,
            "status": "awaiting_approval",
            "request_hash": expected_hash,
            "expires_at": expires.isoformat(),
        }

    if not payload.approval_id or not payload.request_hash:
        raise ValidationError("approval_id and request_hash are required to pull an image.")
    row = (
        db.query(RuntimePullApproval)
        .filter(
            RuntimePullApproval.id == payload.approval_id,
            RuntimePullApproval.user_id == current_user.id,
            RuntimePullApproval.workspace_id == ws.id,
        )
        .first()
    )
    if not row:
        raise NotFoundError("Pending image-pull approval not found for this user and workspace.")
    if row.status != "awaiting_approval":
        raise ValidationError(f"Image-pull approval cannot be used (current status: {row.status}).")
    created_utc = row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at
    if (datetime.now(timezone.utc) - created_utc) > timedelta(seconds=300):
        row.status = "cancelled"
        row.error_message = "Approval expired."
        row.completed_at = datetime.now(timezone.utc)
        db.commit()
        raise ValidationError("Image-pull approval has expired.")
    if (
        not hmac.compare_digest(payload.request_hash.strip(), row.request_hash)
        or not hmac.compare_digest(expected_hash, row.request_hash)
        or row.image != clean_img
    ):
        raise ValidationError("Image-pull approval verification failed.")

    claimed = (
        db.query(RuntimePullApproval)
        .filter(
            RuntimePullApproval.id == row.id,
            RuntimePullApproval.user_id == current_user.id,
            RuntimePullApproval.workspace_id == ws.id,
            RuntimePullApproval.status == "awaiting_approval",
        )
        .update({"status": "pulling"}, synchronize_session=False)
    )
    db.commit()
    if claimed != 1:
        raise ValidationError("Image-pull approval has already been used.")
    res = await docker_runner.pull_allowlisted_image(clean_img)
    row.status = res.get("status", "failed")
    row.error_message = res.get("error_message")
    row.completed_at = datetime.now(timezone.utc)
    db.commit()
    return {"id": row.id, "workspace_id": ws.id, **res}


@router.get("/{workspace_id}/services")
def list_workspace_services(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return {
        "workspace_id": ws.id,
        "services": service_manager.list_services(db, user_id=current_user.id, workspace_id=ws.id),
    }


@router.post("/{workspace_id}/services/prepare")
async def prepare_workspace_execution(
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
    bp = ProjectExecutionBlueprint(**report["execution_blueprint"])
    plan = prepare_execution_plan(bp, files, local_images=local_images)
    plan["docker"] = avail
    return plan


@router.post("/{workspace_id}/services/cleanup")
async def cleanup_workspace_service_resources(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    res = await service_manager.cleanup_workspace_services(db, ws.id)
    return {"workspace_id": ws.id, **res}


@router.post("/{workspace_id}/services/start")
async def start_workspace_service(
    workspace_id: str,
    payload: ServiceStartRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.start_service(
        db,
        ws=ws,
        user_id=current_user.id,
        service_name=payload.service_name,
        subdir=payload.subdir,
        runtime=payload.runtime,
        command=payload.command,
        container_port=payload.container_port,
        allow_inter_service_network=payload.allow_inter_service_network,
        allow_outbound_network=payload.allow_outbound_network,
        allow_loopback_preview=payload.allow_loopback_preview,
        extra_env=payload.extra_env,
        approved=payload.approved,
        approval_service_id=payload.approval_service_id,
        command_hash=payload.command_hash,
    )


@router.post("/{workspace_id}/services/{service_id}/stop")
async def stop_workspace_service(
    workspace_id: str,
    service_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.stop_service(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )


@router.post("/{workspace_id}/services/{service_id}/restart")
async def restart_workspace_service(
    workspace_id: str,
    service_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.restart_service(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )


@router.get("/{workspace_id}/services/{service_id}/logs")
async def get_workspace_service_logs(
    workspace_id: str,
    service_id: str,
    tail: int = Query(default=150, ge=10, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.get_logs(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id, tail=tail
    )


@router.get("/{workspace_id}/services/{service_id}/health")
async def check_workspace_service_health(
    workspace_id: str,
    service_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await service_manager.check_health(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )


@router.post("/{workspace_id}/services/{service_id}/smoke-check")
async def smoke_check_workspace_service(
    workspace_id: str,
    service_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.sandbox.browser_verifier import smoke_check_live_url

    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    svc = service_manager.get_service_detail(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )
    if not svc.get("allow_loopback_preview") or not svc.get("host_port"):
        return {
            "status": "SKIPPED",
            "reason": "Service does not have a loopback preview port enabled.",
            "page_errors": [],
            "console_errors": [],
            "root_text_len": 0,
        }
    return await smoke_check_live_url(f"http://127.0.0.1:{int(svc['host_port'])}/")


@router.post("/{workspace_id}/services/{service_id}/auto-repair")
async def auto_repair_workspace_service(
    workspace_id: str,
    service_id: str,
    max_attempts: int = Query(default=2, ge=1, le=3),
    run_smoke_check: bool = Query(default=True),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.sandbox.container_self_healer import repair_and_restart_service

    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await repair_and_restart_service(
        db,
        user_id=current_user.id,
        workspace_id=ws.id,
        service_id=service_id,
        max_attempts=max_attempts,
        run_smoke_check=run_smoke_check,
    )
