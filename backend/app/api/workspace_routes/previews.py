from typing import Optional
from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database.models import User
from app.database.session import get_db
from app.sandbox.preview_manager import PREVIEW_SESSION_COOKIE, preview_manager
from app.schemas.preview import PreviewInfo, PreviewListResponse
from app.security.dependencies import get_current_user, get_user_from_token
from app.services.workspace_service import workspace_service

router = APIRouter()


@router.get("/{workspace_id}/previews", response_model=PreviewListResponse)
async def list_workspace_previews(
    workspace_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await preview_manager.discover_and_verify_previews(db, ws, current_user.id)


@router.post("/{workspace_id}/previews/{service_id}/verify", response_model=PreviewInfo)
async def verify_workspace_preview(
    workspace_id: str,
    service_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    return await preview_manager.verify_preview_health(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )


@router.post("/{workspace_id}/previews/{service_id}/session")
async def create_workspace_preview_session(
    workspace_id: str,
    service_id: str,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    token, ttl = preview_manager.create_preview_session(
        db, user_id=current_user.id, workspace_id=ws.id, service_id=service_id
    )
    response.set_cookie(
        key=PREVIEW_SESSION_COOKIE,
        value=token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path=f"/api/v1/workspaces/{ws.id}/preview/{service_id}",
    )
    return {"workspace_id": ws.id, "service_id": service_id, "expires_in": ttl}


@router.api_route(
    "/{workspace_id}/preview/{service_id}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
@router.api_route(
    "/{workspace_id}/preview/{service_id}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def proxy_workspace_preview(
    workspace_id: str,
    service_id: str,
    request: Request,
    path: str = "",
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    user_id: Optional[str] = None
    cookie_tok = request.cookies.get(PREVIEW_SESSION_COOKIE)
    auth_via_cookie = False
    if cookie_tok:
        try:
            user_id = preview_manager.validate_preview_session(
                db, raw_token=cookie_tok, workspace_id=workspace_id, service_id=service_id
            )
            auth_via_cookie = True
        except Exception:
            if not (authorization and authorization.lower().startswith("bearer ")):
                raise
    if user_id is None and authorization and authorization.lower().startswith("bearer "):
        user = get_user_from_token(authorization.split(" ", 1)[1].strip(), db)
        user_id = user.id
    if user_id is None:
        user_id = preview_manager.validate_preview_session(
            db, raw_token="", workspace_id=workspace_id, service_id=service_id
        )

    ws = workspace_service.get_user_workspace(db, user_id, workspace_id)
    if path == "" and not request.url.path.endswith("/"):
        return RedirectResponse(url=f"{request.url.path}/", status_code=status.HTTP_307_TEMPORARY_REDIRECT)

    body = await request.body()
    status_code, resp_headers, content = await preview_manager.proxy_request(
        db,
        user_id=user_id,
        workspace_id=ws.id,
        service_id=service_id,
        method=request.method,
        raw_path=path,
        query_string=request.url.query,
        headers=dict(request.headers),
        body=body,
        forward_auth_header=auth_via_cookie,
    )
    return Response(content=content, status_code=status_code, headers=resp_headers)


@router.post("/{workspace_id}/live/{container_port}/session")
async def create_workspace_live_port_session(
    workspace_id: str,
    container_port: int,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ws = workspace_service.get_user_workspace(db, current_user.id, workspace_id)
    token, ttl = preview_manager.create_live_port_session(
        db, user_id=current_user.id, workspace_id=ws.id, container_port=container_port
    )
    response.set_cookie(
        key=PREVIEW_SESSION_COOKIE,
        value=token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path=f"/api/v1/workspaces/{ws.id}/live",
    )
    return {
        "workspace_id": ws.id,
        "container_port": int(container_port),
        "preview_url": f"/api/v1/workspaces/{ws.id}/live/{int(container_port)}/",
        "expires_in": ttl,
    }


@router.api_route(
    "/{workspace_id}/live/{container_port}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
@router.api_route(
    "/{workspace_id}/live/{container_port}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def proxy_workspace_live_port(
    workspace_id: str,
    container_port: int,
    request: Request,
    path: str = "",
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    user_id: Optional[str] = None
    cookie_tok = request.cookies.get(PREVIEW_SESSION_COOKIE)
    auth_via_cookie = False
    if cookie_tok:
        try:
            user_id = preview_manager.validate_live_port_session(
                db,
                raw_token=cookie_tok,
                workspace_id=workspace_id,
                container_port=container_port,
            )
            auth_via_cookie = True
        except Exception:
            if not (authorization and authorization.lower().startswith("bearer ")):
                raise
    if user_id is None and authorization and authorization.lower().startswith("bearer "):
        user = get_user_from_token(authorization.split(" ", 1)[1].strip(), db)
        user_id = user.id
    if user_id is None:
        user_id = preview_manager.validate_live_port_session(
            db,
            raw_token="",
            workspace_id=workspace_id,
            container_port=container_port,
        )

    ws = workspace_service.get_user_workspace(db, user_id, workspace_id)
    if path == "" and not request.url.path.endswith("/"):
        return RedirectResponse(url=f"{request.url.path}/", status_code=status.HTTP_307_TEMPORARY_REDIRECT)

    body = await request.body()
    status_code, resp_headers, content = await preview_manager.proxy_live_port_request(
        db,
        user_id=user_id,
        workspace_id=ws.id,
        container_port=container_port,
        method=request.method,
        raw_path=path,
        query_string=request.url.query,
        headers=dict(request.headers),
        body=body,
        forward_auth_header=auth_via_cookie,
    )
    return Response(content=content, status_code=status_code, headers=resp_headers)
